"""SKILL API discovery from the documentation installed with Virtuoso.

SKILL function names, signatures and argument orders are not reliably in any
model's training data, and they change between releases. The installation
on the design server carries the ground truth:

``<install>/doc/finder/SKILL/**.fnd``
    The SKILL Finder database: one entry per function, three quoted strings
    (name, syntax, one-line description).
``<install>/doc/api_more_info/api_more_info.tgf``
    One line per function: ``<function> <file> <anchor-or-NULL> <format>``,
    pointing at the page that documents it. Older releases put many functions
    in one chapter page (an anchor selects the topic); newer ones give each
    function its own page (anchor NULL).
``<install>/*.sdp``
    Marker files whose names carry the release, e.g. Base_IC23.10.030 -> 23.1.

Over the VNC pixel channel a few kilobytes a second come back, so nothing
here downloads the database: every search runs on the server with grep and
returns only what matched. The commands are built to pass the shell's
read-only test (shell.is_read_only), so they need no confirmation: no pipe,
semicolon or angle bracket inside a pattern, no command substitution. HTML is
reduced to text here, on this machine.

Everything in this module is pure: strings in, commands and parsed results
out. The tools in server.py run the commands.
"""

from __future__ import annotations

import html
import re
import shlex
from dataclasses import dataclass

from .errors import VVError

MODES = ("fuzzy", "exact", "prefix", "regex")

#: What a function name may be. SKILL names are words; this also keeps a name
#: safe to put in a grep pattern and a SKILL expression.
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
#: What a query may contain. No pipe, semicolon, angle bracket, quote,
#: backtick or dollar-paren: the shell's read-only test would refuse the
#: command, and none is needed to find a function.
QUERY_RE = re.compile(r"^[A-Za-z0-9_ .*+?^$\[\]()\-]{1,120}$")

#: One Finder entry: ("name" newline "syntax" newline "description").
_ENTRY = re.compile(
    r'\(\s*"([^"]+)"\s*\n\s*"((?:[^"\\]|\\.)*)"\s*\n\s*"((?:[^"\\]|\\.)*)"\s*\)',
    re.DOTALL,
)


class DocsError(VVError):
    code = "skill_docs"
    hint = "skill_doc_info() says where the installed documentation is and what it holds."


@dataclass(frozen=True)
class Entry:
    name: str
    syntax: str
    description: str

    def as_dict(self) -> dict:
        return {"name": self.name, "syntax": self.syntax, "description": self.description}


def vet_query(query: str) -> str:
    query = str(query).strip()
    if not QUERY_RE.match(query) or "$(" in query:
        raise DocsError("a query is letters, digits, spaces and . * + ? ^ $ [ ] ( ) - "
                        "only; search for one name or phrase at a time")
    return query


def vet_name(name: str) -> str:
    name = str(name).strip()
    if not NAME_RE.match(name):
        raise DocsError(f"{name!r} is not a SKILL function name")
    return name


# ------------------------------------------------------------------ finder
def finder_dir(root: str) -> str:
    return f"{root.rstrip('/')}/doc/finder/SKILL"


def name_pattern(query: str, mode: str) -> tuple[str, bool]:
    """The grep -E pattern for an entry's first line, and whether to ignore case."""
    if mode not in MODES:
        raise DocsError(f"mode must be one of {list(MODES)}")
    if mode == "exact":
        return '^[(][[:space:]]*"' + re.escape(vet_name(query)) + '"[[:space:]]*$', False
    if mode == "prefix":
        return '^[(][[:space:]]*"' + re.escape(vet_name(query)) + '[^"]*"', False
    if mode == "fuzzy":
        return '^[(][[:space:]]*"[^"]*' + re.escape(vet_name(query)) + '[^"]*"', True
    query = vet_query(query)
    body = query
    head = '^[(][[:space:]]*"' + ("" if body.startswith("^") else '[^"]*')
    tail = "" if body.endswith("$") else '[^"]*'
    body = body.lstrip("^").rstrip("$")
    return head + body + tail + '"', False


def find_command(root: str, query: str, mode: str = "fuzzy", *,
                 in_descriptions: bool = False, limit: int = 20) -> str:
    """The read-only command that finds Finder entries on the server.

    By name: grep the entries' first lines and take the two lines after each
    (the syntax and the description). In descriptions: a fixed-string,
    case-insensitive grep with two lines either side, so every entry the
    phrase falls in comes back whole; parse_entries keeps only whole ones.
    """
    limit = max(1, min(int(limit), 200))
    where = shlex.quote(finder_dir(root))
    if in_descriptions:
        phrase = vet_query(query)
        return (f"grep -r -h -i -F -B2 -A2 --include='*.fnd' -e {shlex.quote(phrase)} {where}"
                f" | head -n {limit * 6}")
    pattern, nocase = name_pattern(query, mode)
    flags = "-r -h -E -A2" + (" -i" if nocase else "")
    return (f"grep {flags} --include='*.fnd' -e {shlex.quote(pattern)} {where}"
            f" | head -n {limit * 4}")


def parse_entries(text: str) -> list[Entry]:
    """Every whole Finder entry in grep's output, first occurrence of each name."""
    lines = [ln for ln in text.splitlines() if ln.strip() != "--" and not ln.startswith(";")]
    seen: set[str] = set()
    out = []
    for m in _ENTRY.finditer("\n".join(lines)):
        name = m.group(1).strip()
        if name in seen:
            continue
        seen.add(name)
        out.append(Entry(name, _unescape(m.group(2)), _unescape(m.group(3))))
    return out


