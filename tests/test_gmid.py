"""gm/ID: the characterisation script, the table, and sizing from it.

The device here is a textbook EKV long-channel model with invented numbers,
not any process: n = 1.3, VT0 = 0.35 V, a leakage floor so the gm/ID peak
sits inside the sweep, and a channel-length-modulation term that grows with L.
"""

from __future__ import annotations

import json
import math
from types import SimpleNamespace

import pytest
from bifrost_mcp import gmid
from bifrost_mcp.ocean import OceanError
from bifrost_mcp.skillcheck import check

UT, N, VT0, W = 0.02585, 1.3, 0.35, 1e-6
LEAK = 1e-12                       # A, so 1 pA/um: a floor below the bias range
MU_COX = 300e-6                    # A/V^2, invented


def ekv(vgs: float, length: float) -> dict:
    x = (vgs - VT0) / (2 * N * UT)
    soft = math.log1p(math.exp(x))
    sig = 1 / (1 + math.exp(-x))
    beta = MU_COX * W / length
    ident = 2 * N * beta * UT ** 2 * soft ** 2 + LEAK
    gm = 2 * beta * UT * soft * sig
    va = 20e6 * length               # V: early voltage grows with L
    return {"id": ident, "gm": gm, "gds": ident / va,
            "cgg": 1e-2 * W * length * (0.3 + 0.37 * sig),
            "vth": VT0, "vdsat": max(2 * UT * soft, 4 * UT)}


def analytic_id_w(gm_id: float) -> tuple[float, float]:
    """Current density and VGS at a gm/ID, from the model without the floor."""
    lo, hi = -20.0, 40.0
    for _ in range(200):
        x = (lo + hi) / 2
        soft = math.log1p(math.exp(x))
        ratio = (1 / (1 + math.exp(-x))) / (N * UT * soft)
        lo, hi = (x, hi) if ratio > gm_id else (lo, x)
    return x, soft


def table_text(lengths=(60e-9, 120e-9, 500e-9), vds_values=(0.45,), *,
               polarity="n", step=0.01, vdd=0.9, drop_gds=False,
               failed=()) -> str:
    lines = [(f"AGRES v=1 bench=gmid/nmos_test kind=gmid device=nmos_test "
              f"polarity={polarity} w=1e-06 temp=27 tags=l,vds,vsb,vgs")]
    count = 0
    sign = 1 if polarity == "n" else -1
    for i, (length, vds) in enumerate(
            [(a, b) for a in lengths for b in vds_values], start=1):
        tags = f"l={length:.6g} vds={vds:.6g} vsb=0"
        if length in failed:
            lines.append(f"ROW run=g{i} status=error {tags}")
            count += 1
            continue
        for k in range(round(vdd / step) + 1):
            vgs = k * step
            d = ekv(vgs, length)
            row = (f"ROW run=g{i}_{k} status=ok {tags} vgs={vgs:.5g} "
                   f"id={sign * d['id']:.5g} gm={d['gm']:.5g} "
                   f"cgg={d['cgg']:.5g} vth={sign * d['vth']:.5g} "
                   f"vdsat={sign * d['vdsat']:.5g}")
            if not drop_gds:
                row += f" gds={d['gds']:.5g}"
            lines.append(row)
            count += 1
    lines.append(f"AGEND rows={count}")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------- the netlist
def test_an_n_device_is_biased_by_the_design_variables() -> None:
    text = gmid.netlist("nmos_test", "n", extra={"nf": 2})
    assert "VG (g 0) vsource dc=vgs" in text
    assert "VB (b 0) vsource dc=-vsb" in text
    assert "M0 (d g 0 b) nmos_test w=w l=l nf=2" in text
    assert "save M0:oppoint" in text


def test_a_p_device_sees_negative_sources() -> None:
    text = gmid.netlist("pmos_test", "p", op_path="M0.main")
    assert "VG (g 0) vsource dc=-vgs" in text and "VD (d 0) vsource dc=-vds" in text
    assert "VB (b 0) vsource dc=vsb" in text
    assert "save M0.main:oppoint" in text


