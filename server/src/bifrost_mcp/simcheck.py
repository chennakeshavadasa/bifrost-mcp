"""The monitor: is the run alive, did it converge, did it settle?

Three questions asked of every simulation before anyone looks at a number,
because a result read off a run that did not converge is worse than no result
-- it is a plausible number that will be defended in a review.

All of it comes from the log, which is text, so it reads back exactly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import licenses
from .review import Finding

#: How a run announces it got to the end. AG_OCEAN_DONE is written by
#: ag_runOcean; the others are what Spectre and OCEAN say for themselves.
DONE_MARKERS = (
    "AG_OCEAN_DONE", "Simulation complete", "simulation completed",
    "Aggregate audit", "ocean> exit", "Total time required",
)

#: Patterns worth stopping for, with what they mean.
TROUBLE = (
    (r"no convergence|failed to converge|convergence failure|"
     r"did not converge", "convergence",
     "The solver gave up. Any numbers after this point are meaningless."),
    (r"singular matrix|matrix is singular", "singular",
     "Usually a floating node, a missing supply or a DC path to nowhere."),
    (r"\bfatal\b|\bFATAL\b", "fatal", "The simulator stopped."),
    (r"license.*(denied|unavailable|checkout failed)", "license",
     "No licence was available, so nothing ran."),
    (r"cannot find (model|include)|could not open .*\.scs|"
     r"model file .* not found", "model_file",
     "A model or include file was not found, so the devices are not what the "
     "schematic says."),
    (r"\bno such (net|node|instance)\b|is not a valid net", "missing_net",
     "The testbench refers to something the netlist does not have, often after "
     "a rename."),
    (r"time step too small|minimum time step", "timestep",
     "The transient could not advance. Often a hard nonlinearity or a missing "
     "parasitic."),
)

#: Milder things worth mentioning once.
NOTICES = (
    (r"\bwarning\b.*float|floating node", "floating_node",
     "A floating node was reported."),
    (r"operating point.*not.*(found|converged)", "op_point",
     "The DC operating point did not solve cleanly, so AC and noise results "
     "stand on nothing."),
    (r"reltol|vabstol|iabstol", "tolerances",
     "Tolerances were mentioned; check they were not loosened to force "
     "convergence."),
)

#: A non-capturing group, so findall returns the whole line rather than
#: just the word that matched -- the line is the part worth reading.
ERROR_LINE = re.compile(r"^[ \t]*(?:error|fatal)\b.*$",
                        re.IGNORECASE | re.MULTILINE)


@dataclass
class RunHealth:
    finished: bool = False
    waiting_for_licence: bool = False
    exit_marker: str = ""
    errors: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    lines: int = 0

    @property
    def usable(self) -> bool:
        """True when the numbers from this run can be believed."""
        return self.finished and not any(
            f.severity == "high" for f in self.findings
        )

    def as_dict(self) -> dict:
        return {
            "finished": self.finished,
            "usable": self.usable,
            "waiting_for_licence": self.waiting_for_licence,
            "exit_marker": self.exit_marker,
            "log_lines": self.lines,
            "findings": [f.as_dict() for f in self.findings],
            "error_lines": self.errors[:10],
            "verdict": self.verdict,
        }

    @property
    def verdict(self) -> str:
        if self.waiting_for_licence and not self.finished:
            return (
                "queued for a licence. It has not started computing, which is "
                "why there is no output -- this is not a hung run and not a "
                "slow machine. Do not kill it, and do not start another: a "
                "retry takes a second place in the queue behind the first and "
                "makes the wait longer for everyone. license_status says who "
                "is holding the tokens."
            )
        if not self.finished:
            # sim_unfinished is inserted for every unfinished log, so it
            # cannot be the evidence that a run has stopped -- that would be
            # circular. Look for a high finding that says something else.
            stoppers = [f for f in self.findings
                        if f.severity == "high" and f.kind != "sim_unfinished"]
            if stoppers:
                # Unfinished *and* already reporting a stopper is not "still
                # running". Waiting for it to finish is waiting for something
                # that is not coming.
                return (
                    "it stopped without reaching the end, and the log already "
                    f"says why: {stoppers[0].detail} Do not wait for this run "
                    "and do not read results from it."
                )
            return (
                "still running, or it stopped without reaching the end. Do not "
                "read results yet."
            )
        if not self.usable:
            return (
                "the run finished but something went wrong with it. Treat every "
                "number from it as unreliable until the finding below is "
                "explained."
            )
        return "finished cleanly; results can be read"


def check_log(text: str) -> RunHealth:
    """Read a simulator log and say whether its results can be trusted."""
    health = RunHealth(lines=len(text.splitlines()))
    lowered = text.lower()

    for marker in DONE_MARKERS:
        if marker.lower() in lowered:
            health.finished = True
            health.exit_marker = marker
            break

    # A log can hold both: a checkout that waited and then gave up. Only call
    # it queued when it waited and was not refused, or an agent will sit
    # patiently in front of a run that already failed.
    if licenses.waiting_for_licence(text) and not licenses.denied_a_licence(text):
        health.waiting_for_licence = True

    seen: set[str] = set()
    for pattern, kind, detail in TROUBLE:
        match = re.search(pattern, lowered)
        if not match or kind in seen:
            continue
        seen.add(kind)
        health.findings.append(Finding(
            "high", f"sim_{kind}",
            f"the log reports a {kind.replace('_', ' ')} problem",
            detail=detail,
            suggestion="Read the log around that line before using any result.",
        ))
    for pattern, kind, detail in NOTICES:
        if re.search(pattern, lowered) and kind not in seen:
            seen.add(kind)
            health.findings.append(Finding(
                "low", f"sim_{kind}", f"the log mentions {kind.replace('_', ' ')}",
                detail=detail,
            ))

    if not health.finished:
        if health.waiting_for_licence:
            detail = ("The run is queued for a licence and has not started "
                      "computing, so there is nothing to read yet. This is "
                      "not a hung run.")
            suggestion = ("Wait, and check license_status to see who holds "
                          "the tokens. Do not start another run: it queues "
                          "behind this one.")
        else:
            detail = ("Either the run is still going or it died. Results read "
                      "now would be from a partial run.")
            suggestion = (f"Poll the log again; it ends with one of: "
                          f"{', '.join(DONE_MARKERS[:3])}.")
        health.findings.insert(0, Finding(
            "high", "sim_unfinished",
            "the log has no completion marker",
            detail=detail, suggestion=suggestion,
        ))

    health.errors = [line.strip() for line in ERROR_LINE.findall(text)][:20]
    return health


def settled(values: list[float], *, tail: float = 0.1,
            tolerance: float = 1e-3) -> tuple[bool, str]:
    """Did a transient settle, judged on the last *tail* of its points?

    Reads the final stretch of a waveform and asks whether it is still moving.
    A result taken before settling is the other classic way to publish a
    confident wrong number.
    """
    if len(values) < 10:
        return False, "too few points to judge settling"
    count = max(3, int(len(values) * tail))
    window = values[-count:]
    span = max(window) - min(window)
    reference = max(abs(max(window)), abs(min(window)), 1e-18)
    relative = span / reference
    if relative <= tolerance:
        return True, (
            f"the last {count} points vary by {relative:.2e} of their value, "
            "which is settled"
        )
    return False, (
        f"the last {count} points still vary by {relative:.2e} of their value. "
        "Either extend the transient or read later; a measurement taken now is "
        "of a circuit that is still moving."
    )
