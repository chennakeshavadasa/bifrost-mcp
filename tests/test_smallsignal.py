"""Symbolic small-signal analysis, checked against textbook results and an
independent numeric solve.

Each circuit is written as ag_getSch would print it, so the whole path is
exercised: the circuit graph, AC ground, matched symbols, the nodal solve,
the cut to dominant terms, and the roots. The formulas the textbooks give
(gm*R for a common-source stage, gm1/(gds2 + gds4) for a five-transistor OTA,
the Miller-compensated stage's poles and right-half-plane zero) must come out
of the exact answer, and the exact answer must agree, at random values and
frequencies, with a nodal solve written separately here with numpy.
"""

from __future__ import annotations

import math
import random

import pytest

sympy = pytest.importorskip("sympy")
np = pytest.importorskip("numpy")

from bifrost_mcp import smallsignal as ss  # noqa: E402
from bifrost_mcp.topology import Circuit  # noqa: E402


def circuit(text: str) -> Circuit:
    return Circuit.from_netlist([ln.strip() for ln in text.strip().splitlines()])


CS = circuit("""
SCH demo_lib/cs/schematic
I M1 pdk_lib/nmos w=2u l=1u | D=out G=in S=VSS B=VSS
I R0 analogLib/res r=10k | PLUS=VDD MINUS=out
PINS in:input out:output VDD:inputOutput VSS:inputOutput
""")

OTA5 = circuit("""
SCH demo_lib/ota_5t/schematic
I M1 pdk_lib/nmos w=4u l=1u | D=n1 G=inp S=tail B=VSS
I M2 pdk_lib/nmos w=4u l=1u | D=out G=inn S=tail B=VSS
I M3 pdk_lib/pmos w=8u l=1u | D=n1 G=n1 S=VDD B=VDD
I M4 pdk_lib/pmos w=8u l=1u | D=out G=n1 S=VDD B=VDD
I M5 pdk_lib/nmos w=4u l=2u | D=tail G=vb S=VSS B=VSS
PINS inp:input inn:input vb:input out:output VDD:inputOutput VSS:inputOutput
""")

MILLER = circuit("""
SCH demo_lib/ota_2s/schematic
I M1 pdk_lib/nmos w=4u l=1u | D=n1 G=inp S=tail B=VSS
I M2 pdk_lib/nmos w=4u l=1u | D=x G=inn S=tail B=VSS
I M3 pdk_lib/pmos w=8u l=1u | D=n1 G=n1 S=VDD B=VDD
I M4 pdk_lib/pmos w=8u l=1u | D=x G=n1 S=VDD B=VDD
I M5 pdk_lib/nmos w=4u l=2u | D=tail G=vb S=VSS B=VSS
I M6 pdk_lib/pmos w=32u l=1u | D=out G=x S=VDD B=VDD
I M7 pdk_lib/nmos w=8u l=2u | D=out G=vb S=VSS B=VSS
I C0 analogLib/cap c=1p | PLUS=x MINUS=out
PINS inp:input inn:input vb:input out:output VDD:inputOutput VSS:inputOutput
""")


def op(**devices) -> dict:
    return {name: dict(values) for name, values in devices.items()}


# ------------------------------------------------------------------ the model
def test_supplies_bias_inputs_and_rail_sources_are_ac_ground() -> None:
    ground = ss.ac_ground_nets(OTA5, ["inp", "inn"], "out")
    assert {"VDD", "VSS", "vb"} <= ground
    assert not ground & {"inp", "inn", "out", "n1", "tail"}
    tb = circuit("""
    I M1 pdk_lib/nmos w=2u l=1u | D=out G=in S=VSS B=VSS
    I R0 analogLib/res r=10k | PLUS=vd MINUS=out
    I V0 analogLib/vdc vdc=1.8 | PLUS=vd MINUS=VSS
    I I0 analogLib/idc idc=10u | PLUS=VSS MINUS=bias
    I M2 pdk_lib/nmos w=2u l=1u | D=bias G=bias S=VSS B=VSS
    """)
    g = ss.ac_ground_nets(tb, ["in"], "out")
    assert "vd" in g                       # a DC source on a rail is AC ground
    assert "bias" not in g                 # a diode-connected device drives it