@pytest.mark.parametrize("kwargs, message", [
    ({"model": "nch test", "polarity": "n"}, "model"),
    ({"model": "nch", "polarity": "x"}, "polarity"),
    ({"model": "nch", "polarity": "n", "op_path": "M0;x"}, "op_path"),
    ({"model": "nch", "polarity": "n", "extra": {"w": 1}}, "extra"),
    ({"model": "nch", "polarity": "n", "extra": {"nf": "2"}}, "number"),
])
def test_the_netlist_refuses_what_it_cannot_write(kwargs, message) -> None:
    model, polarity = kwargs.pop("model"), kwargs.pop("polarity")
    with pytest.raises(OceanError, match=message):
        gmid.netlist(model, polarity, **kwargs)


# ----------------------------------------------------------------- the sweep
def test_the_sweep_defaults_vds_to_half_the_supply() -> None:
    sweep = gmid.make_sweep(lengths=[60e-9, 120e-9], vdd=0.9)
    assert sweep.vds == [0.45] and sweep.vsb == [0.0] and sweep.points == 91
    assert len(sweep.runs()) == 2


@pytest.mark.parametrize("kwargs, message", [
    ({"lengths": [], "vdd": 0.9}, "lengths"),
    ({"lengths": [1e-7], "vdd": 0.9, "vds": 1.2}, "above vdd"),
    ({"lengths": [1e-7], "vdd": 0.9, "step": 0.0001}, "points"),
    ({"lengths": [1e-7, 2e-7, 3e-7, 4e-7, 5e-7], "vdd": 1.8, "vds": [0.3, 0.9],
      "vsb": [0, 0.2], "step": 0.005}, "rows"),
    ({"lengths": [1e-7, 1e-7], "vdd": 0.9}, "repeats"),
    ({"lengths": [1e-7], "vdd": -1}, "vdd"),
])
def test_a_sweep_too_big_or_wrong_is_refused(kwargs, message) -> None:
    with pytest.raises(OceanError, match=message):
        gmid.make_sweep(**kwargs)


def script(**kw):
    args = {"netlist_path": "~/.bifrost/gmid/x/netlist/netlist",
            "results_dir": "~/.bifrost/gmid/x/results", "table_path": "~/.bifrost/gmid/x.txt",
            "model": "nmos_test", "polarity": "n", "width": 1e-6,
            "sweep": gmid.make_sweep(lengths=[60e-9, 500e-9], vdd=0.9),
            "model_files": [("<their models.scs>", "tt")]}
    args.update(kw)
    return gmid.render_characterisation(**args)


def test_the_script_sweeps_vgs_at_each_length_and_passes_the_checks() -> None:
    text = script()
    report = check(text)
    assert report.ok, report.render()
    assert 'design( "~/.bifrost/gmid/x/netlist/netlist" )' in text
    assert "analysis( 'dc ?param \"vgs\" ?start 0 ?stop 0.9 ?step 0.01 )" in text
    assert text.count('desVar( "l" ') == 2 and 'desVar( "l" 500n )' in text
    assert "kind=gmid device=nmos_test polarity=n w=1e-06" in text
    assert 'list("id" list("id" "ids"))' in text
    assert 'agSweep(agPort "g2" "l=5e-07 vds=0.45 vsb=0")' in text
    assert text.rstrip().endswith('printf( "AG_OCEAN_DONE\\n" )')


def test_the_script_needs_the_designers_models_and_takes_their_names() -> None:
    with pytest.raises(OceanError, match="model file"):
        script(model_files=[])
    text = script(op_names={"cgg": ["cgg", "cggbo"]})
    assert 'list("cgg" list("cgg" "cggbo"))' in text
    with pytest.raises(OceanError, match="op_names"):
        script(op_names={"beta": ["x"]})


