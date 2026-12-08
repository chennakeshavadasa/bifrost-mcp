"""Turning a netlist into a circuit: parsing, classification, recognition."""

from __future__ import annotations

import pytest

from bifrost_mcp.topology import (
    Circuit,
    classify_device,
    classify_net_name,
    compare_geometry,
)

# A textbook five-transistor OTA. Nothing here is from a real PDK.
OTA_5T = """
SCH demo/ota_5t/schematic
COUNT instances=5 skipped_basic=19
I M1 pdk_lib/nmos_lvt w=1.2u l=120n nf=4 m=1 | D=n1 G=inp S=tail B=VSS
I M2 pdk_lib/nmos_lvt w=1.2u l=120n nf=4 m=1 | D=out G=inn S=tail B=VSS
I M3 pdk_lib/pmos_lvt w=2.0u l=200n nf=4 m=1 | D=n1 G=n1 S=VDD B=VDD
I M4 pdk_lib/pmos_lvt w=2.0u l=200n nf=4 m=1 | D=out G=n1 S=VDD B=VDD
I M5 pdk_lib/nmos w=4.0u l=500n nf=4 m=1 | D=tail G=vb S=VSS B=VSS
PINS inp:input inn:input out:output vb:input VDD:inputOutput VSS:inputOutput
NETS 6 n1 out tail inp inn vb
""".strip().splitlines()

# Telescopic cascode: two cascode devices over a differential pair.
CASCODE = """
SCH demo/casc/schematic
I M1 pdk/nch w=2u l=100n nf=4 | D=a G=inp S=tail B=VSS
I M2 pdk/nch w=2u l=100n nf=4 | D=b G=inn S=tail B=VSS
I M1C pdk/nch w=2u l=100n nf=4 | D=outn G=vcn S=a B=VSS
I M2C pdk/nch w=2u l=100n nf=4 | D=outp G=vcn S=b B=VSS
I MT pdk/nch w=8u l=500n nf=8 | D=tail G=vb S=VSS B=VSS
PINS inp:input inn:input outp:output outn:output VSS:inputOutput
""".strip().splitlines()

# A 1:3 mirror built properly from unit devices, and a reference leg.
MIRROR_3X = """
SCH demo/mirror/schematic
I MREF pdk/nch w=1u l=400n nf=2 m=1 | D=vb G=vb S=VSS B=VSS
I MOUT pdk/nch w=1u l=400n nf=2 m=3 | D=load G=vb S=VSS B=VSS
PINS load:output VSS:inputOutput
""".strip().splitlines()


def test_instance_lines_parse() -> None:
    circuit = Circuit.from_netlist(OTA_5T)
    assert len(circuit.devices) == 5
    m1 = circuit.devices["M1"]
    assert m1.master == "pdk_lib/nmos_lvt"
    assert m1.params == {"w": "1.2u", "l": "120n", "nf": "4", "m": "1"}
    assert m1.conns == {"D": "n1", "G": "inp", "S": "tail", "B": "VSS"}
    assert circuit.path == "demo/ota_5t/schematic"
    assert circuit.skipped_basic == 19
    assert circuit.pins["out"] == "output"


def test_geometry_is_computed_the_way_a_designer_thinks() -> None:
    circuit = Circuit.from_netlist(OTA_5T)
    m1 = circuit.devices["M1"]
    assert m1.width == pytest.approx(1.2e-6)
    assert m1.length == pytest.approx(120e-9)
    assert m1.fingers == 4 and m1.multiplier == 1
    assert m1.total_width == pytest.approx(4.8e-6)
    # strength is total W/L, which is what sets gm and mirror ratios
    assert m1.strength == pytest.approx(4.8e-6 / 120e-9)


@pytest.mark.parametrize("master,expected", [
    ("pdk_lib/nmos", "nmos"), ("pdk_lib/pmos", "pmos"),
    ("pdk_lib/nmos_lvt", "nmos"), ("pdk_lib/pmos_lvt", "pmos"),
    # the other family names real kits use, bare and with a variant prefix
    ("pdk/nch", "nmos"), ("pdk/pch", "pmos"),
    ("pdk/nfet", "nmos"), ("pdk/hv_pfet", "pmos"),
    ("pdk/rpoly", "resistor"), ("pdk/mimcap", "capacitor"),
    ("analogLib/vdc", "vsource"), ("analogLib/idc", "isource"),
    ("pdk/spiral_ind", "inductor"), ("weird/thing", "unknown"),
])
def test_device_kinds_come_from_the_master_cell(master: str, expected: str) -> None:
    assert classify_device(master) == expected


