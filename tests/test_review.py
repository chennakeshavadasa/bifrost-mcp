"""The automated review: it must catch real mistakes and stay quiet otherwise."""

from __future__ import annotations

from test_topology import OTA_5T

from bifrost_mcp.review import ReviewOptions, review, summarise
from bifrost_mcp.topology import Circuit


def kinds(findings) -> set[str]:
    return {f.kind for f in findings}


def of_kind(findings, kind):
    return [f for f in findings if f.kind == kind]


def test_a_clean_circuit_raises_nothing_serious() -> None:
    """The five-transistor OTA is correct, apart from being single-ended."""
    findings = review(Circuit.from_netlist(OTA_5T))
    serious = [f for f in findings if f.severity == "high"]
    assert serious == [], [f.message for f in serious]
    # Its single-ended output genuinely is asymmetric loading, and saying so
    # is right -- but only at medium, with an explicit "ignore this if
    # single-ended" in the suggestion.
    loading = of_kind(findings, "asymmetric_loading")
    if loading:
        assert "single-ended" in loading[0].suggestion


def test_a_mismatched_differential_pair_is_the_headline() -> None:
    netlist = [line.replace("I M2 pdk_lib/nmos_lvt w=1.2u l=120n nf=4",
                            "I M2 pdk_lib/nmos_lvt w=1.3u l=120n nf=4")
               for line in OTA_5T]
    findings = review(Circuit.from_netlist(netlist))
    mismatch = of_kind(findings, "diff_pair_mismatch")
    assert len(mismatch) == 1
    assert mismatch[0].severity == "high"
    assert set(mismatch[0].devices) == {"M1", "M2"}
    assert "offset" in mismatch[0].detail


def test_equal_total_width_but_different_fingers_is_still_caught() -> None:
    """The nastiest case: a parameter dump looks right.

    M1 is 4 x 1.2u and M2 is 2 x 2.4u. Same total width, same current, and
    completely different matching and parasitics.
    """
    netlist = [line.replace("I M2 pdk_lib/nmos_lvt w=1.2u l=120n nf=4",
                            "I M2 pdk_lib/nmos_lvt w=2.4u l=120n nf=2")
               for line in OTA_5T]
    finding = of_kind(review(Circuit.from_netlist(netlist)),
                      "diff_pair_mismatch")[0]
    assert finding.severity == "high"
    assert "total widths are equal" in finding.detail


def test_a_mirror_ratio_made_by_changing_finger_width_is_flagged() -> None:
    netlist = [line.replace("I M4 pdk_lib/pmos_lvt w=2.0u",
                            "I M4 pdk_lib/pmos_lvt w=2.6u")
               for line in OTA_5T]
    finding = of_kind(review(Circuit.from_netlist(netlist)),
                      "mirror_unit_mismatch")[0]
    assert finding.severity == "high"
    assert "identical unit devices" in finding.detail
    assert "nf" in finding.suggestion


def test_a_clean_integer_mirror_ratio_is_not_flagged() -> None:
    netlist = """
I MREF pdk/nch w=1u l=400n nf=2 m=1 | D=vb G=vb S=VSS B=VSS
I MOUT pdk/nch w=1u l=400n nf=2 m=3 | D=load G=vb S=VSS B=VSS
PINS load:output VSS:inputOutput
""".strip().splitlines()
    findings = review(Circuit.from_netlist(netlist))
    assert "mirror_ratio_awkward" not in kinds(findings)
    assert "mirror_unit_mismatch" not in kinds(findings)


def test_an_awkward_mirror_ratio_is_flagged() -> None:
    netlist = """
I MREF pdk/nch w=1u l=400n nf=2 m=1 | D=vb G=vb S=VSS B=VSS
I MOUT pdk/nch w=1u l=400n nf=2 m=37 | D=load G=vb S=VSS B=VSS
PINS load:output VSS:inputOutput
""".strip().splitlines()
    finding = of_kind(review(Circuit.from_netlist(netlist)),
                      "mirror_ratio_awkward")
    assert finding and finding[0].severity == "medium"