# ----------------------------------------------------------------- the table
def test_the_table_reads_back_into_curves() -> None:
    table = gmid.parse(table_text(), source="t.txt")
    assert table.device == "nmos_test" and table.width == 1e-6 and table.complete
    assert [round(c.l * 1e9) for c in table.curves] == [60, 120, 500]
    assert len(table.curves[0].points) == 91 and not table.problems


def test_the_usable_part_starts_at_the_gm_id_peak() -> None:
    table = gmid.parse(table_text())
    pts = table.curves[1].usable(table.width)
    gm_ids = [p.gm_id for p in pts]
    assert gm_ids == sorted(gm_ids, reverse=True)
    assert gm_ids[0] < 1 / (N * UT)            # the leakage floor caps the peak
    assert all(p.id / table.width >= gmid.MIN_ID_PER_W for p in pts)


def test_a_p_table_reads_as_magnitudes() -> None:
    table = gmid.parse(table_text(polarity="p"))
    point = table.curves[0].points[60]
    assert point.id > 0 and point.vth == pytest.approx(VT0)
    assert table.polarity == "p"


def test_a_failed_sweep_and_a_missing_quantity_are_reported() -> None:
    table = gmid.parse(table_text(failed=(500e-9,), drop_gds=True))
    assert any("did not run" in p for p in table.problems)
    assert any("no gds" in p for p in table.problems)
    assert [round(c.l * 1e9) for c in table.curves] == [60, 120]


def test_a_results_table_that_is_not_gm_id_is_refused() -> None:
    with pytest.raises(OceanError, match="kind=gmid"):
        gmid.parse("AGRES v=1 bench=a/b\nAGEND rows=0\n")


# ----------------------------------------------------------- reading values
@pytest.mark.parametrize("target", [6.0, 10.0, 15.0, 20.0])
def test_current_density_matches_the_model(target) -> None:
    table = gmid.parse(table_text())
    curve = gmid.pick_curve(table, 120e-9)
    point = gmid.at_gm_id(table, curve, target)
    x, soft = analytic_id_w(target)
    beta = MU_COX * W / 120e-9
    expected = 2 * N * beta * UT ** 2 * soft ** 2 / W
    assert point["id_per_w_ua_per_um"] == pytest.approx(expected, rel=0.02)
    assert point["vgs_v"] == pytest.approx(VT0 + 2 * N * UT * x, abs=0.005)
    assert point["gm_gds"] == pytest.approx(target * 20e6 * 120e-9, rel=0.02)
    assert point["ft_hz"] > 0 and "vdsat_v" in point


def test_longer_is_slower_and_has_more_gain() -> None:
    table = gmid.parse(table_text())
    short = gmid.at_gm_id(table, gmid.pick_curve(table, 60e-9), 12)
    long = gmid.at_gm_id(table, gmid.pick_curve(table, 500e-9), 12)
    assert long["gm_gds"] > short["gm_gds"] and long["ft_hz"] < short["ft_hz"]


def test_a_gm_id_the_device_cannot_reach_is_refused() -> None:
    table = gmid.parse(table_text())
    with pytest.raises(OceanError, match="outside"):
        gmid.at_gm_id(table, table.curves[0], 40)


def test_lengths_are_never_interpolated() -> None:
    table = gmid.parse(table_text())
    with pytest.raises(OceanError, match="not characterised.*60n"):
        gmid.pick_curve(table, 90e-9)


def test_several_vds_need_a_choice() -> None:
    table = gmid.parse(table_text(vds_values=(0.2, 0.45)))
    with pytest.raises(OceanError, match="several vds"):
        gmid.pick_curve(table, 60e-9)
    assert gmid.pick_curve(table, 60e-9, vds=0.2).vds == 0.2
    with pytest.raises(OceanError, match="vds=0.3"):
        gmid.pick_curve(table, 60e-9, vds=0.3)


