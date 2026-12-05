"""Static checks on SKILL source, run before it is typed onto the machine.

Typing agent.il over RFB takes a couple of minutes.  Discovering afterwards
that it has an unbalanced parenthesis -- and that the CIW is now sitting at a
continuation prompt swallowing everything the agent sends -- is an expensive
way to find out.  These checks are cheap and run first.

They are not a SKILL parser.  They are the three things that actually go
wrong: unbalanced delimiters, an unterminated string, and a non-ASCII
character that cannot be typed at all.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

#: Functions this project refuses to ship.  The SKILL layer is a read-mostly
#: assistant; destroying design data is never one keystroke away.
DESTRUCTIVE = (
    "ddDeleteObj", "dbDeleteObject", "deleteCellView", "ddDeleteLib",
    "dbPurge", "hiQuit", "exitVirtuoso", "ddDelete",
)


@dataclass
class SkillReport:
    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    procedures: list[str] = field(default_factory=list)
    depth_at_end: int = 0

    def render(self) -> str:
        lines = [f"{'ok' if self.ok else 'FAILED'}: {len(self.procedures)} procedures"]
        lines += [f"  error: {e}" for e in self.errors]
        lines += [f"  warning: {w}" for w in self.warnings]
        return "\n".join(lines)


def check(source: str, *, allow_destructive: bool = False) -> SkillReport:
    report = SkillReport(ok=True)
    depth = 0
    line_no = 1
    in_string = False
    in_comment = False
    escaped = False
    opens: list[int] = []
    i = 0

    while i < len(source):
        ch = source[i]
        if ch == "\n":
            line_no += 1
            in_comment = False
            if in_string:
                report.errors.append(f"line {line_no - 1}: string literal is not closed")
                report.ok = False
                in_string = False
            i += 1
            continue
        if in_comment:
            i += 1
            continue
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == ";":
            in_comment = True
        elif ch == '"':
            in_string = True
        elif ch == "(":
            depth += 1
            opens.append(line_no)
        elif ch == ")":
            depth -= 1
            if opens:
                opens.pop()
            if depth < 0:
                report.errors.append(f"line {line_no}: closing parenthesis with nothing open")
                report.ok = False
                depth = 0
        i += 1

    if in_string:
        report.errors.append("file ends inside a string literal")
        report.ok = False
    if depth != 0:
        where = f" (oldest unclosed opened on line {opens[0]})" if opens else ""
        report.errors.append(f"{depth} unclosed parenthesis/es at end of file{where}")
        report.ok = False
    report.depth_at_end = depth

    for index, ch in enumerate(source):
        if ord(ch) > 0x7E and ch not in "\n\t":
            line = source.count("\n", 0, index) + 1
            report.errors.append(
                f"line {line}: non-ASCII character {ch!r} cannot be typed over RFB"
            )
            report.ok = False
            break

    for line_number, name in _spaced_calls(_strip_comments(source)):
        report.errors.append(
            f"line {line_number}: '{name} (' has whitespace before the parenthesis. "
            "SKILL's algebraic syntax only reads NAME( as a call; with a space it "
            f"parses {name} as a variable and the parenthesised part as a separate "
            "expression, which is almost never what was meant"
        )
        report.ok = False

    for number, line in enumerate(_strip_comments(source).splitlines(), start=1):
        if re.search(r"\breturn\s*\(", line):
            report.errors.append(
                f"line {number}: return() only works inside a prog block in "
                "SKILL. Inside a procedure or a let it raises at runtime, "
                "which over this link looks like the call simply vanishing. "
                "Restructure with if/else."
            )
            report.ok = False

    report.procedures = _procedures(source)
    if not report.procedures:
        report.warnings.append("no procedure definitions found; is this the right file?")

    if not allow_destructive:
        stripped = _strip_comments(source)
        for name in DESTRUCTIVE:
            if name in stripped:
                report.errors.append(
                    f"{name} appears in the source; this project does not ship "
                    "SKILL that can destroy design data"
                )
                report.ok = False
    return report


def _strip_comments(source: str) -> str:
    out = []
    for line in source.splitlines():
        in_string = False
        escaped = False
        for i, ch in enumerate(line):
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == ";":
                line = line[:i]
                break
        out.append(line)
    return "\n".join(out)


#: SKILL forms whose opening parenthesis must touch the name.  Checking a
#: curated list rather than every identifier avoids firing on the places where
#: ``name (`` is perfectly legal -- a ``let`` binding list such as
#: ``let( (a (b 1) c) ...)``, or an ``@optional (arg default)`` declaration.
_CALL_NAMES = frozenset({
    "let", "prog", "progn", "procedure", "lambda", "nlambda", "macro",
    "if", "when", "unless", "cond", "case", "caseq", "foreach", "for",
    "while", "errset", "setq", "list", "cons", "car", "cdr", "cadr", "append",
    "strcat", "sprintf", "printf", "fprintf", "length", "reverse", "sort",
    "member", "memq", "index", "substring", "strlen", "nth", "nthcdr",
    "outfile", "infile", "gets", "close", "load", "eval", "evalstring",
    "boundp", "listp", "null", "equal", "rexMatchp", "simplifyFilename",
    "getShellEnvVar", "system", "apply", "funcall", "declare", "defun",
})


def _spaced_calls(text: str) -> list[tuple[int, str]]:
    """Find ``name (`` -- a form SKILL will not read as a call.

    In SKILL's algebraic syntax the parenthesis has to touch the name.  Written
    with a space, ``let (x)`` is the *variable* ``let`` followed by a separate
    parenthesised expression, and the resulting error surfaces a long way from
    the typo.
    """
    import re as _re

    hits: list[tuple[int, str]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        for match in _re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*)[ \t]+\(", line):
            if match.group(1) in _CALL_NAMES:
                hits.append((number, match.group(1)))
    return hits


def _procedures(source: str) -> list[str]:
    names: list[str] = []
    text = _strip_comments(source)
    needle = "procedure("
    start = 0
    while True:
        at = text.find(needle, start)
        if at < 0:
            return names
        # Only count it when "procedure" starts a token.
        if at == 0 or not (text[at - 1].isalnum() or text[at - 1] in "_"):
            rest = text[at + len(needle):].lstrip()
            name = ""
            for ch in rest:
                if ch.isalnum() or ch == "_":
                    name += ch
                else:
                    break
            if name:
                names.append(name)
        start = at + len(needle)
