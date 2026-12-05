"""Testbench tiers (H2): plans, the bench file, the build, and the read-back."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest
from bifrost_mcp.testbench import BenchError, plan, symbol_pins, verify
from bifrost_mcp.topology import Circuit

PINS = ["VDD", "VSS", "inp", "inn", "out", "ibias"]
ROLES = {
    "VDD": {"supply": 0.9},
    "VSS": {"ground": True},
    "inp": {"input": {"dc": 0.45, "ac": 0.5}},
    "inn": {"input": {"dc": 0.45, "ac": -0.5}},
    "out": {"output": True, "load_cap": 1e-12},
    "ibias": {"bias_current": 20e-6, "into_dut": True},
}


def ideal(**overrides):
    args = dict(dut_lib="agent_scratch", dut_cell="ota_5t", pins=PINS,
                roles=ROLES)
    args.update(overrides)
    return plan(**args)


def by_name(bench):
    return {el.name: el for el in bench.all_elements}


# -------------------------------------------------------------- the plan
def test_an_ideal_bench_drives_every_pin_from_analoglib() -> None:
    bench = ideal()
    assert bench.cell == "ota_5t_tb_ideal" and bench.lib == "agent_scratch"
    els = by_name(bench)
    assert els["VS_VDD"].cell == "vdc" and els["VS_VDD"].params == {"vdc": "v_VDD", "acm": "ac_VDD"}
    assert els["VS_VDD"].conns == {"PLUS": "VDD", "MINUS": "gnd!"}
    assert els["CL_out"].params == {"c": "1p"}
    assert els["IB_ibias"].params == {"idc": "20u"}
    assert all(el.lib == "analogLib" for el in bench.elements)
    assert bench.dut.conns["VSS"] == "gnd!"
    assert bench.supplies == {"VS_VDD": 0.9}
    assert bench.supply_variables == {"v_VDD": 0.9}
    assert bench.review()["design_variables"]["v_VDD"] == 0.9


def test_a_current_into_the_dut_flows_from_ground_to_the_pin() -> None:
    assert by_name(ideal())["IB_ibias"].conns == {"PLUS": "gnd!", "MINUS": "ibias"}
    roles = {**ROLES, "ibias": {"bias_current": 20e-6, "into_dut": False}}
    assert by_name(ideal(roles=roles))["IB_ibias"].conns == {
        "PLUS": "ibias", "MINUS": "gnd!"}


def test_a_differential_drive_sums_to_one_volt() -> None:
    bench = ideal()
    els = by_name(bench)
    assert els["VI_inp"].params == {"vdc": "0.45", "acm": "ac_inp", "acp": "ph_inp"}
    assert els["VI_inn"].params == {"vdc": "0.45", "acm": "ac_inn", "acp": "ph_inn"}
    assert bench.ac_values == {"ac_inp": 0.5, "ph_inp": 0.0, "ac_inn": 0.5,
                               "ph_inn": 180.0, "ac_VDD": 0.0}
    assert bench.ac_drive == pytest.approx(1.0)


def test_every_pin_needs_a_role_and_roles_need_real_pins() -> None:
    with pytest.raises(BenchError, match="missing.*ibias"):
        ideal(roles={k: v for k, v in ROLES.items() if k != "ibias"})
    with pytest.raises(BenchError, match="does not have.*vcm"):
        ideal(roles={**ROLES, "vcm": {"bias_voltage": 0.45}})


@pytest.mark.parametrize("pin, role, message", [
    ("VDD", {"supply": "0.9"}, "nothing is assumed"),
    ("VDD", {"supply": 0.9, "ground": True}, "exactly one"),
    ("ibias", {"bias_current": 20e-6}, "into_dut"),
    ("ibias", {"bias_current": -1e-6, "into_dut": True}, "positive"),
    ("inp", {"input": {"ac": 0.5}}, "'dc'"),
    ("out", {"output": True, "load_cap": 0}, "positive"),
])
def test_stimuli_are_never_assumed(pin, role, message) -> None:
    with pytest.raises(BenchError, match=message):
        ideal(roles={**ROLES, pin: role})


def test_a_clock_states_what_it_defaulted() -> None:
    roles = {**ROLES, "ibias": {"clock": {"low": 0, "high": 0.9, "period": 1e-9,
                                          "rise": 20e-12}}}
    bench = ideal(roles=roles)
    clk = by_name(bench)["VC_ibias"]
    assert clk.cell == "vpulse"
    assert clk.params["per"] == "1n" and clk.params["pw"] == "480p"
    assert bench.defaulted == ["ibias: clock duty cycle 0.5"]
    roles["ibias"]["clock"]["rise"] = 1e-9
    with pytest.raises(BenchError, match="does not fit"):
        ideal(roles=roles)


def test_tiers_go_in_order() -> None:
    real = [{"name": "XLOAD", "lib": "chip", "cell": "sar_cdac",
             "connect": {"in": "out", "vss": "gnd!"}}]
    with pytest.raises(BenchError, match="real tier"):
        ideal(real=real)
    with pytest.raises(BenchError, match="at least one real cell"):
        ideal(tier="real")
    bench = ideal(tier="real", real=real)
    assert bench.cell == "ota_5t_tb_real"
    xload = by_name(bench)["XLOAD"]
    assert not xload.ideal and xload.conns == {"in": "out", "vss": "gnd!"}
    assert "CL_out" in bench.review()["still_ideal"]
    assert any("ideal loads remain" in n for n in bench.notes)


def test_unsafe_names_are_refused() -> None:
    with pytest.raises(BenchError):
        ideal(bench_cell="tb; rm")
    with pytest.raises(BenchError):
        ideal(roles={**ROLES, "out": {"output": True, "net": "a b"}})


# ------------------------------------------------------------ the bench file
def test_the_bench_file_is_plain_words_ag_makebench_parses(agent_il) -> None:
    text = ideal().file_text()
    lines = text.splitlines()
    assert lines[0] == "BENCH agent_scratch ota_5t_tb_ideal"
    assert lines[1] == "INST DUT agent_scratch ota_5t symbol"
    assert "PARAM VS_VDD vdc v_VDD" in lines
    assert "NET DUT inp inp" in lines and "NET VS_VDD MINUS gnd!" in lines
    assert all('"' not in line for line in lines)
    kinds = {line.split()[0] for line in lines}
    # The keywords this writes are exactly the ones agent.il reads.
    body = agent_il[agent_il.index("procedure( ag_makeBench"):]
    body = body[:body.index("\nprocedure(", 1)]
    read = set(re.findall(r'equal\(kind "(\w+)"\)', body))
    assert kinds == read == {"BENCH", "INST", "PARAM", "NET"}


def test_agent_il_never_overwrites_and_checks_the_allowlist(agent_il) -> None:
    body = agent_il[agent_il.index("procedure( ag_makeBench"):]
    body = body[:body.index("\nprocedure(", 1)] if "\nprocedure(" in body[1:] else body
    assert "ddGetObj(lib cell \"schematic\")" in body
    assert "ag_mayWrite(lib)" in body
    assert "ag_dryRun" in body


def test_symbol_pins_are_read_from_ag_getsymbol() -> None:
    lines = ["SYMBOL l/c/symbol", "PIN VDD inputOutput", 'PIN "inp" input',
             "COUNT pins=2"]
    assert symbol_pins(lines) == ["VDD", "inp"]


# ---------------------------------------------------------------- read back
def readback(bench, *, mutate=None) -> Circuit:
    lines = [f"SCH {bench.lib}/{bench.cell}/schematic"]
    for el in bench.all_elements:
        conns = dict(el.conns)
        if mutate:
            mutate(el.name, conns)
        params = " ".join(f"{k}={v}" for k, v in el.params.items())
        lines.append(f"I {el.name} {el.lib}/{el.cell} {params} | "
                     + " ".join(f"{k}={v}" for k, v in conns.items()))
    return Circuit.from_netlist(lines)


def test_a_bench_built_as_planned_verifies() -> None:
    bench = ideal()
    out = verify(bench, readback(bench))
    assert out["verified"], out["problems"]
    assert out["connections_checked"] == sum(len(e.conns) for e in bench.all_elements)


def test_a_wrong_connection_is_caught() -> None:
    bench = ideal()

    def swap(name, conns):
        if name == "DUT":
            conns["inp"] = "inn"

    out = verify(bench, readback(bench, mutate=swap))
    assert not out["verified"]
    assert "DUT.inp is on inn, planned inp" in out["problems"]


def test_missing_and_extra_instances_are_caught() -> None:
    bench = ideal()
    circuit = readback(bench)
    del circuit.devices["CL_out"]
    circuit.devices["X9"] = circuit.devices["VS_VDD"]
    problems = verify(bench, circuit)["problems"]
    assert "CL_out is missing from the bench" in problems
    assert any("X9" in p for p in problems)


# ---------------------------------------------------------- the write path
def test_make_bench_refuses_before_typing_anything(tmp_path) -> None:
    from test_transaction import build
    from bifrost_mcp.errors import PolicyViolation

    tx, virtuoso, _ = build(tmp_path)
    with pytest.raises(PolicyViolation):
        tx.api.make_bench("~/.bifrost/bench/x.txt", "pdk_lib", confirm=True)
    with pytest.raises(PolicyViolation):
        tx.api.make_bench("~/.bifrost/bench/x.txt", "agent_scratch")
    assert virtuoso.calls == []
    tx.api.make_bench("~/.bifrost/bench/x.txt", "agent_scratch", confirm=True)
    assert virtuoso.calls == ['ag_makeBench("~/.bifrost/bench/x.txt")']


# ------------------------------------------------------------------- tools
@pytest.fixture
def server(tmp_path, monkeypatch):
    from bifrost_mcp import server as srv
    from bifrost_mcp.journal import Journal

    monkeypatch.setattr(srv.SESSION, "benches", {})
    monkeypatch.setattr(srv.SESSION, "measurements", {})
    monkeypatch.setattr(srv.SESSION, "journal", Journal(tmp_path / "j.jsonl"))
    uploads: dict[str, bytes] = {}

    def upload(data, path, **_):
        uploads[path] = data
        return {"verified": True, "bytes": len(data)}

    monkeypatch.setattr(srv.SESSION.terminal, "upload", upload)
    srv.uploads = uploads
    return srv


def test_plan_then_script_then_read(server, monkeypatch) -> None:
    review = json.loads(server.plan_testbench("agent_scratch", "ota_5t", ROLES,
                                              pins=PINS))
    assert review["bench"] == "agent_scratch/ota_5t_tb_ideal"
    assert "build_testbench" in review["next"]

    out = json.loads(server.testbench_script(
        "ota_5t_tb_ideal", {"dc": {}, **AC_AN},
        [{"metric": "dc_gain_db", "net": "out"}, {"metric": "power_w"}]))
    script = server.uploads[out["script"]].decode()
    assert out["results_table"] == "~/.bifrost/sim/ota_5t_tb_ideal/nominal.txt"
    assert "supplies=i_VS_VDD:v_VDD" in script
    assert 'desVar( "v_VDD" 0.9 )' in script
    assert "save( 'i \"/VS_VDD/PLUS\" )" in script

    table = ("AGRES v=1 bench=agent_scratch/ota_5t_tb_ideal supplies=i_VS_VDD:v_VDD "
             "tags=v_VDD\n"
             "ROW run=nominal status=ok v_VDD=0.9 dc_gain_db=48.0 i_VS_VDD=1e-4\n"
             "AGEND rows=1\n")
    monkeypatch.setattr(server.SESSION.pixel, "read_file",
                        lambda path: SimpleNamespace(text=table))
    result = json.loads(server.read_sim_table(
        out["results_table"], spec={"dc_gain_db": {"min": 50}}, label="confirm"))
    row = result["rows"][0]
    assert row["metrics"]["power_w"] == pytest.approx(9e-5)
    assert row["spec"]["failed"] == ["dc_gain_db"]
    assert result["headline"] == "1 run(s) fail the spec"
    assert server.SESSION.measurements["confirm"]["dc_gain_db"] == 48.0


def test_a_bad_plan_comes_back_as_advice(server) -> None:
    out = server.plan_testbench("agent_scratch", "ota_5t",
                                {"VDD": {"supply": 0.9}}, pins=PINS)
    assert out.startswith("[bad_input]") and "every DUT pin needs a role" in out


def test_building_an_unplanned_bench_is_refused(server) -> None:
    assert server.build_testbench("nope", confirm=True).startswith("[not_found]")


def test_building_needs_confirmation(server) -> None:
    server.plan_testbench("agent_scratch", "ota_5t", ROLES, pins=PINS)
    out = server.build_testbench("ota_5t_tb_ideal")
    assert "confirm" in out.lower()
    assert server.uploads == {}


AC_AN = {"ac": {"start": 1, "stop": 1e10, "dec": 20}}