def test_matched_devices_share_symbols() -> None:
    model = ss.build(OTA5, ["inp", "inn"], "out", caps=False)
    assert model.stands_for["gm_M1"] == ["M1", "M2"]
    assert model.stands_for["gds_M3"] == ["M3", "M4"]
    assert "gm_M2" not in model.stands_for
    unmatched = ss.build(OTA5, ["inp", "inn"], "out", caps=False, match=False)
    assert "gm_M2" in unmatched.stands_for


# ------------------------------------------------------- textbook results
def test_common_source_gain_is_minus_gm_times_r_parallel_ro() -> None:
    model = ss.build(CS, ["in"], "out", caps=False)
    tf = ss.solve(model, ["in"], "out")
    g = tf.symbols
    exact = tf.numerator[0] / tf.denominator[0]
    textbook = -g["gm_M1"] / (g["gds_M1"] + 1 / g["R0"])
    assert sympy.simplify(exact - textbook) == 0


def test_five_transistor_ota_gain_is_gm1_over_gds2_plus_gds4() -> None:
    values = op(M1={"gm": 4e-4, "gds": 8e-6, "gmb": 6e-5},
                M2={"gm": 4e-4, "gds": 8e-6, "gmb": 6e-5},
                M3={"gm": 3e-4, "gds": 5e-6}, M4={"gm": 3e-4, "gds": 5e-6},
                M5={"gm": 6e-4, "gds": 4e-6})
    out = ss.analyse(OTA5, ["inp", "inn"], "out", op=values, caps=False)
    a0 = out["dc_gain"]
    assert sympy.simplify(sympy.sympify(a0["approx"]) -
                          sympy.sympify("gm_M1/(gds_M1 + gds_M3)")) == 0
    assert a0["approx_error_pct"] < 5
    assert abs(a0["value"] - 4e-4 / (8e-6 + 5e-6)) / (4e-4 / 13e-6) < 0.05
    assert any("gm_M1 (M1, M2" in line for line in out["reading"])


def test_source_follower_gain() -> None:
    sf = circuit("""
    I M1 pdk_lib/nmos w=2u l=1u | D=VDD G=in S=out B=VSS
    I R0 analogLib/res r=20k | PLUS=out MINUS=VSS
    """)
    model = ss.build(sf, ["in"], "out", caps=False)
    tf = ss.solve(model, ["in"], "out")
    g = tf.symbols
    textbook = g["gm_M1"] / (g["gm_M1"] + g["gmb_M1"] + g["gds_M1"] + 1 / g["R0"])
    assert sympy.simplify(tf.numerator[0] / tf.denominator[0] - textbook) == 0


def test_miller_ota_poles_and_its_right_half_plane_zero() -> None:
    values = op(M1={"gm": 4e-4, "gds": 8e-6, "cgs": 20e-15, "cgd": 2e-15, "cdb": 5e-15},
                M2={"gm": 4e-4, "gds": 8e-6, "cgs": 20e-15, "cgd": 2e-15, "cdb": 5e-15},
                M3={"gm": 3e-4, "gds": 5e-6, "cgs": 30e-15, "cgd": 3e-15, "cdb": 8e-15},
                M4={"gm": 3e-4, "gds": 5e-6, "cgs": 30e-15, "cgd": 3e-15, "cdb": 8e-15},
                M5={"gm": 6e-4, "gds": 4e-6},
                M6={"gm": 2e-3, "gds": 3e-5, "cgs": 120e-15, "cgd": 10e-15, "cdb": 20e-15},
                M7={"gm": 1e-3, "gds": 2e-5, "cdb": 15e-15})
    out = ss.analyse(MILLER, ["inp", "inn"], "out", op=values, load_cap=2e-12)
    a0 = out["dc_gain"]["value"]
    first = 4e-4 / (8e-6 + 5e-6)
    second = 2e-3 / (3e-5 + 2e-5)
    # The second stage inverts, so out falls when inp rises: the gain is negative.
    assert a0 < 0 and abs(abs(a0) - first * second) / (first * second) < 0.05
    p1, p2 = out["poles"][0], out["poles"][1]
    # p1 = (g1 g2)/(gm6 Cc) and p2 = gm6/(CL + ...): textbook, within a few %.
    g1, g2 = 8e-6 + 5e-6, 3e-5 + 2e-5
    assert abs(p1["hz"] - g1 * g2 / (2e-3 * 1e-12) / (2 * math.pi)) / p1["hz"] < 0.1
    assert p1["approx_error_pct"] < 15 and "C0" in p1["approx"]
    assert p2["half_plane"] == "left" and "gm_M6" in p2["approx"]
    rhp = [z for z in out["zeros"] if z["half_plane"] == "right"]
    assert rhp and abs(rhp[0]["hz"] - 2e-3 / 1e-12 / (2 * math.pi)) / rhp[0]["hz"] < 0.1
    assert "phase_margin_deg" in out and 0 < out["phase_margin_deg"] < 90


