"""SKILL API discovery from the installed documentation.

The searches are grep, find and sed run on the server. Here they run for real,
on a small install tree laid out as a Virtuoso installation lays its docs out,
so what is tested is what will run.
"""

from __future__ import annotations

import json
import subprocess

import pytest
from bifrost_mcp import shell, skilldocs
from bifrost_mcp.shell import ShellResult

FND = '''; SKILL Finder data for the cellview functions
("dbOpenCellViewByType"
"dbOpenCellViewByType( t_libName t_cellName t_viewName [ t_viewType ] [ t_mode ] ) => d_cellview / nil"
"Opens a cellview by its type, creating it in mode \\"w\\".")

("dbOpenCellView"
"dbOpenCellView( t_libName t_cellName t_viewName ) => d_cellview / nil"
"Opens a cellview that already exists.")

("dbClose"
"dbClose( d_cellview ) => t"
"Closes a cellview and frees it.")
'''
SCH = '''("schCreatePin"
"schCreatePin( d_cellView d_instMaster t_termName t_direction g_pinNameLocation l_origin t_orientation ) => d_inst / nil"
"Creates a schematic pin instance.")
'''
TGF = ("dbOpenCellViewByType skdfref/cvio.html \"pgfId-100\" HTML\n"
       "schCreatePin skschem_re_schCreatePin.html NULL HTML\n")
CHAPTER = """<html><body><h1>Cellview IO</h1>
<a name="pgfId-050"></a><h2>dbClose</h2><p>Closes a cellview.</p>
<a name="pgfId-100"></a><h2>dbOpenCellViewByType</h2>
<p>Opens a cellview of the given type.</p><pre>dbOpenCellViewByType( "demo_lib" "ota_5t" "schematic" "schematic" "r" )</pre>
<h3>Arguments</h3><p>t_mode: &quot;r&quot; read, &quot;w&quot; write.</p>
</body></html>"""
PAGE = ("<html><head><title>schCreatePin</title><style>p{}</style></head><body>"
        "<h2>schCreatePin</h2><p>Creates a pin.</p><p>t_direction: input, output, inputOutput"
        "</p></body></html>")


@pytest.fixture
def install(tmp_path):
    root = tmp_path / "cadence" / "IC231"
    (root / "doc" / "finder" / "SKILL" / "db").mkdir(parents=True)
    (root / "doc" / "finder" / "SKILL" / "sch").mkdir(parents=True)
    (root / "doc" / "finder" / "SKILL" / "db" / "db.fnd").write_text(FND)
    (root / "doc" / "finder" / "SKILL" / "sch" / "sch.fnd").write_text(SCH)
    (root / "doc" / "api_more_info").mkdir(parents=True)
    (root / "doc" / "api_more_info" / "api_more_info.tgf").write_text(TGF)
    (root / "doc" / "skdfref").mkdir()
    (root / "doc" / "skdfref" / "cvio.html").write_text(CHAPTER)
    (root / "doc" / "skschem").mkdir()
    (root / "doc" / "skschem" / "skschem_re_schCreatePin.html").write_text(PAGE)
    (root / "Hotfix_IC23.10.030_lnx86.sdp").write_text("")
    (root / "tools" / "bin").mkdir(parents=True)
    return root


def run_here(command, *, confirm=False, timeout_s=120.0, workdir=None, max_bytes=60_000):
    assert shell.is_read_only(command), command        # never needs confirm
    done = subprocess.run(["sh", "-c", command], capture_output=True, text=True, check=False)
    return ShellResult(command, done.returncode, done.stdout)


class FakeCiw:
    def __init__(self, root, loaded=("dbOpenCellViewByType", "dbClose")):
        self.root, self.loaded, self.calls = str(root), set(loaded), []

    def run(self, expr, timeout_s=90.0):
        import re

        from bifrost_mcp.ciw import SkillResult
        self.calls.append(expr)
        if expr == "cdsGetInstPath()":
            return SkillResult("t", "OK", lines=[f'"{self.root}"'])
        names = re.findall(r"fboundp\('(\w+)\)", expr)
        return SkillResult("t", "OK", lines=['"' + "".join(
            "Y" if n in self.loaded else "N" for n in names) + '"'])


