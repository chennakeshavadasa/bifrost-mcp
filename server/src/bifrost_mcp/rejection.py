"""PSRR and CMRR: one bench, driven three ways, in one script.

Every AC magnitude and phase of a planned bench is a design variable, so the
same bench can be driven differentially (as planned), in common mode (every
AC input at 1 V and 0 degrees), or from one supply at a time (every input
off, that supply at 1 V). Each drive is one run; the gain of each is read at
one frequency, and the rejection ratios are the differences in dB:

    CMRR = A_dm - A_cm,   PSRR(supply) = A_dm - A_supply      (all in dB)

The drive of each run is written into its row, so the table can be judged
again later without the session that wrote it.
"""

from __future__ import annotations

import math

from .ocean import Measure, OceanError, Run, SimTable, _wave, fmt
from .testbench import Bench


def rejection_runs(bench: Bench, label: str, *, temp: float | None = None,
                   model_files: list[tuple[str, str]] | None = None) -> list[Run]:
    """The differential, common-mode and per-supply runs for one bench."""
    if bench.ac_drive <= 0 or not bench.input_ac:
        raise OceanError("the bench has no AC input; give an input an 'ac' "
                         "amplitude in plan_testbench first")
    base = bench.fixed_variables
    supplies = bench.supply_variables
    files = list(model_files or [])

    def run(suffix: str, mode: str, drive: float, fixed: dict) -> Run:
        return Run(f"{label}_{suffix}", temp=temp, model_files=files,
                   desvars=supplies, fixed=fixed,
                   tags={"mode": mode, "drive": f"{drive:.6g}"})

    runs = [run("dm", "dm", bench.ac_drive, dict(base))]
    if len(bench.input_ac) >= 2:
        cm = dict(base)
        for mag, phase in bench.input_ac.values():
            cm[mag], cm[phase] = 1.0, 0.0
        runs.append(run("cm", "cm", 1.0, cm))
    for inst, var in bench.supply_ac.items():
        drive = dict(base)
        for mag, _ in bench.input_ac.values():
            drive[mag] = 0.0
        drive[var] = 1.0
        runs.append(run(f"sup_{inst}", f"supply_{inst}", 1.0, drive))
    return runs


def gain_measure(net: str, ref: str | None, freq: float) -> Measure:
    """The raw gain in dB at one frequency; the drive is divided out later."""
    if isinstance(freq, bool) or not isinstance(freq, (int, float)) or freq <= 0:
        raise OceanError("freq must be a positive frequency in Hz")
    wave = _wave("VF", net, ref)
    return Measure("gain_db_raw", f"value(dB20({wave}) {fmt(float(freq))})",
                   needs="ac")


def summarise(table: SimTable, spec: dict | None = None) -> dict:
    """CMRR and PSRR from a rejection table, with the gain behind each."""
    gains: dict[str, float] = {}
    problems = list(table.problems)
    for row in table.rows:
        mode = row.extra.get("mode")
        if not mode:
            continue
        raw = row.metrics.get("gain_db_raw")
        drive = float(row.extra.get("drive", "1"))
        if not row.ok or raw is None:
            problems.append(f"{row.run} ({mode}) gave no gain")
            continue
        gains[mode] = raw - 20 * math.log10(drive)
    out: dict = {"gains_db": gains, "problems": problems}
    dm = gains.get("dm")
    if dm is None:
        out["headline"] = "no differential gain, so no rejection ratio"
        out["pass"] = False
        return out
    if "cm" in gains:
        out["cmrr_db"] = dm - gains["cm"]
    psrr = {mode[len("supply_"):]: dm - g for mode, g in gains.items()
            if mode.startswith("supply_")}
    if psrr:
        out["psrr_db"] = psrr
        worst = min(psrr, key=psrr.get)
        out["worst_psrr"] = {"supply": worst, "psrr_db": psrr[worst]}
    if spec:
        failed, missing = [], []
        for metric, limits in spec.items():
            if metric == "cmrr_db":
                value = out.get("cmrr_db")
            elif metric == "psrr_db":
                value = out.get("worst_psrr", {}).get("psrr_db")
            else:
                raise OceanError(f"the rejection spec takes cmrr_db and psrr_db, "
                                 f"not {metric!r}")
            if value is None:
                missing.append(metric)
            elif ((limits.get("min") is not None and value < limits["min"])
                  or (limits.get("max") is not None and value > limits["max"])):
                failed.append(metric)
        out["failed"], out["missing"] = failed, missing
        out["pass"] = not failed and not missing and not problems
    parts = []
    if "cmrr_db" in out:
        parts.append(f"CMRR {out['cmrr_db']:.1f} dB")
    if psrr:
        parts.append(f"worst PSRR {out['worst_psrr']['psrr_db']:.1f} dB "
                     f"({out['worst_psrr']['supply']})")
    out["headline"] = ", ".join(parts) or "only the differential gain was measured"
    return out