# ---------------------------------------------- the algebra, checked numerically
def numeric_gain(c: Circuit, inputs, output, values: dict[str, dict], w: float,
                 load_cap: float = 0.0) -> complex:
    """An independent nodal solve at s = jw, written without the module's stamps."""
    s = 1j * w
    ground = ss.ac_ground_nets(c, inputs, output)
    known = {inputs[0]: 1.0} if len(inputs) == 1 else {inputs[0]: 0.5, inputs[1]: -0.5}
    nodes = sorted({n for d in c.devices.values() for n in d.conns.values()}
                   - ground - set(known))
    ix = {n: i for i, n in enumerate(nodes)}
    Y = np.zeros((len(nodes), len(nodes)), complex)
    b = np.zeros(len(nodes), complex)

    def v(n):
        return n

    def kcl(node, other, y):        # current y*(v_other) leaving `node`
        if node not in ix:
            return
        if other in ix:
            Y[ix[node], ix[other]] += y
        elif other in known:
            b[ix[node]] -= y * known[other]

    def admittance(a, b2, y):
        kcl(a, a, y)
        kcl(b2, b2, y)
        kcl(a, b2, -y)
        kcl(b2, a, -y)

    for d in c.devices.values():
        p = values.get(d.name, {})
        if d.is_mos:
            D, G, S, B = d.drain, d.gate, d.source, d.bulk
            for (cp, cm), g in (((G, S), p.get("gm", 0)), ((B, S), p.get("gmb", 0))):
                kcl(D, cp, g)
                kcl(D, cm, -g)
                kcl(S, cp, -g)
                kcl(S, cm, g)
            admittance(D, S, p.get("gds", 0))
            for key, t1, t2 in ss.CAP_KEYS:
                term = {"G": G, "D": D, "S": S, "B": B}
                if p.get(key):
                    admittance(term[t1], term[t2], s * p[key])
        elif d.kind == "resistor":
            admittance(d.conns["PLUS"], d.conns["MINUS"], 1 / float(values[d.name]["r"]))
        elif d.kind == "capacitor":
            admittance(d.conns["PLUS"], d.conns["MINUS"], s * float(values[d.name]["c"]))
    if load_cap:
        kcl(output, output, s * load_cap)
    x = np.linalg.solve(Y, b)
    return complex(x[ix[output]])


def _random_values(trial: int) -> dict:
    rng = random.Random(trial)
    values = {}
    for name in ("M1", "M3", "M5", "M6", "M7"):
        values[name] = {"gm": rng.uniform(1e-4, 3e-3), "gds": rng.uniform(1e-6, 4e-5),
                        "gmb": rng.uniform(1e-5, 2e-4), "cgs": rng.uniform(5e-15, 1e-13),
                        "cgd": rng.uniform(1e-15, 2e-14), "cdb": rng.uniform(2e-15, 3e-14)}
    values["M2"], values["M4"] = dict(values["M1"]), dict(values["M3"])
    values["C0"] = {"c": rng.uniform(2e-13, 3e-12)}
    return values


@pytest.fixture(scope="module")
def miller_transfer():
    """The Miller OTA solved once, symbolically; each trial puts in its own values."""
    model = ss.build(MILLER, ["inp", "inn"], "out", op=_random_values(0), load_cap=1e-12)
    return ss.solve(model, ["inp", "inn"], "out")


@pytest.mark.parametrize("trial", range(4))
def test_the_symbolic_transfer_function_matches_a_numeric_solve(trial, miller_transfer) -> None:
    values = _random_values(trial)
    tf = miller_transfer
    named = {"C0": values["C0"]["c"], "CL": 1e-12}
    for dev, base in (("M1", "M1"), ("M3", "M3"), ("M5", "M5"), ("M6", "M6"), ("M7", "M7")):
        for key, sym in (("gm", "gm"), ("gds", "gds"), ("gmb", "gmb"), ("cgs", "Cgs"),
                         ("cgd", "Cgd"), ("cdb", "Cdb")):
            named[f"{sym}_{base}"] = values[dev][key]
    subs = {tf.symbols[k]: v for k, v in named.items() if k in tf.symbols}
    num = [complex(c.xreplace(subs)) for c in tf.numerator]
    den = [complex(c.xreplace(subs)) for c in tf.denominator]
    for w in (1e2, 1e5, 1e7, 3e8, 2e9):
        s = 1j * w
        symbolic = sum(c * s ** k for k, c in enumerate(num)) / \
            sum(c * s ** k for k, c in enumerate(den))
        direct = numeric_gain(MILLER, ["inp", "inn"], "out", values, w, load_cap=1e-12)
        assert abs(symbolic - direct) <= 1e-6 * abs(direct)


