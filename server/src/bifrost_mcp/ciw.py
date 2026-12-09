"""Talking to Virtuoso's Command Interpreter Window.

Every action is a single typed call to ``ag_rq``, which carries four things:

* a *token*, so a reply can be told apart from the answer to the last question;
* the *Adler-32* of the expression, so a keystroke lost on the way is detected
  before anything is evaluated;
* the expression itself, as a SKILL string;
* nothing else -- no clicking, no menu navigation, no GUI state to get wrong.

Several calls that do not depend on each other can go as one typed call,
``ag_rqMany`` (agent.il 1.6.0): one checksum over them all, one answer with
each call's inside it, so a batch costs one typed line and one read.

Reading the answer prefers the pixel channel, which is byte-exact.  OCR is the
fallback and is clearly labelled as such in the result, because the difference
matters: an OCR read is fine for deciding what to do next and is not fine as
the basis for writing a parameter back.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field

from . import ocr as ocr_mod
from . import selftest, verify
from .config import Config
from .errors import CalibrationMissing, SkillError, SkillTimeout, VVError
from .guard import Guard
from .journal import Journal
from .pixel import PixelChannel
from .vnc import VncLink

log = logging.getLogger(__name__)

HEADER_RE = re.compile(
    r"<<AG\s+v=(?P<v>\S+)\s+tok=(?P<tok>\S+)\s+st=(?P<st>\S+)\s+"
    r"page=(?P<page>\d+)/(?P<pages>\d+)\s+lines=(?P<lines>\d+)\s+of=(?P<of>\d+)>>"
)
FOOTER_RE = re.compile(r"<<END\s+tok=(?P<tok>\S+)\s+page=(?P<page>\d+)/(?P<pages>\d+)>>")

#: Names we are willing to drop into a SKILL expression.  Deliberately strict:
#: a library name is not a place where a quote character has any business, and
#: refusing them outright removes expression injection as a category.
SAFE_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.$\-]*$")

#: Beyond this, typing the call takes long enough that something has gone wrong
#: with the plan rather than with the link.
MAX_EXPR_CHARS = 1400


class UnsafeName(VVError):
    code = "unsafe_name"
    hint = "Library, cell, view and instance names must be plain identifiers."


#: The most calls run_many takes at once.
MAX_BATCH = 100
#: The most pages of one typed answer run_many reads, as read_all_pages does.
BATCH_PAGES = 20
#: The most calls one typed batch (ag_rqMany) carries: their answers come
#: back together, BATCH_PAGES pages at most.
TYPED_BATCH = 20
#: The longest typed batch: as long as the longest single typed call.
TYPED_BATCH_CHARS = MAX_EXPR_CHARS + 40
#: The first agent.il with ag_rqMany.
BATCH_SINCE = (1, 6, 0)
#: The line before each call's answer inside a batch's answer.
CALL_RE = re.compile(r"^<<CALL (?P<i>\d+)/(?P<n>\d+) st=(?P<st>\S+) lines=(?P<lines>\d+)>>$")
#: What cannot go in a batch: ag_page re-reads the last answer, which inside
#: a batch is another call's; ag_rq and ag_rqMany carry calls of their own.
NOT_BATCHED = frozenset({"ag_page", "ag_rq", "ag_rqMany"})


class NotRun(VVError):
    """A call of a batch that was not sent, because of a failure before it."""

    code = "not_run"
    hint = ("Nothing of this call was sent, so it did not run. Send it again once the "
            "failure before it is dealt with.")


class BatchAnswerLost(VVError):
    """A call of a typed batch that may have run, but whose answer was not read."""

    code = "batch_answer_lost"
    hint = ("This call went in one typed call with others and may have run; its answer "
            "was not read. A call that only reads can be sent again on its own; check "
            "what a call that writes did before sending it again.")


def agent_version(text: str | None) -> tuple[int, ...]:
    """An agent.il version as numbers, () if it is not one."""
    try:
        return tuple(int(part) for part in (text or "").split(".")[:3])
    except ValueError:
        return ()


def split_batch(lines: list[str], n: int) -> list[tuple[str, list[str]]]:
    """The calls' answers in a batch's answer (ag_rqMany): (status, lines)
    for each call, in order, as far as they come whole."""
    out: list[tuple[str, list[str]]] = []
    at = 0
    for k in range(1, n + 1):
        match = CALL_RE.match(lines[at]) if at < len(lines) else None
        if not match or int(match.group("i")) != k or int(match.group("n")) != n:
            break
        count = int(match.group("lines"))
        body = lines[at + 1: at + 1 + count]
        if len(body) < count:
            break
        out.append((match.group("st"), body))
        at += 1 + count
    return out


@dataclass
class SkillResult:
    token: str
    status: str
    page: int = 1
    pages: int = 1
    lines: list[str] = field(default_factory=list)
    raw: str = ""
    source: str = "pixel"
    seconds: float = 0.0
    exact: bool = True
    #: For a write, how the value that came back compared with the one asked
    #: for. None for reads.
    verification: "verify.Verification | None" = None
    #: For a read through the schematic mirror (mirror.py): how it was
    #: answered, the copy's version and how long ago it was checked.
    mirror: dict | None = None
    #: The agent.il version the answer's header gave (typed calls).
    agent: str = ""

    @property
    def ok(self) -> bool:
        return self.status in ("OK", "DRYRUN")

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def as_dict(self) -> dict:
        payload = {
            "status": self.status,
            "token": self.token,
            "page": self.page,
            "pages": self.pages,
            "lines": self.lines,
            "read_via": self.source,
            "exact": self.exact,
            "seconds": self.seconds,
        }
        if self.verification is not None:
            payload["verification"] = self.verification.as_dict()
        if self.mirror is not None:
            payload["mirror"] = self.mirror
        return payload


def skill_string(value: str) -> str:
    """Render *value* as a SKILL string literal."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def safe_name(value: str, what: str = "name") -> str:
    if not SAFE_NAME.match(value or ""):
        raise UnsafeName(
            f"{what} {value!r} is not a plain identifier. Allowed: letters, "
            "digits, underscore, dot, dollar and hyphen, starting with a letter, "
            "digit or underscore."
        )
    return value


