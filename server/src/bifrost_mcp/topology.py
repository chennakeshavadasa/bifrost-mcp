"""Turning an exact netlist into a circuit the agent can reason about.

Every tool in this space stops at the device list: here are the instances,
here are their parameters, good luck. That leaves the agent doing circuit
recognition in its head, from text, every single time -- and getting it
subtly wrong, because "M1 and M2 have their sources on the same net" is a
fact about strings, while "M1 and M2 are a differential pair and they do not
match" is a fact about a circuit.

This module does the recognition once, locally, from a netlist that arrived
byte-exact. It costs no bandwidth, which matters a great deal when the link
is a VNC desktop, and it means the agent argues about transistors rather than
about parsing.

Nothing here talks to Virtuoso. It is pure analysis of text that has already
been read, which also makes it exhaustively testable without an EDA licence.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field

from .verify import parse_si

#: Net names that are supplies wherever they appear. Matched case-insensitively
#: and with any trailing "!" (global net marker) or digits stripped.
HIGH_SUPPLY_NAMES = {
    "vdd", "vcc", "avdd", "dvdd", "vdda", "vddd", "vddio", "vcca", "vbat",
    "vddh", "vddl", "vpwr",
}
LOW_SUPPLY_NAMES = {
    "vss", "gnd", "agnd", "dgnd", "vssa", "vssd", "vssio", "gnda", "ground",
    "vgnd", "vnw",
}

#: Device kinds inferred from the master cell name. Checked in order, so the
#: more specific patterns come first.
CELL_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"(^|_)(pch|pmos|pfet|pdio|pmo)", "pmos"),
    (r"(^|_)(nch|nmos|nfet|ndio|nmo)", "nmos"),
    (r"(^|_)(res|rpp|rnp|rhigh|rpoly|rnwell|rm\d)", "resistor"),
    (r"(^|_)(cap|mim|mom|cfmom|cmim|xcap)", "capacitor"),
    (r"(^|_)(ind|spiral|xfmr)", "inductor"),
    (r"(^|_)(vsource|vdc|vpulse|vsin|vpwl)", "vsource"),
    (r"(^|_)(isource|idc|ipulse|ipwl)", "isource"),
    (r"(^|_)(diode|dio)(_|$)", "diode"),
    (r"(^|_)(nmos|pmos)", "mos"),
)

MOS_KINDS = frozenset({"nmos", "pmos"})

#: Instance line produced by ag_getSch, e.g.
#: ``I M1 pdk_lib/nmos_lvt w=1.2u l=150n nf=4 | D=outn G=inp S=tail B=VSS``
INSTANCE_RE = re.compile(
    r"^I\s+(?P<name>\S+)\s+(?P<master>\S+)\s*(?P<params>.*?)\s*\|\s*(?P<conns>.*)$"
)
PINS_RE = re.compile(r"^PINS\s+(?P<body>.*)$")
NETS_RE = re.compile(r"^NETS\s+\d+\s*(?P<body>.*)$")
SCH_RE = re.compile(r"^SCH\s+(?P<path>\S+)")
KV_RE = re.compile(r"(\S+?)=(\S*)")


def _normalise_net(name: str) -> str:
    return name.strip().rstrip("!").lower()


def classify_net_name(name: str) -> str | None:
    """'VDD!' -> supply_high, 'gnd' -> supply_low, anything else -> None."""
    base = _normalise_net(name)
    stripped = base.rstrip("0123456789_")
    for candidate in (base, stripped):
        if candidate in HIGH_SUPPLY_NAMES:
            return "supply_high"
        if candidate in LOW_SUPPLY_NAMES:
            return "supply_low"
    return None


@dataclass
class Device:
    name: str
    master: str
    params: dict[str, str] = field(default_factory=dict)
    conns: dict[str, str] = field(default_factory=dict)
    kind: str = "unknown"

    # -- geometry ---------------------------------------------------------
    def value(self, key: str) -> float | None:
        raw = self.params.get(key)
        return parse_si(raw) if raw is not None else None

    @property
    def width(self) -> float | None:
        return self.value("w") or self.value("wf")

    @property
    def length(self) -> float | None:
        return self.value("l")

    @property
    def fingers(self) -> float:
        return self.value("nf") or self.value("fingers") or 1.0

    @property
    def multiplier(self) -> float:
        return self.value("m") or self.value("multi") or self.value("mult") or 1.0

    @property
    def strength(self) -> float | None:
        """Total W/L, counting fingers and multiplicity.

        This is the number that sets a mirror ratio or a pair's gm, and the
        one an agent should compare rather than eyeballing ``w``.
        """
        w, length = self.width, self.length
        if w is None or not length:
            return None
        return (w * self.fingers * self.multiplier) / length

    @property
    def total_width(self) -> float | None:
        w = self.width
        return None if w is None else w * self.fingers * self.multiplier

    # -- topology ---------------------------------------------------------
    @property
    def is_mos(self) -> bool:
        return self.kind in MOS_KINDS

    def terminal(self, *names: str) -> str | None:
        for name in names:
            if name in self.conns:
                return self.conns[name]
        return None

    @property
    def drain(self) -> str | None:
        return self.terminal("D", "d", "DRAIN")

    @property
    def gate(self) -> str | None:
        return self.terminal("G", "g", "GATE")

    @property
    def source(self) -> str | None:
        return self.terminal("S", "s", "SOURCE")

    @property
    def bulk(self) -> str | None:
        return self.terminal("B", "b", "BULK", "SUB")

    @property
    def diode_connected(self) -> bool:
        return bool(self.is_mos and self.drain and self.drain == self.gate)

    @property
    def open_terminals(self) -> list[str]:
        return [t for t, net in self.conns.items() if net in ("<open>", "", None)]

    def geometry(self) -> str:
        bits = []
        for key in ("w", "l", "nf", "m"):
            if key in self.params:
                bits.append(f"{key}={self.params[key]}")
        return " ".join(bits)


@dataclass
class Net:
    name: str
    role: str = "signal"
    #: (device name, terminal) for every connection on this net.
    pins: list[tuple[str, str]] = field(default_factory=list)

    @property
    def degree(self) -> int:
        return len(self.pins)

    @property
    def is_supply(self) -> bool:
        return self.role in ("supply_high", "supply_low")


@dataclass
class DiffPair:
    left: str
    right: str
    tail: str
    kind: str
    matched: bool
    mismatch: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "devices": [self.left, self.right], "tail_net": self.tail,
            "kind": self.kind, "matched": self.matched,
            "mismatched_parameters": self.mismatch,
        }


@dataclass
class Mirror:
    reference: str
    outputs: list[str]
    kind: str
    common_source: str
    gate_net: str
    ratios: dict[str, float | None] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "reference": self.reference, "outputs": self.outputs,
            "kind": self.kind, "source_net": self.common_source,
            "gate_net": self.gate_net,
            "ratios": {k: (round(v, 4) if v is not None else None)
                       for k, v in self.ratios.items()},
        }


@dataclass
class Cascode:
    lower: str
    upper: str
    kind: str
    mid_net: str

    def as_dict(self) -> dict:
        return {"lower": self.lower, "upper": self.upper,
                "kind": self.kind, "mid_net": self.mid_net}


@dataclass
class Circuit:
    path: str = ""
    devices: dict[str, Device] = field(default_factory=dict)
    nets: dict[str, Net] = field(default_factory=dict)
    pins: dict[str, str] = field(default_factory=dict)
    skipped_basic: int = 0
    parse_warnings: list[str] = field(default_factory=list)

    # -- construction -----------------------------------------------------
    @classmethod
    def from_netlist(cls, lines: list[str]) -> "Circuit":
        circuit = cls()
        for raw in lines:
            line = raw.strip()
            if not line:
                continue
            if match := SCH_RE.match(line):
                circuit.path = match.group("path")
                continue
            if match := PINS_RE.match(line):
                for token in match.group("body").split():
                    if ":" in token:
                        name, direction = token.split(":", 1)
                        circuit.pins[name] = direction
                continue
            if line.startswith("NETS") or line.startswith("COUNT"):
                if line.startswith("COUNT") and "skipped_basic=" in line:
                    try:
                        circuit.skipped_basic = int(
                            line.split("skipped_basic=")[1].split()[0]
                        )
                    except (IndexError, ValueError):
                        pass
                continue
            if match := INSTANCE_RE.match(line):
                circuit._add_instance(match)
                continue
        circuit._build_nets()
        circuit._classify_nets()
        return circuit

    def _add_instance(self, match: re.Match) -> None:
        name = match.group("name")
        master = match.group("master")
        params = {k: v for k, v in KV_RE.findall(match.group("params") or "")}
        conns = {k: v for k, v in KV_RE.findall(match.group("conns") or "")}
        if name in self.devices:
            self.parse_warnings.append(f"duplicate instance name {name!r}")
        self.devices[name] = Device(
            name=name, master=master, params=params, conns=conns,
            kind=classify_device(master, conns),
        )

    def _build_nets(self) -> None:
        for device in self.devices.values():
            for terminal, net in device.conns.items():
                if not net or net == "<open>":
                    continue
                self.nets.setdefault(net, Net(name=net)).pins.append(
                    (device.name, terminal)
                )
        for pin in self.pins:
            self.nets.setdefault(pin, Net(name=pin))

    def _classify_nets(self) -> None:
        """Work out which nets are supplies, which are bias, which are signals.

        Name matching catches the ordinary cases. Where a design uses local
        names, a net that almost every bulk terminal of one polarity hangs off
        is a supply whatever it is called.
        """
        bulk_votes: dict[str, dict[str, int]] = defaultdict(
            lambda: {"nmos": 0, "pmos": 0}
        )
        for device in self.devices.values():
            if device.is_mos and device.bulk:
                bulk_votes[device.bulk][device.kind] += 1
        # The nets a diode-connected device drives, found once: asked net by
        # net, it was every net against every device (280 transistors: 78,400
        # checks, about 25 ms).
        diode_driven = {d.drain for d in self.devices.values() if d.diode_connected}

        for name, net in self.nets.items():
            named = classify_net_name(name)
            if named:
                net.role = named
                continue
            votes = bulk_votes.get(name)
            if votes and votes["pmos"] >= 2 and votes["nmos"] == 0:
                net.role = "supply_high"
                continue
            if votes and votes["nmos"] >= 2 and votes["pmos"] == 0:
                net.role = "supply_low"
                continue
            if name in self.pins:
                net.role = "pin"
                continue
            # A net that only ever drives gates, and is driven by a
            # diode-connected device, is a bias line rather than a signal.
            terminals = {t for _, t in net.pins}
            if terminals and terminals <= {"G", "g", "GATE"}:
                net.role = "bias"
            elif name in diode_driven and self._only_gates_besides(name):
                net.role = "bias"
        # Anything the netlist mentioned as a pin keeps that role.
        for pin in self.pins:
            if pin in self.nets and not self.nets[pin].is_supply:
                self.nets[pin].role = "pin"

    def _only_gates_besides(self, net: str) -> bool:
        others = [
            (name, terminal) for name, terminal in self.nets[net].pins
            if not (self.devices[name].diode_connected and terminal in ("D", "G"))
        ]
        return bool(others) and all(t in ("G", "g", "GATE") for _, t in others)

    # -- queries ----------------------------------------------------------
    def net_role(self, name: str | None) -> str:
        if not name or name not in self.nets:
            return "unknown"
        return self.nets[name].role

    def is_supply(self, name: str | None) -> bool:
        return self.net_role(name) in ("supply_high", "supply_low")

    def mos_devices(self) -> list[Device]:
        return [d for d in self.devices.values() if d.is_mos]

    # -- structure recognition -------------------------------------------
    def differential_pairs(self) -> list[DiffPair]:
        """Two matched transistors sharing a source that is not a supply."""
        # Only devices of one kind on one source net can pair, so they are
        # grouped first rather than compared device against device: a cell
        # of 280 transistors is 39,060 comparisons, about 10 ms. The pairs
        # come out in the order the device-against-device loop gave them.
        devices = self.mos_devices()
        groups: dict[tuple[str, str], list[int]] = defaultdict(list)
        for n, device in enumerate(devices):
            if device.source and not self.is_supply(device.source):
                groups[(device.kind, device.source)].append(n)
        candidates = sorted((i, j) for members in groups.values()
                            for k, i in enumerate(members) for j in members[k + 1:])
        found: list[DiffPair] = []
        for i, j in candidates:
            a, b = devices[i], devices[j]
            if not a.gate or not b.gate or a.gate == b.gate:
                continue
            if not a.drain or not b.drain or a.drain == b.drain:
                continue
            mismatch = compare_geometry(a, b)
            found.append(DiffPair(
                left=a.name, right=b.name, tail=a.source, kind=a.kind,
                matched=not mismatch, mismatch=mismatch,
            ))
        return found

    def current_mirrors(self) -> list[Mirror]:
        """Devices sharing a gate and a source, one of them diode-connected."""
        groups: dict[tuple[str, str, str], list[Device]] = defaultdict(list)
        for device in self.mos_devices():
            if device.gate and device.source:
                groups[(device.kind, device.gate, device.source)].append(device)

        mirrors: list[Mirror] = []
        for (kind, gate, source), members in groups.items():
            if len(members) < 2:
                continue
            references = [d for d in members if d.diode_connected]
            if not references:
                continue
            reference = references[0]
            outputs = [d for d in members if d.name != reference.name]
            if not outputs:
                continue
            base = reference.strength
            ratios = {
                d.name: (d.strength / base if base and d.strength else None)
                for d in outputs
            }
            mirrors.append(Mirror(
                reference=reference.name,
                outputs=[d.name for d in outputs], kind=kind,
                common_source=source, gate_net=gate, ratios=ratios,
            ))
        return mirrors

    def cascodes(self) -> list[Cascode]:
        """An upper device whose source sits on a lower device's drain."""
        by_drain: dict[str, list[Device]] = defaultdict(list)
        for device in self.mos_devices():
            if device.drain:
                by_drain[device.drain].append(device)

        found: list[Cascode] = []
        for upper in self.mos_devices():
            mid = upper.source
            if not mid or self.is_supply(mid) or upper.diode_connected:
                continue
            for lower in by_drain.get(mid, []):
                if lower.name == upper.name or lower.kind != upper.kind:
                    continue
                if upper.gate == lower.gate:
                    continue            # that is a stacked/series device
                if self.net_role(upper.gate) not in ("bias", "supply_high",
                                                     "supply_low", "unknown"):
                    continue
                found.append(Cascode(lower=lower.name, upper=upper.name,
                                     kind=upper.kind, mid_net=mid))
        return found

    def diode_connected(self) -> list[str]:
        return sorted(d.name for d in self.devices.values() if d.diode_connected)

    def output_devices(self) -> list[str]:
        outputs = {n for n, d in self.pins.items() if "output" in d.lower()}
        return sorted(
            d.name for d in self.mos_devices() if d.drain in outputs
        )

    # -- summary ----------------------------------------------------------
    def summary(self) -> dict:
        pairs = self.differential_pairs()
        mirrors = self.current_mirrors()
        cascodes = self.cascodes()
        kinds: dict[str, int] = defaultdict(int)
        for device in self.devices.values():
            kinds[device.kind] += 1
        return {
            "path": self.path,
            "devices": len(self.devices),
            "by_kind": dict(sorted(kinds.items())),
            "nets": len(self.nets),
            "pins": self.pins,
            "supplies": sorted(
                n for n, net in self.nets.items() if net.is_supply
            ),
            "bias_nets": sorted(
                n for n, net in self.nets.items() if net.role == "bias"
            ),
            "differential_pairs": [p.as_dict() for p in pairs],
            "current_mirrors": [m.as_dict() for m in mirrors],
            "cascodes": [c.as_dict() for c in cascodes],
            "diode_connected": self.diode_connected(),
            "output_devices": self.output_devices(),
            "skipped_basic": self.skipped_basic,
            "parse_warnings": self.parse_warnings,
            "description": describe(self, pairs, mirrors, cascodes),
        }