def rank(entries: list[Entry], query: str, mode: str, in_descriptions: bool) -> list[Entry]:
    """Exact name first, then names starting with the query, then the rest."""
    q = query.lower()
    if in_descriptions:
        entries = [e for e in entries if q in e.description.lower() or q in e.name.lower()]

    def key(e: Entry):
        n = e.name.lower()
        return (n != q, not n.startswith(q), len(n), n)
    return sorted(entries, key=key)


def _unescape(s: str) -> str:
    return re.sub(r"\\(.)", r"\1", s).strip()


# --------------------------------------------------------------- the pages
@dataclass(frozen=True)
class PageRef:
    function: str
    file: str
    anchor: str | None
    format: str


def tgf_path(root: str) -> str:
    return f"{root.rstrip('/')}/doc/api_more_info/api_more_info.tgf"


def tgf_command(root: str, name: str) -> str:
    name = vet_name(name)
    return f"grep -m1 -E -e {shlex.quote('^' + name + '[[:space:]]')} {shlex.quote(tgf_path(root))}"


def parse_tgf_line(text: str, name: str) -> PageRef | None:
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] == name:
            anchor = parts[2].strip('"')
            return PageRef(name, parts[1], None if anchor in ("NULL", "") else anchor,
                           parts[3] if len(parts) > 3 else "HTML")
    return None


def locate_command(root: str, ref: PageRef) -> str | None:
    """None when the tgf path is already usable; else a find for its file name."""
    if "/" in ref.file:
        return None
    base = ref.file
    if not re.match(r"^[A-Za-z0-9_.\-]+$", base):
        raise DocsError(f"unexpected page name {base!r}")
    return (f"find {shlex.quote(root.rstrip('/') + '/doc')} -type f -name {shlex.quote(base)}"
            " | head -n 1")


def page_path(root: str, ref: PageRef, found: str = "") -> str:
    if found.strip():
        return found.strip().splitlines()[0]
    return f"{root.rstrip('/')}/doc/{ref.file}"


def anchor_line_command(path: str, anchor: str) -> str:
    if not re.match(r"^[A-Za-z0-9_.:\-]+$", anchor):
        raise DocsError(f"unexpected anchor {anchor!r}")
    return f"grep -n -m1 -F -e {shlex.quote(anchor)} {shlex.quote(path)} | cut -d: -f1"


def slice_command(path: str, first: int, lines: int = 400) -> str:
    first = max(1, int(first))
    return f"sed -n {first},{first + int(lines)}p {shlex.quote(path)}"


def html_to_text(raw: str, limit: int = 12000) -> str:
    """Readable text from a documentation page: no tags, scripts or styles."""
    raw = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</h\d>|</li>|</tr>|</pre>", "\n", raw)
    raw = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(raw)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    text = "\n".join(line.strip() for line in text.splitlines()).strip()
    if len(text) > limit:
        text = text[:limit].rsplit("\n", 1)[0] + "\n[... cut here; the page continues]"
    return text


# -------------------------------------------------------------- doc search
def search_command(root: str, phrase: str, limit: int = 15) -> str:
    """One matching line per page, across every installed doc set."""
    phrase = vet_query(phrase)
    limit = max(1, min(int(limit), 100))
    return (f"grep -r -i -F -m1 -H --include='*.html' -e {shlex.quote(phrase)} "
            f"{shlex.quote(root.rstrip('/') + '/doc')} | head -n {limit}")


def parse_search(text: str, root: str) -> list[dict]:
    out = []
    base = root.rstrip("/") + "/doc/"
    for line in text.splitlines():
        path, sep, rest = line.partition(":")
        if not sep:
            continue
        snippet = html_to_text(rest, limit=240)
        out.append({"page": path[len(base):] if path.startswith(base) else path,
                    "path": path, "snippet": snippet.replace("\n", " ")})
    return out


# ---------------------------------------------------------------- the root
def install_from_skill(text: str) -> str | None:
    """The install path from cdsGetInstPath()'s printed result."""
    m = re.search(r'"(/[^"]+)"', text) or re.search(r"(/\S+)", text)
    return m.group(1).rstrip("/") if m else None


def roots_from_binary(path: str) -> list[str]:
    """Every ancestor of `which virtuoso`, nearest first, as candidate roots."""
    path = path.strip().splitlines()[0] if path.strip() else ""
    parts = [p for p in path.split("/") if p]
    return ["/" + "/".join(parts[:i]) for i in range(len(parts) - 1, 0, -1)]


def probe_command(candidates: list[str]) -> str:
    """Which candidates have a SKILL Finder, listed by ls; missing ones say nothing."""
    dirs = " ".join(shlex.quote(finder_dir(c)) for c in candidates)
    return f"ls -d {dirs} 2>/dev/null"


def root_from_probe(text: str) -> str | None:
    for line in text.splitlines():
        line = line.strip()
        if line.endswith("/doc/finder/SKILL"):
            return line[: -len("/doc/finder/SKILL")]
    return None


def version_from_names(names: str) -> str | None:
    """The release from an install root's *.sdp marker names, or its IC### name.

    Base_IC06.18.000_lnx86.sdp -> 6.1.8; Hotfix_IC23.10.030_lnx86.sdp -> 23.1.
    """
    for m in re.finditer(r"IC(\d{2})\.(\d)(\d)\.\d+", names):
        major, minor, patch = int(m.group(1)), m.group(2), m.group(3)
        return f"{major}.{minor}" + (f".{patch}" if patch != "0" else "")
    m = re.search(r"\bIC(\d)(\d)(\d)\b", names)
    if m:
        d = m.groups()
        return f"{d[0]}.{d[1]}.{d[2]}" if d[0] in "56" else f"{d[0]}{d[1]}.{d[2]}"
    return None