def adler_pair(text: str) -> tuple[int, int]:
    value = zlib.adler32(text.encode("ascii"))
    return value & 0xFFFF, (value >> 16) & 0xFFFF


def _corrupted(result: SkillResult) -> SkillError:
    """Virtuoso's ERRCK answer to a relayed call: it evaluated nothing."""
    return SkillError(
        "Virtuoso received a corrupted expression and refused to evaluate "
        "it (checksum mismatch). Nothing was changed.\n" + result.text)


class Ciw:
    #: See __init__; class-level too, for a Ciw made without one.
    relay = None
    release: str | None = None
    gate: "selftest.Gate | None" = None
    _looked = False

    def __init__(
        self,
        link: VncLink,
        cfg: Config,
        guard: Guard,
        journal: Journal,
        pixel: PixelChannel | None = None,
    ) -> None:
        self.link = link
        self.cfg = cfg
        self.guard = guard
        self.journal = journal
        self.pixel = pixel
        #: The Virtuoso release this CIW belongs to, once known, and the
        #: compatibility gate its saved record makes (selftest.py). Both are
        #: learned from ag_version_info, at the first call of an agent.il
        #: procedure once any record has been saved, and forgotten when
        #: agent.il is loaded again.
        self.release: str | None = None
        self.gate: selftest.Gate | None = None
        self._looked = False
        #: Told of each expression once it is vetted, before it is sent (the
        #: session's schematic mirror: a call that may write ends its trust).
        self.on_call: Callable[[str], None] | None = None
        #: The agent.il version in the last answer read exactly (the pixel
        #: channel's header); None until then. Typed batches need 1.6.0.
        self.agent_version: str | None = None

    # -- plumbing ---------------------------------------------------------
    def _input_point(self) -> tuple[int, int]:
        return self.cfg.point("ciw_input").as_tuple()

    @staticmethod
    def token() -> str:
        return secrets.token_hex(2)

    def build_call(self, expr: str, token: str) -> str:
        expr = expr.strip()
        if not expr:
            raise VVError("empty SKILL expression")
        if "\n" in expr or "\r" in expr:
            raise VVError(
                "a SKILL expression must be a single line; the CIW evaluates on Return"
            )
        if len(expr) > MAX_EXPR_CHARS:
            raise VVError(
                f"expression is {len(expr)} characters, over the {MAX_EXPR_CHARS} "
                "limit. Put long code in a file, upload it, and load() it instead."
            )
        a, b = adler_pair(expr)
        return f"ag_rq({skill_string(token)} {a} {b} {skill_string(expr)})"

    def build_batch_call(self, exprs: list[str], token: str, *,
                         corrupt: bool = False) -> str:
        """The one call that runs EXPRS in order (ag_rqMany, agent.il 1.6.0).

        Each expression is checked as build_call checks one; the checksum
        covers them joined by newlines, which none holds, so a character lost
        in one or between two refuses the batch. CORRUPT, for skill_selftest,
        sends a checksum one off: Virtuoso must run none of it."""
        items = [expr.strip() for expr in exprs]
        for expr in items:
            self.build_call(expr, token)
        a, b = adler_pair("\n".join(items))
        if corrupt:
            a = (a + 1) & 0xFFFF
        return (f"ag_rqMany({skill_string(token)} {a} {b} list("
                + " ".join(skill_string(expr) for expr in items) + "))")

    #: Words that, seen together, mean a dialog is probably on screen.
    DIALOG_MARKERS = ("OK", "Cancel", "Apply", "Error", "Warning",
                      "Confirm", "Abort", "Retry", "Close", "Dismiss")

    #: Set by the Session once the remote shell exists. Asking X what windows
    #: are open beats reading the screen, and it still works while the CIW is
    #: frozen, because a Virtuoso form is application-modal and the xterm the
    #: shell runs in is a different application.
    dialog_probe = None

    def diagnose(self) -> str:
        """Why did nothing come back? Find out, rather than guess.

        A modal form blocks the CIW completely, and from the far end of a VNC
        link that is indistinguishable from a slow machine.
        """
        if self.dialog_probe is not None:
            try:
                found = self.dialog_probe()
            except Exception:  # noqa: BLE001
                found = None
            if found and found.get("available") and found.get("dialogs"):
                first = found["dialogs"][0]
                return (
                    f"{found['summary']}. A modal form blocks the CIW "
                    "entirely, so no SKILL will run until it is answered. "
                    f"The first is at {first['geometry']}; list_dialogs gives "
                    "all of them with exact geometry, and close_dialog will "
                    "close one that is safe to abandon."
                )
            if found and found.get("available"):
                return (
                    "no dialog is open on the remote desktop, so this is not "
                    "a modal form. The machine may be busy, the CIW may have "
                    "lost focus, or Virtuoso may be wedged."
                )
        try:
            image = self.link.capture()
            text = ocr_mod.read(image, self.cfg.ocr)
        except Exception:  # noqa: BLE001
            return "could not capture the screen to diagnose this"
        if not text.available:
            return (
                "OCR is unavailable, so the screen could not be read "
                f"({text.note}). Take a full screenshot and look for a dialog."
            )
        found = [w for w in self.DIALOG_MARKERS if w.lower() in text.text.lower()]
        if len(found) >= 2:
            return (
                "a dialog looks to be open on the remote desktop (the screen "
                f"shows {', '.join(found)}). A modal form blocks the CIW "
                "entirely, so no SKILL will run until it is dismissed. Take a "
                "full screenshot, then use vnc_click to deal with it."
            )
        return (
            "no dialog markers were found on screen, so Virtuoso is probably "
            "just busy. Raise timeout_s, or check the CIW region for an error."
        )

    # -- the main call ----------------------------------------------------
    def run(
        self,
        expr: str,
        *,
        timeout_s: float = 90.0,
        prefer_pixel: bool = True,
        gated: bool = True,
    ) -> SkillResult:
        """Evaluate *expr* in the CIW and read the answer back.

        Refused before anything is typed when the compatibility record for
        this release says a procedure or function it calls does not work here
        (gated=False is for the self-test, which has to call them).
        """
        self.guard.vet_text(expr)
        if gated:
            self._vet_compat(expr)
        if self.on_call is not None:
            self.on_call(expr)
        token = self.token()
        call = self.build_call(expr, token)
        started = time.monotonic()

        relayed = self._via_relay(expr, call, token, timeout_s)
        if relayed is not None:
            return relayed
        self.link.type_line(call, focus_point=self._input_point())
        self.journal.record("skill", token=token, expr=expr)

        try:
            result = self._read(token, timeout_s=timeout_s, prefer_pixel=prefer_pixel)
        except SkillTimeout as exc:
            raise SkillTimeout(f"{exc}\n\nDiagnosis: {self.diagnose()}") from exc
        result.seconds = round(time.monotonic() - started, 1)
        self.journal.record(
            "skill_result", token=token, status=result.status,
            source=result.source, lines=len(result.lines),
        )
        if result.status == "ERRCK":
            raise SkillError(
                "Virtuoso received a corrupted expression and refused to evaluate "
                "it (checksum mismatch). Nothing was changed. Raise "
                "typing.key_delay_s and retry.\n" + result.text
            )
        return result

    def _via_relay(self, expr: str, call: str, token: str, timeout_s: float):
        """The call over the SKILL relay (relay.py), when it is up; None to type it."""
        from .relay import RelayDown, RelayLost
        relay = self.relay
        if relay is None or not relay.ready:
            return None
        try:
            reply = relay.call(call, token, timeout_s=timeout_s)
        except RelayDown as exc:
            log.warning("%s", exc)
            self.journal.record("relay_down", token=token, why=str(exc), sent=exc.sent)
            if exc.sent:
                # It may have run. Typing it again could run a change twice.
                raise RelayLost(
                    f"{exc}. The call {expr[:120]!r} reached Virtuoso and may have run, "
                    "so it was not typed again.") from exc
            return None
        result = self._relayed(expr, token, reply, relay.how)
        if result.status == "ERRCK":
            raise _corrupted(result)
        return result

    def _relayed(self, expr: str, token: str, reply, how: str) -> SkillResult:
        """A relay's answer as a result, journalled as a typed call is."""
        self.journal.record("skill", token=token, expr=expr, via="relay")
        result = SkillResult(token, reply.status, page=1, pages=1, lines=reply.lines,
                             source=f"relay({how})", seconds=reply.seconds)
        self.journal.record("skill_result", token=token, status=result.status,
                            source=result.source, lines=len(result.lines))
        return result

    # -- several calls at once ----------------------------------------------
    def run_many(
        self,
        exprs: list[str],
        *,
        timeout_s: float = 90.0,
        gated: bool = True,
    ) -> list[SkillResult | VVError]:
        """Evaluate expressions that do not depend on each other's answers, in
        order, each its own call. One item comes back for each: its
        SkillResult, or the VVError that says why it has none.

        Every expression is vetted as run() vets one (the guard, the
        compatibility gate, the line it becomes) before any is sent, so one
        that is refused stops the batch before anything runs. Over the SKILL
        relay the calls go together (SkillRelay.call_many) and share one round
        trip instead of taking one each; each keeps its own token, checksum,
        status and journal records, and Virtuoso still evaluates them one at a
        time, in order. Without the relay they are typed one at a time, as
        run() types one, and each answer is read whole before the next call
        replaces it in Virtuoso.

        If the relay fails part way, the answers that came back stand. When it
        failed before the next call reached Virtuoso (its helper gone), that
        call and the rest are typed, as run() types a call the relay could not
        carry. When it delivered a call and lost the answer, that call may have
        run, and so may any other it had sent: none is sent again (RelayLost),
        and the calls it had not sent are not sent either (NotRun), as
        Virtuoso may still be busy with the lost one. Typing stops at the first
        call that fails; the calls after it are not sent (NotRun).
        """
        from .relay import RelayDown, RelayLost
        if not exprs:
            raise VVError("no SKILL expressions to run")
        if len(exprs) > MAX_BATCH:
            raise VVError(f"{len(exprs)} expressions; one batch takes at most {MAX_BATCH}")
        calls: list[tuple[str, str]] = []
        tokens: set[str] = set()
        for n, expr in enumerate(exprs, 1):
            try:
                self.guard.vet_text(expr)
                if gated:
                    self._vet_compat(expr)
                self._vet_batched(expr)
                token = self.token()
                while token in tokens:              # tokens within a batch are distinct
                    token = self.token()
                tokens.add(token)
                calls.append((self.build_call(expr, token), token))
            except VVError as exc:
                exc.args = (f"expression {n} of {len(exprs)} (nothing in the batch was "
                            f"sent): {exc}",)
                raise
        if self.on_call is not None:
            for expr in exprs:
                self.on_call(expr)

        out: list[SkillResult | VVError] = []
        relay = self.relay
        if relay is not None and relay.ready:
            down = None
            try:
                replies = relay.call_many(calls, timeout_s=timeout_s)
            except RelayDown as exc:
                replies, down = list(exc.done), exc
            for expr, (_, token), reply in zip(exprs, calls, replies):
                result = self._relayed(expr, token, reply, relay.how)
                out.append(_corrupted(result) if result.status == "ERRCK" else result)
            if down is None:
                return out
            log.warning("%s", down)
            self.journal.record("relay_down", token=calls[len(out)][1], why=str(down),
                                sent=down.sent)
            if down.sent:
                reached = len(calls) if down.reached is None else down.reached
                first = len(out)
                for i in range(first, reached):
                    self.journal.record("skill", token=calls[i][1], expr=exprs[i],
                                        via="relay", answered=False)
                    out.append(RelayLost(
                        f"{down}. This call reached Virtuoso and may have run, so it was "
                        "not sent again." if i == first else
                        "the relay had sent this call after one whose answer it lost; it may "
                        "have run, so it was not sent again."))
                while len(out) < len(calls):
                    out.append(NotRun("not sent: the relay lost the answer to a call before "
                                      "it, and Virtuoso may still be busy with that one"))
                return out
        # Typed: no relay, or it failed before these reached Virtuoso. With
        # agent.il 1.6.0 several go as one typed call (ag_rqMany), else one
        # at a time; the first call of a session goes alone, and its answer
        # says which agent.il is loaded.
        i, failed = len(out), None
        while i < len(calls) and failed is None:
            end = self._batch_end(exprs, i) if self._types_batches() else i + 1
            if end - i > 1:
                self.guard.check_stop()
                got = self._batch(exprs[i:end], timeout_s=timeout_s)
                out.extend(got)
                lost = [k for k, r in enumerate(got) if isinstance(r, VVError)]
                if lost:
                    failed = i + lost[0] + 1
                i = end
                continue
            try:
                self.guard.check_stop()
                started = time.monotonic()
                result = self.run(exprs[i], timeout_s=timeout_s, gated=gated)
                if result.pages > result.page:
                    result = self.read_all_pages(result, limit=BATCH_PAGES)
                    result.page = min(result.pages, BATCH_PAGES)
                    result.seconds = round(time.monotonic() - started, 1)
                out.append(result)
            except VVError as exc:
                out.append(exc)
                failed = i + 1
            i += 1
        while len(out) < len(calls):
            out.append(NotRun(f"not sent: call {failed} of the batch failed before it"))
        return out

    # -- several calls in one typed call (ag_rqMany) -------------------------
    def _vet_batched(self, expr: str) -> None:
        names = selftest.called_names(expr) & NOT_BATCHED
        if names:
            raise VVError(f"{', '.join(sorted(names))} cannot go in a batch: ag_page re-reads "
                          "the last answer, which in a batch is another call's, and ag_rq "
                          "and ag_rqMany carry calls of their own. Send it on its own.")

    def _types_batches(self) -> bool:
        """Whether calls typed together can go as one call: agent.il 1.6.0 is
        loaded, batches are on, and the release's record does not refuse it."""
        if not self.cfg.typing.batch:
            return False
        if agent_version(self.agent_version) < BATCH_SINCE:
            return False
        return self.gate is None or not ({"ag_rqMany", "ag_join", selftest.LOAD}
                                         & set(self.gate.broken))

    def _batch_end(self, exprs: list[str], start: int) -> int:
        """Where the typed batch that starts at START ends: as many calls as fit
        in one typed line, TYPED_BATCH at most."""
        end = start
        chars = len(self.build_batch_call([], "0000"))
        while end < len(exprs) and end - start < TYPED_BATCH:
            add = len(skill_string(exprs[end].strip())) + 1
            if end > start and chars + add > TYPED_BATCH_CHARS:
                break
            chars += add
            end += 1
        return end

    def run_batch(self, exprs: list[str], *, timeout_s: float = 90.0, gated: bool = True,
                  corrupt: bool = False) -> list[SkillResult | VVError]:
        """Run EXPRS in one call to ag_rqMany (agent.il 1.6.0), over the SKILL
        relay when it is up, typed when not; one item back for each, its
        SkillResult or the VVError that says why it has none, as run_many
        gives. skill_selftest checks ag_rqMany with it; run_many types its
        batches through the same path."""
        if not exprs:
            raise VVError("no SKILL expressions to run")
        if len(exprs) > TYPED_BATCH:
            raise VVError(f"{len(exprs)} expressions; one call carries at most {TYPED_BATCH}")
        for n, expr in enumerate(exprs, 1):
            try:
                self.guard.vet_text(expr)
                if gated:
                    self._vet_compat(expr)
                self._vet_batched(expr)
            except VVError as exc:
                exc.args = (f"expression {n} of {len(exprs)} (nothing in the batch was "
                            f"sent): {exc}",)
                raise
        if self.on_call is not None:
            for expr in exprs:
                self.on_call(expr)
        return self._batch(exprs, timeout_s=timeout_s, corrupt=corrupt)

    def _batch(self, exprs: list[str], *, timeout_s: float,
               corrupt: bool = False) -> list[SkillResult | VVError]:
        """Send EXPRS as one ag_rqMany call (vetted already) and split its answer."""
        from .relay import RelayDown
        token = self.token()
        call = self.build_batch_call(exprs, token, corrupt=corrupt)
        tokens = [f"{token}.{k}" for k in range(1, len(exprs) + 1)]
        started = time.monotonic()
        relay, result = self.relay, None
        if relay is not None and relay.ready:
            try:
                reply = relay.call(call, token, timeout_s=timeout_s)
                result = SkillResult(token, reply.status, lines=reply.lines,
                                     source=f"relay({relay.how})", seconds=reply.seconds)
            except RelayDown as exc:
                log.warning("%s", exc)
                self.journal.record("relay_down", token=token, why=str(exc), sent=exc.sent)
                if exc.sent:
                    for tok, expr in zip(tokens, exprs):
                        self.journal.record("skill", token=tok, expr=expr, batch=token,
                                            via="relay", answered=False)
                    return [BatchAnswerLost(
                        f"{exc}. The batch reached Virtuoso and may have run, so it was not "
                        "typed again.")] + [BatchAnswerLost(
                            "in one call with the call before it, which reached Virtuoso and "
                            "may have run; not typed again") for _ in exprs[1:]]
        via = "relay" if result is not None else "typed"
        for tok, expr in zip(tokens, exprs):
            self.journal.record("skill", token=tok, expr=expr, batch=token, via=via)
        if result is None:
            self.link.type_line(call, focus_point=self._input_point())
            try:
                result = self._read(token, timeout_s=timeout_s)
                if result.pages > result.page:
                    result = self.read_all_pages(result, limit=BATCH_PAGES)
            except VVError as exc:
                if isinstance(exc, SkillTimeout):
                    exc = SkillTimeout(f"{exc}\n\nDiagnosis: {self.diagnose()}")
                return [exc] + [BatchAnswerLost(
                    "typed in one call with the call before it, which got no answer; it may "
                    "have run") for _ in exprs[1:]]
        seconds = round(time.monotonic() - started, 1)
        if result.status == "ERRCK":
            return [_corrupted(result) for _ in exprs]
        if result.status != "OK":
            why = " / ".join(result.lines)[:300]
            return [BatchAnswerLost(f"the batch answered {result.status}, not with its calls' "
                                    f"answers ({why}); some may have run") for _ in exprs]
        parts = split_batch(result.lines, len(exprs))
        out: list[SkillResult | VVError] = []
        for k, (tok, expr) in enumerate(zip(tokens, exprs)):
            if k < len(parts):
                status, lines = parts[k]
                one = SkillResult(tok, status, lines=lines,
                                  source=f"{result.source}, batch of {len(exprs)}",
                                  seconds=seconds, exact=result.exact, agent=result.agent)
                self.journal.record("skill_result", token=tok, status=status,
                                    source=one.source, lines=len(lines))
                out.append(one)
                continue
            cut = result.page < result.pages
            self.journal.record("skill_result", token=tok, status="LOST", source=result.source,
                                lines=0)
            out.append(BatchAnswerLost(
                f"call {k + 1} of a batch of {len(exprs)} ran, but its answer "
                + (f"was past the {result.page} pages read" if cut else
                   "could not be told apart in the batch's answer")))
        return out

    # -- the compatibility gate ------------------------------------------
    def _vet_compat(self, expr: str) -> None:
        if not self.cfg.safety.skill_gate:
            return
        if self.gate is None and not self._looked and self.cfg.compat and any(
                n.startswith("ag_") for n in selftest.called_names(expr)):
            self._looked = True
            try:
                self.learn_release()
            except VVError as exc:
                log.info("could not learn the Virtuoso release: %s", exc)
        if self.gate is not None:
            self.gate.vet(expr)

    def learn_release(self, *, timeout_s: float = 30.0) -> str | None:
        """Ask Virtuoso its release and take up the saved record for it.

        A short wait: ag_version_info answers in a second or two, and when
        agent.il is not loaded the call that follows fails anyway.
        """
        result = self.run("ag_version_info()", gated=False, timeout_s=timeout_s)
        self._looked = True
        self.release = selftest.release_from(result.lines)
        self.gate = selftest.gate_for(self.cfg.compat, self.release)
        return self.release

    def forget_release(self) -> None:
        """agent.il is being loaded again, perhaps into another Virtuoso."""
        self.release, self.gate, self._looked = None, None, False
        self.agent_version = None

    def page(self, n: int, *, timeout_s: float = 60.0) -> SkillResult:
        """Fetch page *n* of the result already in Virtuoso's memory."""
        token = self.token()
        call = self.build_call(f"ag_page({int(n)})", token)
        self.link.type_line(call, focus_point=self._input_point())
        # ag_page keeps the token of the original call, so wait on the page
        # marker instead.
        return self._read(None, timeout_s=timeout_s, expect_page=int(n))

    def read_all_pages(self, first: SkillResult, *, limit: int = 20) -> SkillResult:
        """Concatenate every page of a multi-page result."""
        if first.pages <= 1:
            return first
        lines = list(first.lines)
        seconds = first.seconds
        for n in range(2, min(first.pages, limit) + 1):
            nxt = self.page(n)
            lines.extend(nxt.lines)
            seconds += nxt.seconds
        # page is the last page read, so a complete answer does not say there
        # is more to fetch, and one cut at the limit says where it stopped.
        merged = SkillResult(
            token=first.token, status=first.status, page=min(first.pages, limit),
            pages=first.pages, lines=lines, raw=first.raw, source=first.source,
            exact=first.exact, seconds=seconds, agent=first.agent,
        )
        return merged

    # -- reading ----------------------------------------------------------
    def _read(
        self,
        token: str | None,
        *,
        timeout_s: float,
        prefer_pixel: bool = True,
        expect_page: int | None = None,
    ) -> SkillResult:
        wait_for = f"tok={token}" if token else None
        if expect_page is not None:
            wait_for = f"page={expect_page}/"

        if prefer_pixel and self.pixel is not None and self.pixel.ready:
            try:
                read = self.pixel.read_file(
                    self.cfg.remote.out_file,
                    wait_for=wait_for,
                    wait_timeout_s=timeout_s,
                )
                parsed = self._parse(read.text, token, expect_page)
                if parsed is not None:
                    parsed.source = f"pixel({read.bits}b,{read.frames}f)"
                    parsed.exact = True
                    if parsed.agent:
                        self.agent_version = parsed.agent
                    return parsed
                log.warning("pixel read did not carry the expected token; falling back")
            except VVError as exc:
                log.warning("pixel read failed (%s); falling back to OCR", exc)

        return self._read_via_ocr(token, timeout_s=timeout_s, expect_page=expect_page)

    def _read_via_ocr(
        self,
        token: str | None,
        *,
        timeout_s: float,
        expect_page: int | None = None,
    ) -> SkillResult:
        try:
            region = self.cfg.region("output")
        except CalibrationMissing:
            raise CalibrationMissing(
                "no exact channel and no 'output' region to fall back on. "
                "Calibrate the pixel channel, or set_region('output', ...) over "
                "the AGENT_OUT window."
            ) from None

        deadline = time.monotonic() + timeout_s
        last = ""
        while time.monotonic() < deadline:
            self.guard.check_stop()
            image = self.link.capture_stable(region, attempts=3, interval=0.3)
            text = ocr_mod.read(image, self.cfg.ocr).text
            last = text
            parsed = self._parse(text, token, expect_page, lenient=True)
            if parsed is not None:
                parsed.source = "ocr"
                parsed.exact = False
                return parsed
            time.sleep(0.5)
        raise SkillTimeout(
            f"no result for token {token} within {timeout_s:.0f}s. Virtuoso may "
            "still be busy, or a modal dialog may be swallowing input -- take a "
            "full screenshot to look.\nLast text seen in the output window:\n"
            + last[-600:]
        )

    def _parse(
        self,
        text: str,
        token: str | None,
        expect_page: int | None,
        *,
        lenient: bool = False,
    ) -> SkillResult | None:
        match = HEADER_RE.search(text)
        if not match:
            return None
        if token is not None and match.group("tok") != token:
            if not lenient:
                return None
            # OCR sometimes mangles a hex token; accept a close match so a
            # single misread character does not strand the whole call.
            got = match.group("tok")
            if sum(1 for a, b in zip(got, token) if a != b) > 1 or len(got) != len(token):
                return None
        if expect_page is not None and int(match.group("page")) != expect_page:
            return None

        body = text[match.end():]
        end = FOOTER_RE.search(body)
        if end is None and not lenient:
            return None  # frame captured mid-write
        body = body[: end.start()] if end else body
        # As written: the header's line, its count of lines, the footer. An
        # empty line among them is part of the answer (a batch counts them).
        written = body.split("\n")[1:-1] if end and body.startswith("\n") else None
        if not lenient and written is not None and \
                len(written) == int(match.group("lines")):
            lines = written
        else:
            lines = list(body.split("\n"))
            while lines and not lines[0].strip():
                lines.pop(0)
            while lines and not lines[-1].strip():
                lines.pop()
        return SkillResult(
            token=match.group("tok"),
            status=match.group("st"),
            page=int(match.group("page")),
            pages=int(match.group("pages")),
            lines=lines,
            raw=text,
            agent=match.group("v"),
        )