def test_a_mos_is_recognised_by_its_terminals_if_the_name_is_odd() -> None:
    assert classify_device("house/widget", {"D": "a", "G": "b", "S": "c"}) == "mos"


@pytest.mark.parametrize("name,role", [
    ("VDD", "supply_high"), ("vdd!", "supply_high"), ("AVDD", "supply_high"),
    ("VSS", "supply_low"), ("gnd", "supply_low"), ("VSSA", "supply_low"),
    ("VDD1", "supply_high"), ("out", None), ("tail", None),
])
def test_supply_names_are_recognised(name: str, role) -> None:
    assert classify_net_name(name) == role


def test_a_locally_named_supply_is_found_by_its_bulk_connections() -> None:
    """Not every design calls its rails VDD and VSS."""
    netlist = """
I M1 pdk/pch w=1u l=100n | D=a G=b S=rail_p B=rail_p
I M2 pdk/pch w=1u l=100n | D=c G=d S=rail_p B=rail_p
I M3 pdk/nch w=1u l=100n | D=a G=b S=rail_n B=rail_n
I M4 pdk/nch w=1u l=100n | D=c G=d S=rail_n B=rail_n
""".strip().splitlines()
    circuit = Circuit.from_netlist(netlist)
    assert circuit.net_role("rail_p") == "supply_high"
    assert circuit.net_role("rail_n") == "supply_low"


# -- differential pairs -----------------------------------------------------
def test_a_differential_pair_is_found_and_called_matched() -> None:
    circuit = Circuit.from_netlist(OTA_5T)
    pairs = circuit.differential_pairs()
    assert len(pairs) == 1
    pair = pairs[0]
    assert {pair.left, pair.right} == {"M1", "M2"}
    assert pair.tail == "tail" and pair.kind == "nmos"
    assert pair.matched and pair.mismatch == []


def test_a_mismatched_pair_is_reported_with_what_differs() -> None:
    netlist = [line.replace("I M2 pdk_lib/nmos_lvt w=1.2u l=120n nf=4",
                            "I M2 pdk_lib/nmos_lvt w=2.4u l=120n nf=2")
               for line in OTA_5T]
    pair = Circuit.from_netlist(netlist).differential_pairs()[0]
    assert not pair.matched
    assert any("w:" in m for m in pair.mismatch)
    assert any("nf:" in m for m in pair.mismatch)


def test_two_devices_on_a_supply_are_not_a_differential_pair() -> None:
    """Sharing VSS is not sharing a tail."""
    netlist = """
I M1 pdk/nch w=1u l=100n | D=a G=inp S=VSS B=VSS
I M2 pdk/nch w=1u l=100n | D=b G=inn S=VSS B=VSS
""".strip().splitlines()
    assert Circuit.from_netlist(netlist).differential_pairs() == []


def test_devices_sharing_a_gate_are_not_a_differential_pair() -> None:
    netlist = """
I M1 pdk/nch w=1u l=100n | D=a G=g S=tail B=VSS
I M2 pdk/nch w=1u l=100n | D=b G=g S=tail B=VSS
""".strip().splitlines()
    assert Circuit.from_netlist(netlist).differential_pairs() == []


def _pairs_device_against_device(circuit: Circuit) -> list[tuple]:
    """The definition differential_pairs keeps, checked the slow way: every
    two transistors of one kind sharing a source that is not a supply, with
    different gates and different drains, in device order."""
    found, devices = [], circuit.mos_devices()
    for i, a in enumerate(devices):
        for b in devices[i + 1:]:
            if (a.kind == b.kind and a.source and a.source == b.source
                    and not circuit.is_supply(a.source)
                    and a.gate and b.gate and a.gate != b.gate
                    and a.drain and b.drain and a.drain != b.drain):
                found.append((a.name, b.name, a.source, a.kind, compare_geometry(a, b)))
    return found


