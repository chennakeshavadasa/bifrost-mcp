"""Node migration: run their porting script, then check the circuit survived.

Replacing a company's porting flow would be a bad trade -- those scripts have
years of trust that a new tool has not earned. What is missing is what
happens around the port: nobody checks that the circuit that came out is the
circuit that went in.
"""

from __future__ import annotations

import pytest
from test_topology import OTA_5T

from bifrost_mcp.migrate import (
    Hook,
    MigrationError,
    compare,
    fingerprint,
    ratios_match,
    whats_next,
)
from bifrost_mcp.topology import Circuit


def circuit(*replacements):
    lines = list(OTA_5T)
    for old, new in replacements:
        lines = [ln.replace(old, new) for ln in lines]
    return Circuit.from_netlist(lines)


@pytest.fixture
def source():
    return fingerprint(circuit())


# ------------------------------------------------------------- the hook
def test_a_hook_is_rendered_with_every_value_quoted() -> None:
    """A library name with a space must not become two arguments."""
    hook = Hook("port", "port.sh {src_lib} {src_cell} {dst_lib} {dst_cell}")
    out = hook.render(src_lib="my lib", src_cell="ota", dst_lib="new_node_lib",
                      dst_cell="ota")
    assert "'my lib'" in out and out.startswith("port.sh ")


def test_an_unknown_placeholder_is_refused_rather_than_expanded() -> None:
    """A placeholder that silently becomes nothing is how a script runs
    against the wrong library."""
    with pytest.raises(MigrationError, match="not a placeholder"):
        Hook("port", "port.sh {src_libr} {dst_lib}").validate()


def test_a_missing_value_is_refused_rather_than_guessed() -> None:
    hook = Hook("port", "port.sh {src_lib} {dst_lib}")
    with pytest.raises(MigrationError, match="dst_lib"):
        hook.render(src_lib="demo_lib")


def test_an_empty_hook_is_refused() -> None:
    with pytest.raises(MigrationError, match="empty"):
        Hook("port", "   ").validate()


def test_a_hook_reports_the_placeholders_it_uses() -> None:
    hook = Hook("port", "p.sh {src_lib} {dst_lib} {dst_pdk}")
    assert hook.as_dict()["placeholders"] == ["dst_lib", "dst_pdk", "src_lib"]


# -------------------------------------------------------- the fingerprint
def test_the_fingerprint_reads_the_circuit_not_its_summary(source) -> None:
    """summary() reports a device *count*.

    Building the fingerprint from that dict produced an empty one, which
    compared equal to everything and reported every port as perfect.
    """
    assert len(source.devices) == 5
    assert source.pairs == [("M1", "M2")]
    assert source.mirrors[0]["ratios"] == {"M4": 1.0}


# ------------------------------------------------------- what must survive
def test_an_identical_port_held(source) -> None:
    out = compare(source, source)
    assert out["structure_held"] and not out["findings"]


def test_resizing_everything_is_not_a_failure(source) -> None:
    """Sizes are *expected* to change. That is what porting is."""
    ported = fingerprint(circuit(("w=1.2u", "w=0.8u"), ("l=120n", "l=60n")))
    assert compare(source, ported)["structure_held"]


def test_a_dropped_device_is_caught(source) -> None:
    fewer = fingerprint(circuit())
    fewer.devices.pop("M5")
    out = compare(source, fewer)
    assert not out["structure_held"]
    assert out["findings"][0]["kind"] == "devices_lost"


def test_an_added_device_is_flagged_but_not_fatal(source) -> None:
    """A kit may legitimately need explicit bulk ties or dummies."""
    more = fingerprint(circuit())
    more.devices["MDUM"] = {"w": "1u", "l": "120n"}
    out = compare(source, more)
    assert out["structure_held"]
    assert out["findings"][0]["kind"] == "devices_added"


def test_a_pair_that_stopped_matching_is_caught(source) -> None:
    """Input-referred offset, and a parameter dump looks unremarkable."""
    ported = fingerprint(circuit(("I M2 pdk_lib/nmos_lvt w=1.2u l=120n nf=4",
                                  "I M2 pdk_lib/nmos_lvt w=2.4u l=120n nf=2")))
    out = compare(source, ported)
    assert not out["structure_held"]
    assert any(f["kind"] == "pair_broken" for f in out["findings"])


def test_a_drifted_mirror_ratio_is_caught(source) -> None:
    """1:4 built from unit devices can return as 1:3.9 after width snapping,
    and it matches far worse than the number suggests."""
    drifted = fingerprint(circuit())
    drifted.mirrors[0]["ratios"] = {"M4": 1.2}
    out = compare(source, drifted)
    assert not out["structure_held"]
    assert out["findings"][0]["kind"] == "mirror_ratio_drifted"


def test_a_ratio_inside_tolerance_is_not_reported(source) -> None:
    close = fingerprint(circuit())
    close.mirrors[0]["ratios"] = {"M4": 1.01}
    assert compare(source, close)["structure_held"]


# ------------------------------------------------------------- the ratios
def test_reordered_outputs_are_not_a_drifted_ratio() -> None:
    """Comparing positionally would call this a regression and train people
    to ignore the finding that matters."""
    assert ratios_match({"M4": 1.0, "M5": 2.0}, {"M5": 2.0, "M4": 1.0})


def test_a_missing_output_is_a_mismatch() -> None:
    assert not ratios_match({"M4": 1.0, "M5": 2.0}, {"M4": 1.0})


@pytest.mark.parametrize("before,after,same", [
    ({"M4": 4.0}, {"M4": 4.0}, True),
    ({"M4": 4.0}, {"M4": 4.05}, True),
    ({"M4": 4.0}, {"M4": 3.8}, False),
    ({"M4": 0.0}, {"M4": 0.0}, True),
    ({"M4": 0.0}, {"M4": 1.0}, False),
])
def test_ratio_tolerance(before, after, same) -> None:
    assert ratios_match(before, after) is same


# ---------------------------------------------------- the port is not done
def test_the_report_says_what_still_has_to_happen() -> None:
    """The schematic existing is the step that feels like finishing.

    None of the old evidence transfers: a different process is a different
    circuit until it has been measured on that process.
    """
    todo = " ".join(whats_next("new_node_lib/ota_5t"))
    assert "gmid_characterise" in todo
    assert "check_operating_point" in todo
    assert "ledger for new_node_lib/ota_5t starts empty" in todo
    assert "corners" in todo