# ------------------------------------------------------------------ edges
def test_without_values_the_answer_is_exact_and_says_what_is_missing() -> None:
    out = ss.analyse(CS, ["in"], "out", caps=False)
    assert "gm_M1" in out["values"]["missing"] and "poles" not in out
    assert "gm_M1" in out["dc_gain"]["exact"]


@pytest.mark.parametrize("inputs,output,message", [
    (["nope"], "out", "no net named"),
    (["in"], "VDD", "AC ground or an input"),
    (["a", "b", "c"], "out", "one input net"),
])
def test_bad_nets_are_refused_with_the_reason(inputs, output, message) -> None:
    c = circuit("""
    I M1 pdk_lib/nmos w=2u l=1u | D=out G=in S=VSS B=VSS
    I M2 pdk_lib/nmos w=2u l=1u | D=out G=a S=b B=VSS
    I M3 pdk_lib/nmos w=2u l=1u | D=b G=c S=VSS B=VSS
    I R0 analogLib/res r=1k | PLUS=VDD MINUS=out
    """)
    with pytest.raises(ss.SymbolicError, match=message):
        ss.analyse(c, inputs, output, caps=False)


# ------------------------------------------------------------------ the tool
def test_the_tool_reads_the_schematic_and_the_operating_point(monkeypatch, tmp_path) -> None:
    import json
    from types import SimpleNamespace

    from bifrost_mcp import server as srv
    from bifrost_mcp.journal import Journal
    # As the OCEAN helper writes it; Spectre reports gate capacitances as negative.
    table = "\n".join([
        "OP M1 region=2 id=2e-05 gm=0.0004 gds=8e-06 cgs=-2e-14 cgd=-2e-15",
        "OP M2 region=2 id=2e-05 gm=0.0004 gds=8e-06 cgs=-2e-14 cgd=-2e-15",
        "OP M3 region=2 id=2e-05 gm=0.0003 gds=5e-06 cgs=-3e-14 cgd=-3e-15",
        "OP M4 region=2 id=2e-05 gm=0.0003 gds=5e-06 cgs=-3e-14 cgd=-3e-15",
        "OP M5 region=2 id=4e-05 gm=0.0006 gds=4e-06",
        "OPCOUNT 5"])
    monkeypatch.setattr(srv.SESSION, "read_circuit", lambda lib, cell, view="schematic": (OTA5, None))
    monkeypatch.setattr(srv.SESSION, "read_remote", lambda path: SimpleNamespace(text=table))
    monkeypatch.setattr(srv.SESSION, "journal", Journal(tmp_path / "j.jsonl"))
    out = json.loads(srv.small_signal("demo_lib", "ota_5t", ["inp", "inn"], "out",
                                      op_table="~/.bifrost/oppoint.txt", load_cap="1p"))
    assert out["circuit"] == "demo_lib/ota_5t/schematic"
    assert sympy.simplify(sympy.sympify(out["dc_gain"]["approx"]) -
                          sympy.sympify("gm_M1/(gds_M1 + gds_M3)")) == 0
    first = out["poles"][0]
    assert first["half_plane"] == "left" and "CL" in first["approx"]
    assert abs(first["hz"] - 13e-6 / 1e-12 / (2 * math.pi)) / first["hz"] < 0.1
    assert out["reading"] and out["operating_point"] == "~/.bifrost/oppoint.txt"
    assert srv.small_signal("demo_lib", "ota_5t", ["inp", "inn"], "out",
                            load_cap="big").startswith("[bad_input]")
    monkeypatch.setattr(srv.SESSION, "read_remote", lambda path: SimpleNamespace(text="nothing"))
    assert srv.small_signal("demo_lib", "ota_5t", ["inp", "inn"], "out",
                            op_table="/tmp/x").startswith("[bad_input] no OP lines")