@pytest.fixture
def lab(install, monkeypatch):
    from bifrost_mcp import server as srv
    from bifrost_mcp.transport import RemoteRead

    monkeypatch.setattr(srv, "_DOCS", {})
    monkeypatch.setattr(srv.SESSION, "run_command", run_here)
    monkeypatch.setattr(srv.SESSION, "ciw", FakeCiw(install))
    monkeypatch.setattr(srv.SESSION, "read_remote", lambda path, max_bytes=2_000_000:
                        RemoteRead(open(path, "rb").read()[:max_bytes], "sharedfs", 0.0))
    return srv


# ------------------------------------------------------------------- pure
def test_finder_entries_are_parsed_whole_and_unescaped() -> None:
    entries = skilldocs.parse_entries(FND)
    assert [e.name for e in entries] == ["dbOpenCellViewByType", "dbOpenCellView", "dbClose"]
    assert 'mode "w"' in entries[0].description


def test_releases_are_read_from_marker_names() -> None:
    assert skilldocs.version_from_names("Base_IC06.18.000_lnx86.sdp") == "6.1.8"
    assert skilldocs.version_from_names("Hotfix_IC23.10.030_lnx86.sdp") == "23.1"
    assert skilldocs.version_from_names("/opt/cadence/IC618") == "6.1.8"


@pytest.mark.parametrize("bad", ["db|rm", "a;b", "a>b", "`x`", "$(id)", "x'y"])
def test_a_query_that_could_escape_the_read_only_shell_is_refused(bad) -> None:
    with pytest.raises(skilldocs.DocsError):
        skilldocs.find_command("/opt/c", bad, "regex")


def test_html_is_reduced_to_readable_text() -> None:
    text = skilldocs.html_to_text(PAGE)
    assert "Creates a pin." in text and "<" not in text and "p{}" not in text


# ------------------------------------------------------------- the tools
def test_the_install_is_found_from_the_running_virtuoso(lab, install) -> None:
    info = json.loads(lab.skill_doc_info())
    assert info["install_root"] == str(install)
    assert info["release"] == "23.1" and info["finder_files"] == 2
    assert info["page_index"] is True


def test_find_returns_exact_syntax_and_whether_it_is_loaded(lab) -> None:
    out = json.loads(lab.skill_find("dbOpen"))
    names = [r["name"] for r in out["results"]]
    assert names == ["dbOpenCellView", "dbOpenCellViewByType"]
    by = {r["name"]: r for r in out["results"]}
    assert by["dbOpenCellViewByType"]["syntax"].startswith("dbOpenCellViewByType( t_libName")
    assert by["dbOpenCellViewByType"]["loaded"] is True
    assert by["dbOpenCellView"]["loaded"] is False


def test_exact_prefix_regex_and_description_searches(lab) -> None:
    assert [r["name"] for r in json.loads(lab.skill_find("dbClose", mode="exact"))["results"]] == ["dbClose"]
    assert json.loads(lab.skill_find("dbOpen", mode="exact"))["found"] == 0
    assert len(json.loads(lab.skill_find("dbOpen", mode="prefix"))["results"]) == 2
    assert [r["name"] for r in json.loads(lab.skill_find("^sch.*Pin$", mode="regex"))["results"]] == ["schCreatePin"]
    desc = json.loads(lab.skill_find("frees it", in_descriptions=True))
    assert [r["name"] for r in desc["results"]] == ["dbClose"]


def test_a_miss_says_how_to_look_again(lab) -> None:
    out = json.loads(lab.skill_find("noSuchThing"))
    assert out["found"] == 0 and "before concluding" in out["note"]


def test_a_chapter_page_is_cut_to_the_functions_topic(lab) -> None:
    out = json.loads(lab.skill_doc("dbOpenCellViewByType"))
    assert out["style"] == "chapter"
    assert "Opens a cellview of the given type" in out["text"]
    assert 't_mode: "r" read' in out["text"]
    assert "Closes a cellview" not in out["text"]          # the earlier topic is not included


def test_a_per_function_page_is_found_and_read(lab) -> None:
    out = json.loads(lab.skill_doc("schCreatePin"))
    assert out["style"] == "per-function" and "t_direction: input" in out["text"]
    assert out["page"].endswith("skschem_re_schCreatePin.html")


def test_an_unindexed_function_says_so(lab) -> None:
    assert lab.skill_doc("dbClose").startswith("[not_found]")


def test_searching_every_doc_set_names_the_pages(lab) -> None:
    out = json.loads(lab.skill_doc_search("inputOutput"))
    assert out["found"] == 1 and out["pages"][0]["page"].endswith("schCreatePin.html")
    assert "inputOutput" in out["pages"][0]["snippet"]