def test_differential_pairs_are_the_ones_device_against_device_finds() -> None:
    """differential_pairs groups devices by kind and source net instead of
    comparing every two (a 280-transistor cell is 39,060 comparisons); the
    pairs, their order and their mismatches must be the same."""
    import random

    rng = random.Random(2026)
    nets = ["n1", "n2", "tail", "tail2", "out", "VDD", "VSS", "gnd", "x"]
    seen = 0
    for _ in range(300):
        lines = [f"I M{i} pdk/{rng.choice(['nch', 'pch'])} w={rng.choice(['1u', '2u', '2000n'])} "
                 f"l={rng.choice(['100n', '0.1u', '200n'])} nf={rng.choice(['1', '2'])} | "
                 + " ".join(f"{t}={rng.choice(nets)}" for t in "DGSB")
                 for i in range(rng.randint(2, 12))]
        circuit = Circuit.from_netlist(lines)
        got = [(p.left, p.right, p.tail, p.kind, p.mismatch)
               for p in circuit.differential_pairs()]
        assert got == _pairs_device_against_device(circuit), lines
        seen += len(got)
    assert seen > 100      # the random cells did have pairs to find


# -- current mirrors --------------------------------------------------------
def test_a_mirror_is_found_with_its_reference_and_ratio() -> None:
    circuit = Circuit.from_netlist(OTA_5T)
    mirrors = circuit.current_mirrors()
    assert len(mirrors) == 1
    mirror = mirrors[0]
    assert mirror.reference == "M3" and mirror.outputs == ["M4"]
    assert mirror.kind == "pmos" and mirror.common_source == "VDD"
    assert mirror.ratios["M4"] == pytest.approx(1.0)


def test_a_three_to_one_mirror_reports_three() -> None:
    mirror = Circuit.from_netlist(MIRROR_3X).current_mirrors()[0]
    assert mirror.reference == "MREF"
    assert mirror.ratios["MOUT"] == pytest.approx(3.0)


def test_a_mirror_needs_a_diode_connected_reference() -> None:
    netlist = """
I MA pdk/nch w=1u l=400n | D=x G=vb S=VSS B=VSS
I MB pdk/nch w=1u l=400n | D=y G=vb S=VSS B=VSS
""".strip().splitlines()
    assert Circuit.from_netlist(netlist).current_mirrors() == []


def test_diode_connected_devices_are_listed() -> None:
    assert Circuit.from_netlist(OTA_5T).diode_connected() == ["M3"]


# -- cascodes ---------------------------------------------------------------
def test_cascodes_are_found_above_their_lower_devices() -> None:
    circuit = Circuit.from_netlist(CASCODE)
    cascodes = {(c.lower, c.upper) for c in circuit.cascodes()}
    assert ("M1", "M1C") in cascodes
    assert ("M2", "M2C") in cascodes


def test_a_device_on_a_supply_is_not_a_cascode() -> None:
    circuit = Circuit.from_netlist(OTA_5T)
    assert all(c.mid_net not in ("VDD", "VSS") for c in circuit.cascodes())


# -- outputs and summary ----------------------------------------------------
def test_output_devices_are_the_ones_driving_output_pins() -> None:
    circuit = Circuit.from_netlist(OTA_5T)
    assert circuit.output_devices() == ["M2", "M4"]


def test_the_summary_describes_the_circuit_in_one_line() -> None:
    summary = Circuit.from_netlist(OTA_5T).summary()
    assert "differential pair" in summary["description"]
    assert "current mirror" in summary["description"]
    assert summary["supplies"] == ["VDD", "VSS"]
    assert summary["by_kind"] == {"nmos": 3, "pmos": 2}


def test_an_empty_netlist_does_not_explode() -> None:
    circuit = Circuit.from_netlist([])
    assert circuit.devices == {}
    assert circuit.summary()["description"] == "no devices found"


def test_a_duplicate_instance_name_is_noticed() -> None:
    netlist = OTA_5T + ["I M1 pdk/nch w=1u l=100n | D=z G=z S=VSS B=VSS"]
    assert any("duplicate" in w for w in
               Circuit.from_netlist(netlist).parse_warnings)


def test_geometry_comparison_sees_through_formatting() -> None:
    circuit = Circuit.from_netlist(OTA_5T)
    a, b = circuit.devices["M1"], circuit.devices["M2"]
    assert compare_geometry(a, b) == []
    b.params["w"] = "1.2e-06"          # same value, written differently
    assert compare_geometry(a, b) == []
    b.params["w"] = "1.3u"
    assert compare_geometry(a, b) != []
