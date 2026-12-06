"""Transports: the same capabilities, over whatever channel a site allows.

The VNC channel exists because some sites close everything else. It is not a
preference, and a tool that only works there is a tool for one niche. Plenty
of companies can get SSH, SCP and clipboard opened for a design-automation
account, sometimes with elevated access, and they should get the speed that
buys them without a different tool or a different workflow.

So capability and transport are separated. A *capability* is what the agent
wants done -- run a command, read a file, write a file. A *transport* is how
the bytes move. The capabilities are identical on every transport; only the
latency differs.

    capability      VNC            clipboard      SSH            TCP relay       shared FS
    ------------    -----------    -----------    -----------    ------------    ----------
    run a command   typed, read    --             native         TLS frame       --
                    back as pixels
    read a file     pixel codec    cut-text       native         TLS frame       open()
    write a file    typed base64   --             SFTP / SCP     TLS, SHA-256    write()

The TCP relay is the one channel that listens on a port, so it exists only
after tcp_relay('start', confirm=true) (tcprelay.py).

What does **not** change with the transport:

* every write is verified by reading it back and comparing a checksum;
* every read and every command passes the PDK boundary first;
* the stop flag and the audit record apply the same way (the rate limit
  guards only the shared desktop, so it counts VNC typing and clicks);
* every result says which transport produced it, so a number can always be
  traced to how it was obtained.

That last point is why this is an abstraction rather than a branch. A result
that cannot say where it came from is a result nobody can check.

Selection is per capability and by measured availability, never by assumption:
a transport is used when it has been probed and found working, and the floor
is always there to fall back to.
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: What a transport can be asked to do.
EXEC, READ, WRITE = "exec", "read", "write"
CAPABILITIES = (EXEC, READ, WRITE)


@dataclass(frozen=True)
class Probe:
    """What one transport reported when asked whether it works."""

    name: str
    available: bool
    caps: frozenset[str] = frozenset()
    note: str = ""
    #: Lower is faster. Used only to order candidates, never as a measurement.
    rank: int = 50
    #: Rough bytes per second, for telling a user what to expect.
    throughput: int | None = None

    def can(self, capability: str) -> bool:
        return self.available and capability in self.caps

    def as_dict(self) -> dict:
        d = {
            "transport": self.name,
            "available": self.available,
            "provides": sorted(self.caps),
            "note": self.note,
        }
        if self.throughput:
            d["approx_bytes_per_second"] = self.throughput
        return d


@dataclass
class RemoteRead:
    """Bytes, and how they got here.

    The provenance is not decoration. A number read over a verified channel
    and a number read some other way are different kinds of fact, and a
    result that cannot say which it is cannot be checked by anyone.
    """

    data: bytes
    transport: str
    seconds: float = 0.0
    note: str = ""

    @property
    def text(self) -> str:
        return self.data.decode("utf-8", errors="replace")

    def as_dict(self) -> dict:
        return {"bytes": len(self.data), "transport": self.transport,
                "seconds": self.seconds, "exact": True, "note": self.note}


class TransportError(Exception):
    """A transport failed in a way that should fall back, not abort."""


@dataclass
class Stack:
    """The transports this session has, and which one serves what.

    Ordering is by rank, so the floor transport is last and always tried last.
    Nothing is chosen that has not been probed.
    """

    probes: list[Probe] = field(default_factory=list)
    #: Capability -> transport name, set by the operator to override choice.
    pinned: dict[str, str] = field(default_factory=dict)
    #: Transports that failed during use and are not to be retried this
    #: session until explicitly re-probed.
    benched: dict[str, str] = field(default_factory=dict)

    def replace(self, probe: Probe) -> None:
        self.probes = [p for p in self.probes if p.name != probe.name]
        self.probes.append(probe)
        self.probes.sort(key=lambda p: (p.rank, p.name))

    def get(self, name: str) -> Probe | None:
        return next((p for p in self.probes if p.name == name), None)

    def candidates(self, capability: str) -> list[Probe]:
        return [p for p in self.probes
                if p.can(capability) and p.name not in self.benched]

    def choose(self, capability: str) -> Probe | None:
        """The transport that should serve *capability* right now."""
        if capability not in CAPABILITIES:
            raise ValueError(f"unknown capability {capability!r}")

        wanted = self.pinned.get(capability)
        if wanted:
            probe = self.get(wanted)
            if probe is None or not probe.can(capability):
                # A pin that cannot be honoured is an error, not a silent
                # downgrade: somebody chose this on purpose and a quiet
                # fallback would hide that their choice is not in effect.
                raise TransportError(
                    f"{capability} is pinned to {wanted!r}, which "
                    + ("is not available" if probe else "this session does not have")
                    + ". Unpin it or fix the transport; it will not fall back "
                      "silently to another channel."
                )
            if wanted in self.benched:
                raise TransportError(
                    f"{capability} is pinned to {wanted!r}, which failed "
                    f"earlier this session: {self.benched[wanted]}. Re-probe it "
                    "or unpin it."
                )
            return probe

        found = self.candidates(capability)
        return found[0] if found else None

    def bench(self, name: str, why: str) -> None:
        """Stop using a transport that failed, and remember why."""
        self.benched[name] = why

    def unbench(self, name: str) -> None:
        self.benched.pop(name, None)

    def pin(self, capability: str, name: str | None) -> None:
        if capability not in CAPABILITIES:
            raise ValueError(f"unknown capability {capability!r}")
        if name is None:
            self.pinned.pop(capability, None)
            return
        if self.get(name) is None:
            raise TransportError(
                f"no transport named {name!r} in this session; "
                f"known: {', '.join(p.name for p in self.probes) or 'none'}"
            )
        self.pinned[capability] = name

    def report(self) -> dict:
        chosen = {}
        for capability in CAPABILITIES:
            try:
                probe = self.choose(capability)
            except TransportError as exc:
                chosen[capability] = f"unavailable: {exc}"
            else:
                chosen[capability] = probe.name if probe else "nothing available"
        return {
            "transports": [p.as_dict() for p in self.probes],
            "serving": chosen,
            "pinned": dict(self.pinned),
            "benched": dict(self.benched),
            "note": (
                "capabilities are identical on every transport: writes are "
                "verified by readback, reads pass the PDK boundary, and every "
                "result names the transport that produced it. Only the speed "
                "differs."
            ),
        }