def test_minimum_length_in_an_analog_role_is_flagged() -> None:
    netlist = [line.replace("l=120n", "l=50n") for line in OTA_5T]
    findings = of_kind(review(Circuit.from_netlist(netlist)), "min_length_analog")
    assert {f.devices[0] for f in findings} >= {"M1", "M2"}
    assert "flicker noise" in findings[0].detail


def test_an_explicit_process_minimum_is_respected() -> None:
    """At l=120n with Lmin=50n, nothing should be flagged as minimum length."""
    findings = review(Circuit.from_netlist(OTA_5T),
                      ReviewOptions(min_length=50e-9))
    assert "min_length_analog" not in kinds(findings)


def test_an_open_terminal_is_a_high_finding() -> None:
    netlist = OTA_5T + [
        "I MX pdk/nch w=1u l=100n | D=<open> G=vb S=VSS B=VSS"
    ]
    finding = of_kind(review(Circuit.from_netlist(netlist)), "open_terminal")[0]
    assert finding.severity == "high" and "MX" in finding.devices


def test_a_floating_gate_is_a_high_finding() -> None:
    netlist = OTA_5T + [
        "I MX pdk/nch w=1u l=100n | D=out G=nowhere S=VSS B=VSS"
    ]
    finding = of_kind(review(Circuit.from_netlist(netlist)), "floating_gate")[0]
    assert finding.severity == "high"
    assert "no defined potential" in finding.detail


def test_an_odd_bulk_tie_is_raised_but_only_at_medium() -> None:
    """Deliberate bulk ties are normal, so this asks rather than asserts."""
    netlist = [line.replace("I M5 pdk_lib/nmos w=4.0u l=500n nf=4 m=1 | "
                            "D=tail G=vb S=VSS B=VSS",
                            "I M5 pdk_lib/nmos w=4.0u l=500n nf=4 m=1 | "
                            "D=tail G=vb S=VSS B=vbody")
               for line in OTA_5T]
    finding = of_kind(review(Circuit.from_netlist(netlist)), "bulk_tie")[0]
    assert finding.severity == "medium"
    assert "perfectly normal thing to do deliberately" in finding.detail


def test_devices_without_geometry_are_reported_as_info_not_ignored() -> None:
    netlist = OTA_5T + ["I MX pdk/nch | D=out G=vb S=VSS B=VSS"]
    finding = of_kind(review(Circuit.from_netlist(netlist)), "geometry_unknown")[0]
    assert finding.severity == "info" and "MX" in finding.devices


def test_a_broken_netlist_is_flagged_before_anything_else() -> None:
    netlist = OTA_5T + ["I M1 pdk/nch w=9u l=9n | D=z G=z S=VSS B=VSS"]
    findings = review(Circuit.from_netlist(netlist))
    assert findings[0].kind == "netlist"
    assert "built on bad data" in findings[0].detail


def test_findings_come_back_most_severe_first() -> None:
    netlist = [line.replace("l=120n", "l=50n") for line in OTA_5T] + [
        "I MX pdk/nch w=1u l=50n | D=<open> G=vb S=VSS B=VSS"
    ]
    findings = review(Circuit.from_netlist(netlist))
    order = ["high", "medium", "low", "info"]
    positions = [order.index(f.severity) for f in findings]
    assert positions == sorted(positions)


def test_the_summary_counts_and_leads() -> None:
    netlist = OTA_5T + [
        "I MX pdk/nch w=1u l=100n | D=<open> G=vb S=VSS B=VSS"
    ]
    summary = summarise(review(Circuit.from_netlist(netlist)))
    assert summary["counts"]["high"] >= 1
    assert "stopping for" in summary["headline"]
    assert all("severity" in f and "message" in f for f in summary["findings"])


def test_an_empty_circuit_produces_no_findings() -> None:
    assert review(Circuit.from_netlist([])) == []