def classify_device(master: str, conns: dict[str, str] | None = None) -> str:
    """Work out what a device is, from its master cell and its terminals."""
    cell = master.split("/")[-1].lower()
    for pattern, kind in CELL_PATTERNS:
        if re.search(pattern, cell):
            if kind == "mos" and conns:
                return "nmos" if "nch" in cell else "pmos"
            return kind
    terminals = set(conns or {})
    if {"D", "G", "S"} <= terminals:
        return "mos"
    if {"PLUS", "MINUS"} <= terminals:
        return "two_terminal"
    return "unknown"


#: Parameters that must match for two devices to be a matched pair. Compared
#: as numbers where possible, so 1.2u and 1.2e-06 are the same answer.
MATCH_PARAMS = ("w", "l", "nf", "m")


def compare_geometry(a: Device, b: Device) -> list[str]:
    """Which of the matching parameters differ between two devices."""
    differences: list[str] = []
    for key in MATCH_PARAMS:
        left, right = a.params.get(key), b.params.get(key)
        if left is None and right is None:
            continue
        if left == right:
            continue
        lv, rv = parse_si(left or ""), parse_si(right or "")
        if lv is not None and rv is not None:
            if lv == rv or (rv and abs(lv - rv) / abs(rv) < 1e-9):
                continue
        differences.append(f"{key}: {a.name}={left} vs {b.name}={right}")
    return differences


def describe(circuit: "Circuit", pairs, mirrors, cascodes) -> str:
    """One readable line about what this circuit appears to be."""
    if not circuit.devices:
        return "no devices found"
    bits = [f"{len(circuit.devices)} devices"]
    if pairs:
        bits.append(f"{len(pairs)} differential pair{'s' * (len(pairs) > 1)}")
    if mirrors:
        branches = sum(len(m.outputs) for m in mirrors)
        bits.append(f"{len(mirrors)} current mirror{'s' * (len(mirrors) > 1)} "
                    f"({branches} output branch{'es' * (branches > 1)})")
    if cascodes:
        bits.append(f"{len(cascodes)} cascode{'s' * (len(cascodes) > 1)}")
    shape = ""
    if pairs and mirrors:
        shape = (" — looks like an amplifier: a differential input pair with "
                 "mirrored loads or biasing")
    elif mirrors and not pairs:
        shape = " — looks like a bias or reference network"
    return ", ".join(bits) + shape
