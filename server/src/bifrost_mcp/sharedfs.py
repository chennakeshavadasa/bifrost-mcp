"""The shared filesystem: the fast channel that needs nothing opened.

An EDA shop almost always has one. ``/proj``, ``/home``, the scratch area --
mounted by NFS or an automounter on every workstation in the building,
including the one the designer is sitting at. If this machine can see the
same directory the EDA server writes to, then a result file is an ordinary
local file: no socket, no port, no policy exception, no key to issue.

That makes it worth probing before anything else. SSH is the obvious fast
channel and it is the one that needs a request to IT; a share that is already
mounted needs nobody's permission because the access is one the account
already has.

The catch is that the same directory has two names -- ``/proj/afe`` on the
EDA box may be ``/mnt/eda/proj/afe`` here, or an identical path, or not
present at all. The mapping cannot be guessed, so it is **measured**: a nonce
is written on the far side through whatever channel already works, and the
candidate local paths are searched for it. A mapping that has not been proven
end to end is not used.

Reads and writes are plain file I/O once the mapping holds, which makes this
the fastest channel available and the only one that is free.
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from .transport import READ, WRITE, Probe

#: Where a share is usually mounted on a workstation, searched when the
#: designer has not said. Deliberately short: a wrong guess that happens to
#: contain the nonce would be a correct mapping anyway, but a long search of
#: an automounter's tree is slow and can trigger mounts nobody wanted.
COMMON_PREFIXES = (
    "", "/net", "/mnt", "/mnt/eda", "/Volumes", "/auto", "/import",
)

NONCE_DIR = "~/.bifrost"


def make_nonce() -> str:
    return "vvfs-" + secrets.token_hex(12)


def candidates(remote_path: str,
               extra: tuple[str, ...] = ()) -> list[str]:
    """Local paths that might be the same file as *remote_path*.

    The identity mapping is first and is the common case: an automounted
    home directory often has the same path everywhere.
    """
    remote = remote_path.lstrip("/")
    out: list[str] = []
    for prefix in (*extra, *COMMON_PREFIXES):
        path = os.path.join(prefix, remote) if prefix else "/" + remote
        if path not in out:
            out.append(path)
    return out


@dataclass(frozen=True)
class Mapping:
    """A proven correspondence between a remote prefix and a local one."""

    remote_prefix: str
    local_prefix: str
    proven_with: str = ""

    def to_local(self, remote_path: str) -> str | None:
        """The local path for *remote_path*, or None if it is not under the share."""
        rp = os.path.normpath(remote_path)
        prefix = os.path.normpath(self.remote_prefix)
        if rp == prefix:
            return self.local_prefix
        if not rp.startswith(prefix.rstrip("/") + "/"):
            return None
        return os.path.join(self.local_prefix, rp[len(prefix):].lstrip("/"))

    def as_dict(self) -> dict:
        return {"remote_prefix": self.remote_prefix,
                "local_prefix": self.local_prefix,
                "proven_with": self.proven_with}


def find_mapping(remote_file: str, nonce: str,
                 extra: tuple[str, ...] = (),
                 opener=None) -> Mapping | None:
    """Find which local path holds the file just written on the far side.

    *opener* reads a candidate and is injected so this is testable without a
    mount. The nonce must match exactly: a file of the right name that is not
    the right file is the dangerous case, because a stale copy on a local
    disk would be silently read instead of the real result for the rest of
    the session.
    """
    read = opener or _read_text
    remote_dir = os.path.dirname(os.path.normpath(remote_file))
    for candidate in candidates(remote_file, extra):
        try:
            if read(candidate).strip() != nonce:
                continue
        except (OSError, UnicodeDecodeError):
            continue
        local_dir = os.path.dirname(candidate)
        return Mapping(remote_dir, local_dir, proven_with=nonce)
    return None


def _read_text(path: str) -> str:
    return Path(path).read_text(encoding="utf-8", errors="replace")


def probe_result(mapping: Mapping | None, note: str = "") -> Probe:
    if mapping is None:
        return Probe(
            "sharedfs", False, frozenset(), rank=5,
            note=note or ("no local path holds the file written on the EDA "
                          "box, so no share is mounted here"),
        )
    return Probe(
        "sharedfs", True, frozenset({READ, WRITE}), rank=5,
        note=f"{mapping.remote_prefix} is {mapping.local_prefix} here",
        throughput=200_000_000,
    )


class SharedFs:
    """Read and write the EDA box's files as local files, once proven."""

    def __init__(self, cfg, guard, shell) -> None:
        self.cfg = cfg
        self.guard = guard
        self.shell = shell
        self.mapping: Mapping | None = None

    def probe(self) -> Probe:
        if not self.cfg.sharedfs.enabled:
            return probe_result(None, "disabled in config")
        home = self.cfg.remote.home
        nonce = make_nonce()
        remote_file = f"{home}/fsprobe.txt"
        written = self.shell.run(
            f"mkdir -p {home} && printf %s {nonce} > {remote_file} && "
            f"echo ok", timeout_s=60.0)
        if written.exit_code != 0:
            return probe_result(None, "could not write a probe file on the box")

        extra = tuple(p for p in self.cfg.sharedfs.search_paths if p)
        self.mapping = find_mapping(remote_file, nonce, extra)
        return probe_result(self.mapping)

    def local_path(self, remote_path: str) -> str | None:
        return self.mapping.to_local(remote_path) if self.mapping else None

    def read_file(self, path: str, *, max_bytes: int = 2_000_000) -> bytes:
        self.guard.check_stop()
        self.guard.pdk.vet_read(path, what="shared filesystem read",
                                tool="sharedfs")
        local = self.local_path(path)
        if local is None:
            raise FileNotFoundError(
                f"{path} is not under the share proven for this session "
                f"({self.mapping.remote_prefix if self.mapping else 'none'})"
            )
        with open(local, "rb") as handle:
            return handle.read(max_bytes)

    def put_file(self, data: bytes, remote_path: str) -> dict:
        """Write through the share, then verify from the far side.

        Writing locally and seeing no error proves the local filesystem
        accepted it, not that the EDA box sees the same bytes -- a stale
        automount or a cache can make those different. The far side is asked
        for a checksum, same as every other transport.
        """
        self.guard.check_stop()
        self.guard.vet_text(remote_path)
        local = self.local_path(remote_path)
        if local is None:
            raise FileNotFoundError(
                f"{remote_path} is not under the proven share")
        os.makedirs(os.path.dirname(local), exist_ok=True)
        with open(local, "wb") as handle:
            handle.write(data)

        from .sshlink import remote_digest_command, verify_write
        check = self.shell.run(remote_digest_command(remote_path),
                               timeout_s=60.0)
        ok, note = verify_write(data, check.stdout)
        if not ok:
            raise OSError(
                f"wrote {local} but the EDA box does not agree: {note}. "
                "The share may be cached or may not be the same filesystem."
            )
        return {"remote_path": remote_path, "local_path": local,
                "bytes": len(data), "verified": True, "transport": "sharedfs",
                "note": note}
