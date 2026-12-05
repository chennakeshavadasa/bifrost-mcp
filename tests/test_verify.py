"""Comparing what we asked for against what the database came back with."""

from __future__ import annotations

import pytest

from bifrost_mcp.verify import (
    compare,
    parse_si,
    value_from_getinst,
    value_from_setparam,
)


@pytest.mark.parametrize("text,expected", [
    ("2.4u", 2.4e-6), ("150n", 1.5e-7), ("2.4e-06", 2.4e-6), ("1.2", 1.2),
    ("4.7k", 4700.0), ("1meg", 1e6), ("5V", 5.0), ("100nF", 1e-7),
    ("1.2um", 1.2e-6), ("5m", 5e-3), ("4.7kOhm", 4700.0), ("  12p  ", 12e-12),
    ('"2.4u"', 2.4e-6), ("-1.5u", -1.5e-6), ("0", 0.0),
])
def test_engineering_notation_parses(text: str, expected: float) -> None:
    got = parse_si(text)
    assert got is not None
    assert got == pytest.approx(expected, rel=1e-9, abs=1e-21)


@pytest.mark.parametrize("text", ["1M", "banana", "", None, "2.4uu", "u", "1/2"])
def test_ambiguous_values_are_refused_not_guessed(text) -> None:
    """A bare 'M' means milli to Spectre and mega to some CDF forms.

    Guessing would turn a 1000x error into a silent pass, so these come back
    as None and the comparison reports 'unverified' instead of 'verified'.
    """
    assert parse_si(text) is None


def test_identical_text_verifies() -> None:
    assert compare("2.4u", "2.4u").status == "verified"


def test_reformatting_is_not_a_mismatch() -> None:
    v = compare("2.4u", "2.4e-06")
    assert v.status == "normalised" and v.ok


def test_a_real_difference_is_a_mismatch() -> None:
    v = compare("2.4u", "1.2u")
    assert v.status == "MISMATCH" and not v.ok
    assert "1.2u" in v.detail and "2.4u" in v.detail
    assert "Do not report this change as made" in v.detail


def test_a_thousandfold_error_is_caught() -> None:
    assert compare("2.4u", "2.4m").status == "MISMATCH"
    assert compare("150n", "150u").status == "MISMATCH"


def test_nothing_read_back_is_unverified_not_success() -> None:
    for readback in (None, "", "   "):
        v = compare("2.4u", readback)
        assert v.status == "unverified" and not v.ok


def test_uncomparable_values_are_unverified() -> None:
    v = compare("2.4u", "1M")
    assert v.status == "unverified"
    assert "no numeric comparison" in v.detail


def test_non_numeric_parameters_still_compare_exactly() -> None:
    assert compare("nmos_lvt", "nmos_lvt").status == "verified"
    assert compare("nmos_lvt", "nmos").status == "unverified"


def test_extracting_the_values_agent_il_reports() -> None:
    lines = ["SETPARAM scratch/ota M1.w", "before 1.2u", "callback ok",
             "after 2.4u", "schCheck (0 0)", "saved"]
    assert value_from_setparam(lines) == "2.4u"
    assert value_from_setparam(["no after line here"]) is None

    dump = ["INST M1", "MASTER pdk_lib/nmos_lvt", "P w = 2.4u", "P l = 150n",
            "P nf = 4", "CONN D=out"]
    assert value_from_getinst(dump, "w") == "2.4u"
    assert value_from_getinst(dump, "l") == "150n"
    assert value_from_getinst(dump, "missing") is None