# ------------------------------------------------------------------- sizing
def test_size_from_gm() -> None:
    table = gmid.parse(table_text())
    out = gmid.size(table, l=120e-9, gm_id=12, gm=1e-3)
    assert out["id_a"] == pytest.approx(1e-3 / 12)
    assert out["w_m"] == pytest.approx(out["id_a"] / out["id_per_w_ua_per_um"])
    assert out["ro_ohm"] == pytest.approx(out["gm_gds"] / 1e-3)
    assert out["plan"] == {"gm_id": 12}
    assert "120n" in out["from"]


def test_size_from_id_and_a_width_far_from_the_table_is_flagged() -> None:
    table = gmid.parse(table_text())
    out = gmid.size(table, l=60e-9, gm_id=8, id=5e-3)
    assert out["gm_s"] == pytest.approx(5e-3 * 8)
    assert any("characterised width" in w for w in out["warnings"])


def test_size_needs_exactly_one_target() -> None:
    table = gmid.parse(table_text())
    with pytest.raises(OceanError, match="exactly one"):
        gmid.size(table, l=60e-9, gm_id=10)
    with pytest.raises(OceanError, match="exactly one"):
        gmid.size(table, l=60e-9, gm_id=10, gm=1e-3, id=1e-4)


def test_explore_lists_the_trade_off() -> None:
    table = gmid.parse(table_text())
    out = gmid.explore(table, gm_ids=[8, 16, 40])
    assert len(out["rows"]) == 6
    assert len(out["outside_the_table"]) == 3


# -------------------------------------------------------------------- tools
@pytest.fixture
def server(tmp_path, monkeypatch):
    from bifrost_mcp import server as srv
    from bifrost_mcp.journal import Journal

    monkeypatch.setattr(srv.SESSION, "gmid", {})
    monkeypatch.setattr(srv.SESSION, "journal", Journal(tmp_path / "j.jsonl"))
    uploads: dict[str, bytes] = {}
    monkeypatch.setattr(srv.SESSION.terminal, "upload",
                        lambda data, path, **_: uploads.update({path: data}) or
                        {"verified": True})
    monkeypatch.setattr(srv.SESSION.pixel, "read_file",
                        lambda path: SimpleNamespace(text=table_text()))
    srv.uploads = uploads
    return srv


def test_characterise_puts_the_netlist_and_the_script_on_the_box(server) -> None:
    out = json.loads(server.gmid_characterise(
        "nmos_test", "n", [60e-9, 120e-9], 0.9, [["<their models.scs>", "tt"]]))
    assert out["netlist"].endswith("/gmid/nmos_test_n/netlist/netlist")
    assert set(server.uploads) == {out["netlist"], out["script"]}
    assert check(server.uploads[out["script"]].decode()).ok
    assert out["sweeps"] == 2 and "load_gmid_table" in out["next"]
    assert server.gmid_characterise("nch", "n", [1e-7], 0.9, []).startswith(
        "[bad_input]")


def test_load_explore_and_size(server) -> None:
    summary = json.loads(server.load_gmid_table("~/.bifrost/gmid/nmos_test_n.txt"))
    assert summary["name"] == "nmos_test" and len(summary["curves"]) == 3
    assert "nmos_test" in server.SESSION.gmid
    explored = json.loads(server.gmid_explore("nmos_test", gm_ids=[10]))
    assert len(explored["rows"]) == 3
    sized = json.loads(server.gmid_size("nmos_test", 120e-9, 12, gm=1e-3,
                                        instance="M1"))
    assert sized["plan"] == {"M1": {"gm_id": 12}}
    assert server.gmid_size("nope", 1e-7, 10, gm=1e-3).startswith("[not_found]")
    assert server.gmid_size("nmos_test", 90e-9, 10, gm=1e-3).startswith(
        "[bad_input]")
    entries = [json.loads(line) for line in server.SESSION.journal.tail(50)]
    assert any(e.get("kind") == "gmid_table" for e in entries)
