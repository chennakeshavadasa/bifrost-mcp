"""Operating point: regions and gm/ID, the first verification tier."""

from __future__ import annotations

import pytest

from bifrost_mcp.opcheck import (
    check,
    check_h4,
    device_roles,
    parse_op_table,
    summarise,
)
from bifrost_mcp.topology import Circuit

OTA = """
I M1 pdk_lib/nmos_lvt w=1.2u l=120n nf=4 | D=n1 G=inp S=tail B=VSS
I M2 pdk_lib/nmos_lvt w=1.2u l=120n nf=4 | D=out G=inn S=tail B=VSS
I M3 pdk_lib/pmos_lvt w=2u l=400n nf=4 | D=n1 G=n1 S=VDD B=VDD
I M4 pdk_lib/pmos_lvt w=2u l=400n nf=4 | D=out G=n1 S=VDD B=VDD
I M5 pdk/nch w=4u l=500n nf=4 | D=tail G=vb S=VSS B=VSS
PINS inp:input inn:input out:output VDD:inputOutput VSS:inputOutput
""".strip().splitlines()

HEALTHY = """
OP M1 region=2 id=2.5e-05 gm=4.0e-04 gds=4.0e-06 vgs=0.62 vds=0.45 vth=0.41
OP M2 region=2 id=2.5e-05 gm=4.0e-04 gds=4.0e-06 vgs=0.62 vds=0.45 vth=0.41
OP M3 region=2 id=2.5e-05 gm=1.5e-04 gds=2.0e-06 vgs=0.70 vds=0.55 vth=0.45
OP M4 region=2 id=2.5e-05 gm=1.5e-04 gds=2.0e-06 vgs=0.70 vds=0.55 vth=0.45
OP M5 region=2 id=5.0e-05 gm=5.0e-04 gds=1.0e-06 vgs=0.75 vds=0.40 vdsat=0.20
"""


@pytest.fixture
def circuit() -> Circuit:
    return Circuit.from_netlist(OTA)


def kinds(findings) -> set[str]:
    return {f.kind for f in findings}


# -- parsing ----------------------------------------------------------------
def test_the_op_table_parses() -> None:
    points = parse_op_table(HEALTHY)
    assert sorted(points) == ["M1", "M2", "M3", "M4", "M5"]
    assert points["M1"].get("gm") == pytest.approx(4.0e-4)
    assert points["M1"].region_text == "saturation"


def test_derived_quantities_are_what_a_designer_would_compute() -> None:
    point = parse_op_table(HEALTHY)["M1"]
    assert point.gm_id == pytest.approx(16.0)        # 400u / 25u
    assert point.gain == pytest.approx(100.0)        # gm / gds


def test_ids_and_id_are_the_same_thing() -> None:
    points = parse_op_table("OP M1 region=2 ids=1e-05 gm=1e-04\n")
    assert points["M1"].get("ids") == pytest.approx(1e-5)


def test_lines_that_are_not_op_lines_are_ignored() -> None:
    points = parse_op_table("some log noise\nOPCOUNT 1\nOP M1 region=2 id=1e-5\n")
    assert list(points) == ["M1"]


# -- regions ----------------------------------------------------------------
def test_a_healthy_circuit_raises_nothing_serious(circuit: Circuit) -> None:
    findings = check(parse_op_table(HEALTHY), circuit)
    assert [f for f in findings if f.severity == "high"] == []


def test_a_device_in_triode_is_the_headline(circuit: Circuit) -> None:
    table = HEALTHY.replace("OP M3 region=2", "OP M3 region=1")
    finding = [f for f in check(parse_op_table(table), circuit)
               if f.kind == "device_in_triode"][0]
    assert finding.severity == "high"
    assert "fiction" in finding.detail


def test_a_device_that_is_off_is_caught(circuit: Circuit) -> None:
    table = HEALTHY.replace("OP M5 region=2", "OP M5 region=0")
    assert "device_in_cutoff" in kinds(check(parse_op_table(table), circuit))


