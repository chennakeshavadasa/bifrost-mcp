"""The shared filesystem: the fast channel that needs nothing opened.

An EDA shop almost always has one already mounted. Using it needs nobody's
permission, which makes it the first thing to try -- but the same directory
has two names, and a mapping that has not been proven end to end is a way to
read the wrong file for a whole session without noticing.
"""

from __future__ import annotations

import pytest

from bifrost_mcp.config import Config
from bifrost_mcp.errors import PdkBoundaryViolation
from bifrost_mcp.guard import Guard
from bifrost_mcp.sharedfs import (
    Mapping,
    SharedFs,
    candidates,
    find_mapping,
    make_nonce,
    probe_result,
)
from bifrost_mcp.transport import READ, WRITE

REMOTE = "/proj/afe/.bifrost/fsprobe.txt"


def opener(contents: dict):
    def read(path: str) -> str:
        if path not in contents:
            raise FileNotFoundError(path)
        return contents[path]
    return read


# ------------------------------------------------------------ the search
def test_the_identity_mapping_is_tried_first() -> None:
    """An automounted home often has the same path on both machines."""
    assert candidates(REMOTE)[0] == REMOTE


def test_the_usual_mount_points_are_searched() -> None:
    found = candidates(REMOTE)
    assert "/mnt/eda/proj/afe/.bifrost/fsprobe.txt" in found
    assert "/net/proj/afe/.bifrost/fsprobe.txt" in found


def test_a_site_specific_path_is_searched_before_the_guesses() -> None:
    found = candidates(REMOTE, extra=("/company/share",))
    assert found[0] == "/company/share/proj/afe/.bifrost/fsprobe.txt"


# ------------------------------------------------------- proving a mapping
def test_a_mapping_is_found_where_the_nonce_is() -> None:
    nonce = make_nonce()
    fs = find_mapping(REMOTE, nonce,
                      opener=opener({"/mnt/eda/proj/afe/.bifrost/fsprobe.txt": nonce}))
    assert fs == Mapping("/proj/afe/.bifrost", "/mnt/eda/proj/afe/.bifrost", nonce)


def test_the_identity_case_is_recognised() -> None:
    nonce = make_nonce()
    fs = find_mapping(REMOTE, nonce, opener=opener({REMOTE: nonce}))
    assert fs.local_prefix == "/proj/afe/.bifrost"


def test_a_file_of_the_right_name_that_is_the_wrong_file_is_rejected() -> None:
    """The dangerous case, and the reason for a nonce.

    A stale copy left on a local disk has the right path and the wrong
    contents. Accepting it would read last week's results for the rest of
    the session, silently, with nothing to suggest anything was wrong.
    """
    nonce = make_nonce()
    stale = {"/mnt/eda/proj/afe/.bifrost/fsprobe.txt": "vvfs-from-last-tuesday"}
    assert find_mapping(REMOTE, nonce, opener=opener(stale)) is None


def test_no_share_mounted_yields_no_mapping() -> None:
    assert find_mapping(REMOTE, make_nonce(), opener=opener({})) is None


def test_an_unreadable_candidate_does_not_stop_the_search() -> None:
    nonce = make_nonce()

    def read(path: str) -> str:
        if path == REMOTE:
            raise PermissionError(path)
        if path == "/net/proj/afe/.bifrost/fsprobe.txt":
            return nonce
        raise FileNotFoundError(path)

    assert find_mapping(REMOTE, nonce, opener=read).local_prefix \
        == "/net/proj/afe/.bifrost"


def test_nonces_do_not_repeat() -> None:
    assert len({make_nonce() for _ in range(200)}) == 200


# ------------------------------------------------------------- translating
@pytest.mark.parametrize("remote,expected", [
    ("/proj/afe/sim/out.txt", "/mnt/eda/proj/afe/sim/out.txt"),
    ("/proj/afe", "/mnt/eda/proj/afe"),
    ("/proj/afe/a/b/c.scs", "/mnt/eda/proj/afe/a/b/c.scs"),
])
def test_paths_under_the_share_translate(remote: str, expected: str) -> None:
    assert Mapping("/proj/afe", "/mnt/eda/proj/afe").to_local(remote) == expected


@pytest.mark.parametrize("outside", [
    "/proj/other/sim.txt", "/home/designer/notes", "/proj/afe2/x",
])
def test_paths_outside_the_share_do_not_translate(outside: str) -> None:
    """Not an error: that path is simply served by another channel."""
    assert Mapping("/proj/afe", "/mnt/eda/proj/afe").to_local(outside) is None


# ------------------------------------------------------------- the probe
def test_a_proven_share_offers_reads_and_writes() -> None:
    probe = probe_result(Mapping("/proj", "/mnt/eda/proj", "nonce"))
    assert probe.can(READ) and probe.can(WRITE)
    assert "/mnt/eda/proj" in probe.note


def test_an_unproven_share_offers_nothing() -> None:
    probe = probe_result(None)
    assert not probe.available
    assert not probe.caps


def test_the_share_outranks_ssh_because_it_costs_nothing_to_use() -> None:
    from bifrost_mcp.sshlink import Target, probe_from
    share = probe_result(Mapping("/proj", "/mnt/eda/proj"))
    ssh = probe_from(Target(host="eda1"), reachable=True, how="paramiko")
    assert share.rank < ssh.rank


# --------------------------------------------- the boundary holds here too
def test_the_pdk_boundary_applies_to_the_share() -> None:
    """A mounted PDK is still a black box.

    This is the channel where forgetting would be easiest -- the files are
    right there, readable with open(). That is exactly why the check sits in
    the read path rather than in the transport that happens to be slow.
    """
    cfg = Config()
    guard = Guard(cfg)
    guard.pdk.declare("/opt/pdk/demo_pdk")
    fs = SharedFs(cfg, guard, shell=None)
    fs.mapping = Mapping("/opt/pdk", "/mnt/eda/pdk", "nonce")
    with pytest.raises(PdkBoundaryViolation):
        fs.read_file("/opt/pdk/demo_pdk/models/demo.scs")