class SkillApi:
    """Typed wrappers that build SKILL expressions safely."""

    def __init__(self, ciw: Ciw, guard: Guard) -> None:
        self.ciw = ciw
        self.guard = guard
        #: Why a transaction cannot commit in one call (transaction.py), once
        #: the loaded agent.il showed it has no ag_txCommit; None to try.
        self.one_trip_missing: str | None = None

    def ping(self) -> SkillResult:
        return self.ciw.run("ag_ping()")

    def list_libs(self, pattern: str | None = None) -> SkillResult:
        if pattern:
            return self.ciw.run(f"ag_listLibs({skill_string(pattern)})")
        return self.ciw.run("ag_listLibs()")

    def list_cells(self, lib: str, pattern: str | None = None) -> SkillResult:
        safe_name(lib, "library")
        args = skill_string(lib)
        if pattern:
            args += f" {skill_string(pattern)}"
        return self.ciw.run(f"ag_listCells({args})")

    def list_views(self, lib: str, cell: str) -> SkillResult:
        safe_name(lib, "library"); safe_name(cell, "cell")
        return self.ciw.run(f"ag_listViews({skill_string(lib)} {skill_string(cell)})")

    def get_schematic(self, lib: str, cell: str, view: str = "schematic") -> SkillResult:
        safe_name(lib, "library"); safe_name(cell, "cell"); safe_name(view, "view")
        return self.ciw.run(
            f"ag_getSch({skill_string(lib)} {skill_string(cell)} {skill_string(view)})",
            timeout_s=120.0,
        )

    def get_instance(self, lib: str, cell: str, inst: str,
                     view: str = "schematic") -> SkillResult:
        for value, what in ((lib, "library"), (cell, "cell"), (inst, "instance"), (view, "view")):
            safe_name(value, what)
        return self.ciw.run(
            f"ag_getInst({skill_string(lib)} {skill_string(cell)} "
            f"{skill_string(inst)} {skill_string(view)})"
        )

    def cat(self, path: str, max_lines: int = 2000) -> SkillResult:
        self.guard.pdk.vet_read(path, what="cat", tool="SKILL ag_cat")
        return self.ciw.run(f"ag_cat({skill_string(path)} {int(max_lines)})", timeout_s=120.0)

    def check(self, lib: str, cell: str, view: str = "schematic") -> SkillResult:
        safe_name(lib, "library"); safe_name(cell, "cell"); safe_name(view, "view")
        return self.ciw.run(
            f"ag_check({skill_string(lib)} {skill_string(cell)} {skill_string(view)})",
            timeout_s=180.0,
        )

    # -- mutating ---------------------------------------------------------
    def set_param(self, lib: str, cell: str, inst: str, param: str, value: str,
                  view: str = "schematic", *, confirm: bool = False,
                  readback: bool = True) -> SkillResult:
        for v, what in ((lib, "library"), (cell, "cell"), (inst, "instance"),
                        (param, "parameter"), (view, "view")):
            safe_name(v, what)
        self.guard.vet_write_lib(lib)
        self.guard.vet_confirm(confirm, f"set_param on {lib}/{cell}/{inst}.{param}")
        result = self.ciw.run(
            f"ag_setParam({skill_string(lib)} {skill_string(cell)} {skill_string(inst)} "
            f"{skill_string(param)} {skill_string(str(value))} {skill_string(view)})",
            timeout_s=180.0,
        )
        result.verification = self._verify_write(
            lib, cell, inst, param, str(value), view, result, readback=readback
        )
        return result

    def _verify_write(
        self,
        lib: str,
        cell: str,
        inst: str,
        param: str,
        value: str,
        view: str,
        result: SkillResult,
        *,
        readback: bool,
    ) -> verify.Verification:
        """Confirm the database really holds what we asked it to hold.

        A write that reports success is not the same as a write that happened:
        a CDF callback can clamp a value, override it, or ignore it. Two
        independent checks are made -- the value ag_setParam saw after its
        callback ran, and a fresh read of the instance -- and the fresh read
        wins, because it goes back to the database rather than trusting the
        same call that did the writing.
        """
        if result.status == "DRYRUN":
            return verify.Verification(
                "skipped", value, "", "dry run",
                "dry run: nothing was written, so there is nothing to verify",
            )
        checks: list[dict] = []
        first = verify.compare(
            value, verify.value_from_setparam(result.lines),
            source="ag_setParam, after the CDF callback ran",
        )
        checks.append(first.as_dict())
        final = first

        if readback and result.ok:
            try:
                fresh = self.get_instance(lib, cell, inst, view)
                second = verify.compare(
                    value, verify.value_from_getinst(fresh.lines, param),
                    source="independent re-read of the instance",
                )
            except VVError as exc:
                second = verify.Verification(
                    "unverified", value, "", "independent re-read",
                    f"the re-read failed: {exc}",
                )
            checks.append(second.as_dict())
            if second.status != "unverified":
                final = second

        return verify.Verification(
            final.status, value, final.readback, final.source, final.detail, checks
        )

    def check_and_save(self, lib: str, cell: str, view: str = "schematic",
                       *, confirm: bool = False) -> SkillResult:
        safe_name(lib, "library"); safe_name(cell, "cell"); safe_name(view, "view")
        self.guard.vet_write_lib(lib)
        self.guard.vet_confirm(confirm, f"check_and_save on {lib}/{cell}")
        return self.ciw.run(
            f"ag_checkAndSave({skill_string(lib)} {skill_string(cell)} {skill_string(view)})",
            timeout_s=180.0,
        )

    def copy_cell(self, src_lib: str, src_cell: str, dst_lib: str,
                  dst_cell: str | None = None, *, confirm: bool = False) -> SkillResult:
        safe_name(src_lib, "library"); safe_name(src_cell, "cell"); safe_name(dst_lib, "library")
        if dst_cell:
            safe_name(dst_cell, "cell")
        self.guard.vet_write_lib(dst_lib)
        self.guard.vet_confirm(confirm, f"copy_cell into {dst_lib}")
        args = f"{skill_string(src_lib)} {skill_string(src_cell)} {skill_string(dst_lib)}"
        if dst_cell:
            args += f" {skill_string(dst_cell)}"
        return self.ciw.run(f"ag_copyCell({args})", timeout_s=180.0)

    def make_bench(self, path: str, lib: str, *, confirm: bool = False) -> SkillResult:
        """Build a testbench schematic from a bench file already on the box."""
        safe_name(lib, "library")
        self.guard.vet_write_lib(lib)
        self.guard.vet_confirm(confirm, f"building a testbench in {lib}")
        return self.ciw.run(f"ag_makeBench({skill_string(path)})", timeout_s=240.0)

    def make_cell(self, path: str, lib: str, *, confirm: bool = False) -> SkillResult:
        """Build a schematic from a manifest's build file already on the box."""
        safe_name(lib, "library")
        self.guard.vet_write_lib(lib)
        self.guard.vet_confirm(confirm, f"creating a schematic in {lib}")
        return self.ciw.run(f"ag_makeCell({skill_string(path)})", timeout_s=300.0)

    def run_ocean(self, script: str, log_file: str | None = None,
                  *, confirm: bool = False) -> SkillResult:
        self.guard.vet_confirm(confirm, "run_ocean")
        args = skill_string(script)
        if log_file:
            args += f" {skill_string(log_file)}"
        return self.ciw.run(f"ag_runOcean({args})")

    # -- hierarchy, layout, symbol ---------------------------------------
    def get_hierarchy(self, lib: str, cell: str, view: str = "schematic",
                      max_depth: int = 6, max_nodes: int = 400) -> SkillResult:
        safe_name(lib, "library"); safe_name(cell, "cell"); safe_name(view, "view")
        return self.ciw.run(
            f"ag_getHier({skill_string(lib)} {skill_string(cell)} "
            f"{skill_string(view)} {int(max_depth)} {int(max_nodes)})",
            timeout_s=240.0,
        )

    def get_layout(self, lib: str, cell: str, view: str = "layout") -> SkillResult:
        safe_name(lib, "library"); safe_name(cell, "cell"); safe_name(view, "view")
        return self.ciw.run(
            f"ag_getLayout({skill_string(lib)} {skill_string(cell)} "
            f"{skill_string(view)})",
            timeout_s=240.0,
        )

    def get_symbol(self, lib: str, cell: str, view: str = "symbol") -> SkillResult:
        safe_name(lib, "library"); safe_name(cell, "cell"); safe_name(view, "view")
        return self.ciw.run(
            f"ag_getSymbol({skill_string(lib)} {skill_string(cell)} "
            f"{skill_string(view)})"
        )

    def get_properties(self, lib: str, cell: str,
                       view: str = "schematic") -> SkillResult:
        safe_name(lib, "library"); safe_name(cell, "cell"); safe_name(view, "view")
        return self.ciw.run(
            f"ag_getProps({skill_string(lib)} {skill_string(cell)} "
            f"{skill_string(view)})"
        )

    def version_info(self) -> SkillResult:
        return self.ciw.run("ag_version_info()")
