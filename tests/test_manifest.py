"""Creating a schematic from a manifest: checked first, built as data, read back.

A manifest is what the designer reviews; the build file is what agent.il
reads; the readback is compared with the manifest terminal by terminal. A
schematic that does not match is reported, never silently accepted.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest
from bifrost_mcp import manifest
from bifrost_mcp.topology import Circuit

OTA = {
    "lib": "agent_scratch", "cell": "ota_5t_new",
    "instances": [
        {"name": "M1", "lib": "pdk_lib", "cell": "nmos", "x": 0, "y": 0,
         "params": {"w": "2u", "l": "1u"}},
        {"name": "M2", "lib": "pdk_lib", "cell": "nmos", "x": 2, "y": 0, "orient": "MY",
         "params": {"w": "2u", "l": "1u"}},
        {"name": "M3", "lib": "pdk_lib", "cell": "pmos", "params": {"w": "4u", "l": "1u"}},
        {"name": "M4", "lib": "pdk_lib", "cell": "pmos", "params": {"w": "4u", "l": "1u"}},
        {"name": "M5", "lib": "pdk_lib", "cell": "nmos", "params": {"w": "4u", "l": "2u"}},
    ],
    "nets": {
        "inp": ["M1.G"], "inn": ["M2.G"], "n1": ["M1.D", "M3.D", "M3.G", "M4.G"],
        "out": ["M2.D", "M4.D"], "tail": ["M1.S", "M2.S", "M5.D"], "vb": ["M5.G"],
        "VDD": ["M3.S", "M3.B", "M4.S", "M4.B"],
        "VSS": ["M1.B", "M2.B", "M5.S", "M5.B"],
    },
    "pins": [{"net": "inp", "direction": "input"}, {"net": "inn", "direction": "input"},
             {"net": "out", "direction": "output"}, {"net": "vb", "direction": "input"},
             {"net": "VDD", "direction": "inputOutput"},
             {"net": "VSS", "direction": "inputOutput"}],
    "symbol": True,
}

READBACK = """SCH agent_scratch/ota_5t_new/schematic
I M1 pdk_lib/nmos w=2u l=1u | D=n1 G=inp S=tail B=VSS
I M2 pdk_lib/nmos w=2u l=1u | D=out G=inn S=tail B=VSS
I M3 pdk_lib/pmos w=4u l=1u | D=n1 G=n1 S=VDD B=VDD
I M4 pdk_lib/pmos w=4u l=1u | D=out G=n1 S=VDD B=VDD
I M5 pdk_lib/nmos w=4u l=2u | D=tail G=vb S=VSS B=VSS
PINS inp:input inn:input out:output vb:input VDD:inputOutput VSS:inputOutput"""


def test_a_manifest_becomes_plain_words_with_its_placement() -> None:
    m = manifest.parse(OTA)
    text = m.file_text()
    assert text.splitlines()[:2] == ["CELL agent_scratch ota_5t_new", "SYMBOL yes"]
    assert "INST M1 pdk_lib nmos symbol 0 0 R0" in text
    assert "INST M2 pdk_lib nmos symbol 2 0 MY" in text
    assert "INST M3 pdk_lib pmos symbol - - R0" in text        # placed in a row
    assert "PARAM M5 l 2u" in text and "NET M3 G n1" in text
    assert "PIN VDD inputOutput - -" in text
    assert m.summary()["connections"] == 20 and m.summary()["placed_by_hand"] == 2


@pytest.mark.parametrize("change, message", [
    (lambda d: d.update(cell="bad name"), "not a plain name"),
    (lambda d: d["instances"].append(dict(d["instances"][0])), "appears twice"),
    (lambda d: d["instances"][0].update(orient="R45"), "orient"),
    (lambda d: d["instances"][0].pop("y"), "both x and y"),
    (lambda d: d["instances"][0]["params"].update(w="2 u"), "one word"),
    (lambda d: d["nets"].update(extra=["M9.D"]), "no instance M9"),
    (lambda d: d["nets"].update(extra=["M1"]), "INSTANCE.TERMINAL"),
    (lambda d: d["nets"]["out"].append("M1.G"), "a terminal joins one net"),
    (lambda d: d["pins"].append({"net": "nowhere", "direction": "input"}), "on no net"),
    (lambda d: d["pins"][0].update(direction="in"), "direction"),
    (lambda d: d.update(colour="blue"), "unknown manifest key"),
    (lambda d: d.update(pins=[]), "a symbol needs pins"),
])
def test_a_bad_manifest_is_refused_before_anything_is_sent(change, message) -> None:
    bad = copy.deepcopy(OTA)
    change(bad)
    with pytest.raises(manifest.ManifestError, match=message):
        manifest.parse(bad)


def test_an_unconnected_instance_is_refused() -> None:
    bad = copy.deepcopy(OTA)
    bad["instances"].append({"name": "M9", "lib": "pdk_lib", "cell": "nmos"})
    with pytest.raises(manifest.ManifestError, match="no connection"):
        manifest.parse(bad)


def test_a_faithful_build_verifies() -> None:
    check = manifest.verify(manifest.parse(OTA), Circuit.from_netlist(READBACK.splitlines()))
    assert check["verified"], check["problems"]
    assert check["connections_checked"] == 20 and check["pins_checked"] == 6


def test_every_difference_is_named() -> None:
    wrong = (READBACK.replace("D=out G=n1 S=VDD", "D=n1 G=n1 S=VDD")
             .replace("w=4u l=2u", "w=4u l=1u").replace("vb:input ", ""))
    problems = manifest.verify(manifest.parse(OTA),
                               Circuit.from_netlist(wrong.splitlines()))["problems"]
    assert "M4.D is on n1, the manifest says out" in problems
    assert "M5.l is 1u, the manifest says 2u" in problems
    assert "pin vb is missing" in problems


# ------------------------------------------------------------------ the tools
class FakeBuild:
    def __init__(self, status="OK", readback=READBACK):
        self.status, self.readback, self.files, self.built = status, readback, {}, []

    def put_remote(self, data, path, **_):
        self.files[path] = data.decode()
        return {"verified": True, "transport": "sharedfs"}

    def make_cell(self, path, lib, *, confirm=False):
        from bifrost_mcp.ciw import SkillResult
        assert confirm
        self.built.append(path)
        return SkillResult("t", self.status, lines=["CELL agent_scratch/ota_5t_new", "saved"])

    def read_circuit(self, lib, cell, view="schematic"):
        return Circuit.from_netlist(self.readback.splitlines()), None


@pytest.fixture
def lab(tmp_path, monkeypatch):
    from bifrost_mcp import server as srv
    from bifrost_mcp.journal import Journal
    fake = FakeBuild()
    monkeypatch.setattr(srv.SESSION, "journal", Journal(tmp_path / "j.jsonl"))
    monkeypatch.setattr(srv.SESSION, "put_remote", fake.put_remote)
    monkeypatch.setattr(srv.SESSION, "read_circuit", fake.read_circuit)
    monkeypatch.setattr(srv.SESSION.skill, "make_cell", fake.make_cell)
    monkeypatch.setattr(srv.SESSION.ciw, "read_all_pages", lambda r: r)
    srv.fake = fake
    return srv


def test_building_needs_the_designers_word(lab) -> None:
    out = lab.build_schematic(OTA)
    assert out.startswith("[policy") and lab.fake.built == []


def test_a_bad_manifest_never_reaches_the_server(lab) -> None:
    bad = copy.deepcopy(OTA)
    bad["nets"]["out"].append("M1.G")
    assert lab.build_schematic(bad, confirm=True).startswith("[bad_input]")
    assert lab.fake.files == {} and lab.fake.built == []


def test_only_an_allowlisted_library_is_written(lab) -> None:
    prod = copy.deepcopy(OTA)
    prod["lib"] = "demo_lib"
    out = lab.build_schematic(prod, confirm=True)
    assert out.startswith("[policy") and lab.fake.built == []


def test_build_then_read_back_and_compare(lab) -> None:
    out = json.loads(lab.build_schematic(OTA, confirm=True))
    assert out["status"] == "OK" and out["verification"]["verified"] is True
    (path,) = lab.fake.files
    assert path.endswith("/cells/ota_5t_new.txt")
    assert lab.fake.files[path].startswith("CELL agent_scratch ota_5t_new")


def test_a_schematic_that_does_not_match_says_stop(lab) -> None:
    lab.fake.readback = READBACK.replace("G=inn", "G=inp")
    out = json.loads(lab.build_schematic(OTA, confirm=True))
    assert out["verification"]["verified"] is False
    assert "M2.G is on inp, the manifest says inn" in out["verification"]["problems"]
    assert out["next"].startswith("stop")


def test_an_existing_schematic_becomes_a_manifest_that_rebuilds_it(lab) -> None:
    out = json.loads(lab.manifest_from_schematic("demo_lib", "ota_5t", new_cell="ota_5t_v2"))
    m = out["manifest"]
    assert m["lib"] == "agent_scratch" and m["cell"] == "ota_5t_v2" and m["symbol"] is True
    assert {i["name"] for i in m["instances"]} == {"M1", "M2", "M3", "M4", "M5"}
    assert sorted(m["nets"]["tail"]) == ["M1.S", "M2.S", "M5.D"]
    assert "ready for build_schematic" in out["note"]
    rebuilt = manifest.parse(m)
    check = manifest.verify(rebuilt, Circuit.from_netlist(READBACK.splitlines()))
    assert check["verified"], check["problems"]


# ------------------------------------------------------------ agent.il's half
AGENT_IL = (Path(__file__).resolve().parent.parent / "skill" / "agent.il").read_text()


def _procedure(name: str) -> str:
    body = AGENT_IL[AGENT_IL.index(f"procedure( {name}("):]
    return body[:body.index("\nprocedure(", 1)] if "\nprocedure(" in body[1:] else body


def test_the_build_file_uses_exactly_the_words_ag_makecell_reads() -> None:
    written = {line.split()[0] for line in manifest.parse(OTA).file_text().splitlines()}
    read = set(re.findall(r'equal\(kind "(\w+)"\)', _procedure("ag_makeCell")))
    assert written == read == {"CELL", "SYMBOL", "INST", "PARAM", "NET", "PIN"}


def test_ag_makecell_never_overwrites_and_checks_the_allowlist_and_dry_run() -> None:
    body = _procedure("ag_makeCell")
    assert 'ddGetObj(lib cell "schematic")' in body and 'ddGetObj(lib cell "symbol")' in body
    assert "ag_mayWrite(lib)" in body and "ag_dryRun" in body
    assert "evalstring" not in body and "load(" not in body       # data, never code