def test_subthreshold_matters_more_for_a_pair_than_a_load(circuit: Circuit) -> None:
    pair = check(parse_op_table(HEALTHY.replace("OP M1 region=2", "OP M1 region=3")),
                 circuit)
    load = check(parse_op_table(HEALTHY.replace("OP M3 region=2", "OP M3 region=3")),
                 circuit)
    pair_severity = [f.severity for f in pair if f.kind == "device_subthreshold"][0]
    load_severity = [f.severity for f in load if f.kind == "device_subthreshold"][0]
    assert pair_severity == "medium" and load_severity == "low"


# -- gm/ID ------------------------------------------------------------------
def test_gm_id_matching_the_plan_passes_quietly(circuit: Circuit) -> None:
    findings = check(parse_op_table(HEALTHY), circuit, plan={"M1": {"gm_id": 16.0}})
    assert "gm_id_off_plan" not in kinds(findings)


def test_gm_id_away_from_the_plan_is_high(circuit: Circuit) -> None:
    """The sizing method chose that point for a reason."""
    finding = [f for f in check(parse_op_table(HEALTHY), circuit,
                                plan={"M1": {"gm_id": 8.0}})
               if f.kind == "gm_id_off_plan"][0]
    assert finding.severity == "high"
    assert "sized for" in finding.detail


def test_an_unusual_gm_id_without_a_plan_is_only_medium(circuit: Circuit) -> None:
    table = HEALTHY.replace("OP M1 region=2 id=2.5e-05 gm=4.0e-04",
                            "OP M1 region=2 id=2.5e-05 gm=5.0e-05")
    finding = [f for f in check(parse_op_table(table), circuit)
               if f.kind == "gm_id_unusual"][0]
    assert finding.severity == "medium"
    assert "strong inversion" in finding.detail


def test_roles_come_from_the_topology(circuit: Circuit) -> None:
    roles = device_roles(circuit)
    assert roles["M1"] == "differential pair"
    assert roles["M3"] == "current mirror reference"
    assert roles["M5"] == "tail"


# -- headroom ---------------------------------------------------------------
def test_a_device_barely_in_saturation_is_flagged(circuit: Circuit) -> None:
    table = HEALTHY.replace("vds=0.40 vdsat=0.20", "vds=0.22 vdsat=0.20")
    finding = [f for f in check(parse_op_table(table), circuit)
               if f.kind == "tight_headroom"][0]
    assert "slow corner" in finding.detail


# -- H4 ---------------------------------------------------------------------
def test_a_load_with_too_much_gm_breaks_the_h4_rule(circuit: Circuit) -> None:
    table = HEALTHY.replace("OP M3 region=2 id=2.5e-05 gm=1.5e-04",
                            "OP M3 region=2 id=2.5e-05 gm=3.6e-04")
    finding = [f for f in check_h4(circuit, parse_op_table(table))
               if f.kind == "h4_load_gm_too_high"][0]
    assert "set the noise" in finding.detail


def test_a_well_sized_load_passes_h4(circuit: Circuit) -> None:
    assert "h4_load_gm_too_high" not in kinds(check_h4(circuit, parse_op_table(HEALTHY)))


def test_short_mirrors_break_the_h4_rule() -> None:
    netlist = [line.replace("l=400n", "l=120n") for line in OTA]
    circuit = Circuit.from_netlist(netlist)
    finding = [f for f in check_h4(circuit) if f.kind == "h4_short_mirror"][0]
    assert "current source" in finding.detail


def test_long_mirrors_pass_h4(circuit: Circuit) -> None:
    assert "h4_short_mirror" not in kinds(check_h4(circuit))


# -- summary ----------------------------------------------------------------
def test_the_summary_counts_regions(circuit: Circuit) -> None:
    points = parse_op_table(HEALTHY)
    out = summarise(points, check(points, circuit))
    assert out["regions"]["saturation"] == 5
    assert "5/5 devices in saturation" in out["headline"]


def test_an_empty_file_is_an_error_not_a_pass() -> None:
    findings = check({}, None)
    assert findings[0].kind == "no_operating_point"
    assert findings[0].severity == "high"
