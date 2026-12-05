"""OCEAN scripts that write a results table we control, and the reader for it.

PSF is the simulator's format and its layout drifts between versions; reading
it over a VNC link is slow and the parser is a liability. So the scripts
generated here do the measuring inside OCEAN, where the calculator functions
already exist, and write one line per run in a plain format of our own:

    AGRES v=1 bench=agent_scratch/ota_tb
    ROW run=nominal status=ok dc_gain_db=52.1 ugbw_hz=1.2e+08 ...
    AGEND rows=1

That table comes back through the exact pixel channel in a few hundred bytes,
whatever the size of the waveforms behind it. The same generator serves a
single confirming run (H2) and a loop over PVT corners (see corners.py).

Every measurement is wrapped so that one failing expression writes ``nan``
for that metric instead of losing the row, and every run is wrapped so that
one non-converging corner writes ``status=error`` instead of stopping the
loop. A missing AGEND line means the script itself died partway.

The OCEAN calculator functions used here (value, cross, phaseMargin,
gainMargin, bandwidth, clip, ymax, ymin, average, IDC) are long-standing,
but like everything SKILL in this project they are unproven on real
Virtuoso until docs/manual-test-checklist.md has been worked through.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

#: Measurement names become keys in the table and identifiers in OCEAN.
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
#: Net and instance names in a bench. Bus bits and globals allowed.
NET_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_<>:!]*$")


class OceanError(ValueError):
    """A script request that cannot be turned into a correct OCEAN script."""


#: A measurement needs calculator functions, nothing else. These reach the
#: shell, the filesystem or the evaluator, so a custom expression naming one
#: is refused before it can be typed onto the box.
FORBIDDEN_IN_EXPR = (
    "system", "sh", "shell", "csh", "ipcBeginProcess", "ipcSkillProcess",
    "deleteFile", "deleteDir", "renameFile", "outfile", "load", "loadi",
    "evalstring", "eval", "errsetstring", "hiQuit", "exit",
)


def _vet_expr(expr: str) -> str:
    from .skillcheck import DESTRUCTIVE

    for name in (*FORBIDDEN_IN_EXPR, *DESTRUCTIVE):
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}\s*\(", expr):
            raise OceanError(
                f"a measurement expression may not call {name}(); it is "
                "evaluated on the EDA box and should only measure")
    if "\n" in expr:
        raise OceanError("a measurement expression must be one line")
    return expr


def fmt(value: float) -> str:
    """A number as Spectre and OCEAN read it, the way a designer writes it.

    Mega is written in exponent form on purpose: a bare M is milli to Spectre
    and mega to some CDF forms.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OceanError(f"{value!r} is not a number")
    if not math.isfinite(value):
        raise OceanError(f"{value!r} is not a finite number")
    if value == 0:
        return "0"
    magnitude = abs(value)
    if 1e-3 <= magnitude < 1e4:
        return f"{value:.6g}"
    if magnitude < 1e-3:
        for scale, suffix in ((1e-6, "u"), (1e-9, "n"), (1e-12, "p"), (1e-15, "f")):
            if magnitude >= scale * (1 - 1e-12):
                return f"{value / scale:.6g}{suffix}"
        return f"{value:.6g}"
    if magnitude < 1e6:
        return f"{value / 1e3:.6g}k"
    return f"{value:.6g}"


def _q(text: str) -> str:
    """A SKILL string literal."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _wave(kind: str, net: str, ref: str | None = None) -> str:
    """VF/VT of a net, or of a difference between two nets."""
    for name in (net, ref):
        if name is not None and not NET_RE.match(name):
            raise OceanError(f"{name!r} is not a plain net name")
    one = f"{kind}({_q('/' + net)})"
    return f"({one} - {kind}({_q('/' + ref)}))" if ref else one


# -- measurements -------------------------------------------------------------
#: Built-in metrics: what each needs, and the OCEAN that measures it. The
#: metric names match the ones measure_ac and check_spec already use.
BUILTIN = {
    "dc_gain_db": "ac",
    "ugbw_hz": "ac",
    "phase_margin_deg": "ac",
    "gain_margin_db": "ac",
    "bandwidth_3db_hz": "ac",
    "final_value_v": "tran",
    "supply_current_a": "dc",
    "slew_rate_v_per_s": "tran",
    "settling_time_s": "tran",
    "overshoot_pct": "tran",
    "thd_pct": "tran",
    "noise_out_vrms": "noise",
    "noise_in_v_per_rthz": "noise",
}


@dataclass
class Measure:
    """One number to take from each run."""

    name: str
    expr: str
    needs: str = ""
    #: For a settling read: the companion measure that holds the span over
    #: the settling window, and the tolerance the span is judged against.
    settle_span: str = ""
    settle_tol: float = 0.0

    def as_dict(self) -> dict:
        out = {"name": self.name, "expr": self.expr}
        if self.needs:
            out["needs"] = self.needs
        if self.settle_span:
            out["settle_tolerance"] = self.settle_tol
        return out


def build_measures(requests: list[dict], analyses: dict, *,
                   ac_drive: float = 1.0) -> list[Measure]:
    """Turn measurement requests into OCEAN expressions.

    A request is either a built-in, {"metric": "ugbw_hz", "net": "out",
    "ref": "outn"}, or the designer's own, {"name": "x", "expr": "<OCEAN>"}.
    ``ac_drive`` is the total AC amplitude on the inputs; gains are divided
    by it so that a bench driven with anything other than 1 V still reads
    true.
    """
    out: list[Measure] = []
    seen: set[str] = set()
    ac = analyses.get("ac") or {}
    tran = analyses.get("tran") or {}
    for raw in requests:
        req = dict(raw)
        if "expr" in req:
            name = str(req.get("name", ""))
            if not NAME_RE.match(name):
                raise OceanError(f"custom measure needs a plain name, got {name!r}")
            out.append(Measure(name, _vet_expr(str(req["expr"])),
                               needs=str(req.get("needs", ""))))
            seen.add(name)
            continue
        metric = str(req.get("metric", ""))
        if metric not in BUILTIN:
            raise OceanError(
                f"unknown metric {metric!r}; built-ins are {sorted(BUILTIN)}, or "
                "give {'name': ..., 'expr': '<OCEAN expression>'}")
        needs = BUILTIN[metric]
        if needs not in analyses:
            raise OceanError(f"{metric} needs a {needs} analysis, and none was requested")
        name = str(req.get("name", metric))
        if not NAME_RE.match(name):
            raise OceanError(f"{name!r} is not a plain measure name")

        if metric == "supply_current_a":
            source = str(req.get("source", ""))
            if not NET_RE.match(source):
                raise OceanError("supply_current_a needs the supply source's "
                                 "instance name, e.g. {'source': 'VS_VDD'}")
            out.append(Measure(name, f"abs(IDC({_q('/' + source + '/PLUS')}))",
                               needs="dc"))
        elif metric in ("slew_rate_v_per_s", "settling_time_s", "overshoot_pct",
                        "thd_pct"):
            out.append(_transient_measure(name, metric, req, tran))
        elif metric == "noise_out_vrms":
            f1, f2 = _pair(req, "band", metric, "Hz")
            out.append(Measure(name, f"sqrt(integ(VN2() {fmt(f1)} {fmt(f2)}))",
                               needs="noise"))
        elif metric == "noise_in_v_per_rthz":
            if "ac" not in analyses:
                raise OceanError("noise_in_v_per_rthz divides the output noise by "
                                 "the AC gain, so it needs an ac analysis too")
            if ac_drive <= 0:
                raise OceanError("noise_in_v_per_rthz needs AC drive on an input")
            freq = req.get("freq")
            if isinstance(freq, bool) or not isinstance(freq, (int, float)) or freq <= 0:
                raise OceanError("noise_in_v_per_rthz needs 'freq', the spot "
                                 "frequency in Hz, from the spec")
            wave = _wave("VF", req.get("net", ""), req.get("ref"))
            gain = f"mag({wave} / {fmt(ac_drive)})" if ac_drive != 1 else f"mag({wave})"
            out.append(Measure(name, f"(value(VN() {fmt(freq)}) / "
                                     f"value({gain} {fmt(freq)}))", needs="noise"))
        elif metric == "final_value_v":
            stop = tran.get("stop")
            if not isinstance(stop, (int, float)) or stop <= 0:
                raise OceanError("final_value_v needs tran with a positive 'stop'")
            window = float(req.get("window", 0.1))
            if not 0 < window < 1:
                raise OceanError("window is the fraction of the run to judge "
                                 "settling over, between 0 and 1")
            t0 = fmt(stop * (1 - window))
            wave = f"clip({_wave('VT', req.get('net', ''), req.get('ref'))} {t0} {fmt(stop)})"
            span = f"{name}__span"
            out.append(Measure(span, f"(ymax({wave}) - ymin({wave}))", needs="tran"))
            out.append(Measure(name, f"average({wave})", needs="tran",
                               settle_span=span,
                               settle_tol=float(req.get("tolerance", DEFAULT_SETTLE_TOL))))
        else:
            wave = _wave("VF", req.get("net", ""), req.get("ref"))
            if ac_drive <= 0:
                raise OceanError(f"{metric} needs AC drive on an input, and no "
                                 "input in the bench has an 'ac' amplitude")
            if ac_drive != 1:
                wave = f"({wave} / {fmt(ac_drive)})"
            start = ac.get("start", 1)
            expr = {
                "dc_gain_db": f"value(dB20({wave}) {fmt(float(start))})",
                "ugbw_hz": f'cross(dB20({wave}) 0 1 "falling")',
                "phase_margin_deg": f"phaseMargin({wave})",
                "gain_margin_db": f"gainMargin({wave})",
                "bandwidth_3db_hz": f'bandwidth({wave} 3 "low")',
            }[metric]
            out.append(Measure(name, expr, needs="ac"))
        if name in seen:
            raise OceanError(f"measure {name!r} is requested twice")
        seen.add(name)
    if not out:
        raise OceanError("ask for at least one measurement")
    return out


def _pair(req: dict, key: str, metric: str, unit: str) -> tuple[float, float]:
    value = req.get(key)
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                       for v in value)):
        raise OceanError(f"{metric} needs '{key}': [start, stop] in {unit}, from "
                         "the spec; it is not guessed")
    lo, hi = float(value[0]), float(value[1])
    if not 0 <= lo < hi:
        raise OceanError(f"{metric}: {key} must be increasing and not negative")
    return lo, hi


def _transient_measure(name: str, metric: str, req: dict, tran: dict) -> Measure:
    """Slew, settling, overshoot and THD over a window of the transient."""
    stop = tran.get("stop")
    if not isinstance(stop, (int, float)) or stop <= 0:
        raise OceanError(f"{metric} needs tran with a positive 'stop'")
    t1, t2 = _pair(req, "window", metric, "s")
    if t2 > stop * (1 + 1e-9):
        raise OceanError(f"{metric}: the window ends after the transient stops "
                         f"({fmt(stop)} s)")
    wave = _wave("VT", req.get("net", ""), req.get("ref"))
    a, b = fmt(t1), fmt(t2)
    if metric == "slew_rate_v_per_s":
        low, high = req.get("levels", [10, 90])
        if not 0 < float(low) < float(high) < 100:
            raise OceanError("levels are percentages of the step, e.g. [10, 90]")
        # Values at the window's ends set the step; the slope is taken
        # between the two levels, and either edge direction reads positive.
        return Measure(name, f"abs(slewRate({wave} {a} t {b} t "
                             f"{fmt(float(low))} {fmt(float(high))}))", needs="tran")
    if metric == "settling_time_s":
        pct = req.get("percent")
        if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not 0 < pct < 50:
            raise OceanError("settling_time_s needs 'percent', the settling band "
                             "from the spec, e.g. 0.1 for 0.1 %")
        return Measure(name, f"settlingTime({wave} {a} t {b} t {fmt(float(pct))})",
                       needs="tran")
    if metric == "overshoot_pct":
        return Measure(name, f"overshoot({wave} {a} t {b} t)", needs="tran")
    # thd_pct
    fund = req.get("fundamental")
    if isinstance(fund, bool) or not isinstance(fund, (int, float)) or fund <= 0:
        raise OceanError("thd_pct needs 'fundamental', the input sine frequency")
    periods = (t2 - t1) * fund
    if abs(periods - round(periods)) > 1e-6 * max(1.0, periods) or round(periods) < 1:
        raise OceanError(
            f"thd_pct: the window holds {periods:.6g} periods of the fundamental. "
            "Make it a whole number, or the FFT leaks and the THD reads worse "
            "than the circuit is")
    points = int(req.get("points", 4096))
    if points < 64 or points & (points - 1):
        raise OceanError("points must be a power of two, 64 or more")
    return Measure(name, f"thd({wave} {a} {b} {points} {fmt(float(fund))})",
                   needs="tran")


# -- runs and scripts ---------------------------------------------------------
@dataclass
class Run:
    """One simulation: a label, and what differs from the bench as drawn."""

    label: str
    temp: float | None = None
    model_files: list[tuple[str, str]] = field(default_factory=list)
    desvars: dict[str, float] = field(default_factory=dict)
    #: Written into the run's ROW so the table says which corner it was.
    tags: dict[str, str] = field(default_factory=dict)
    #: Design variables every run must set but that do not describe the run
    #: (a bench's AC magnitudes, say): set, but not written into the ROW.
    fixed: dict[str, float] = field(default_factory=dict)

    def tag_text(self) -> str:
        tags = dict(self.tags)
        if self.temp is not None:
            tags.setdefault("temp", f"{float(self.temp):.6g}")
        # Plain numbers, not engineering suffixes: the reader parses them back.
        for var, value in self.desvars.items():
            tags.setdefault(var, f"{float(value):.6g}")
        for key, value in tags.items():
            if not NAME_RE.match(key) or not re.match(r"^[A-Za-z0-9_.+-]+$", value):
                raise OceanError(f"tag {key}={value} must be two plain words")
        return " ".join(f"{k}={v}" for k, v in tags.items())


def _analysis(name: str, opts: dict) -> str:
    if not NAME_RE.match(name):
        raise OceanError(f"{name!r} is not an analysis name")
    parts = [f"analysis( '{name}"]
    for key, value in opts.items():
        if not NAME_RE.match(str(key)):
            raise OceanError(f"{key!r} is not an option name")
        if isinstance(value, bool):
            text = "t" if value else "nil"
        elif isinstance(value, (int, float)):
            text = fmt(value)
        else:
            text = _q(str(value))
        parts.append(f"?{key} {text}")
    return " ".join(parts) + " )"


def _model_files(files: list[tuple[str, str]]) -> str:
    entries = " ".join(f"list({_q(path)} {_q(section)})" for path, section in files)
    return f"modelFile( {entries} )"


def _header_extra(measures: list[Measure], supplies: dict[str, str] | None,
                  tags: list[str]) -> str:
    parts = []
    settle = ",".join(f"{m.name}:{m.settle_tol:g}" for m in measures if m.settle_span)
    if settle:
        parts.append(f" settle={settle}")
    if supplies:
        parts.append(" supplies=" + ",".join(f"{k}:{v}" for k, v in supplies.items()))
    if tags:
        parts.append(" tags=" + ",".join(tags))
    return "".join(parts)


def render_script(*, lib: str, cell: str, runs: list[Run], analyses: dict,
                  measures: list[Measure], results_dir: str, table_path: str,
                  saves: list[str] | None = None, title: str = "",
                  supplies: dict[str, str] | None = None) -> str:
    """The whole OCEAN script: set up once, then measure every run in turn.

    The table's header line carries what the reader needs to interpret it --
    the settling tolerances, the supply behind each supply-current measure
    (a design variable or a voltage), and which ROW fields describe the run
    rather than measure it -- so a table read later is judged the same way.
    """
    tag_names: list[str] = []
    for run in runs:
        for key in run.tag_text().split():
            name = key.split("=", 1)[0]
            if name not in tag_names:
                tag_names.append(name)
    if not runs:
        raise OceanError("at least one run is needed")
    labels = [r.label for r in runs]
    if len(set(labels)) != len(labels):
        raise OceanError("run labels must be unique")
    for label in labels:
        if not re.match(r"^[A-Za-z0-9_.+-]+$", label):
            raise OceanError(f"run label {label!r} must be one plain word")
    if not analyses:
        raise OceanError("request at least one analysis")

    lines = [
        f"; Generated by bifrost-mcp{': ' + title if title else ''}.",
        "; Writes one ROW per run to the results table; read it with read_sim_table.",
        "",
        "simulator( 'spectre )",
        f"design( {_q(lib)} {_q(cell)} \"schematic\" )",
        f"resultsDir( {_q(results_dir)} )",
    ]
    for name, opts in analyses.items():
        lines.append(_analysis(name, dict(opts or {})))
    for path in saves or []:
        if not re.match(r"^/[A-Za-z0-9_/<>:!]+$", path):
            raise OceanError(f"{path!r} is not a plain terminal path")
        lines.append(f"save( 'i {_q(path)} )")

    lines += [
        "",
        "agMeasures = list(",
        *[f"  list({_q(m.name)} {_q(m.expr)})" for m in measures],
        ")",
        "",
        ";; Each expression is a string, evaluated here, so that any OCEAN form",
        ";; works and one that raises costs only its own value.",
        "procedure( agMeasure(name expr)",
        "  let( (v)",
        "    v = errset(evalstring(expr) nil)",
        "    if( and(v car(v) numberp(car(v))) then",
        '        sprintf(nil " %s=%.6g" name car(v))',
        "      else",
        '        sprintf(nil " %s=nan" name))))',
        "",
        "procedure( agRun(port label tags)",
        "  let( (ok line)",
        "    ok = errset(run() nil)",
        '    line = sprintf(nil "ROW run=%s %s" label tags)',
        "    if( or(null(ok) null(car(ok))) then",
        '        line = strcat(line " status=error")',
        "      else",
        "        progn(",
        '          line = strcat(line " status=ok")',
        "          foreach( m agMeasures",
        "            line = strcat(line agMeasure(car(m) cadr(m))))))",
        '    fprintf(port "%s\\n" line)',
        "    t))",
        "",
        f"agTable = simplifyFilename( {_q(table_path)} )",
        f"errset( createDir( simplifyFilename( {_q(table_path.rsplit('/', 1)[0] or '/')} ) ) nil )",
        "agPort = outfile( agTable \"w\" )",
        "unless( agPort error( \"cannot write the results table %s\" agTable ) )",
        (f'fprintf( agPort "AGRES v=1 bench=%s%s\\n" {_q(lib + "/" + cell)} '
         f'{_q(_header_extra(measures, supplies, tag_names))} )'),
    ]
    for run in runs:
        lines.append("")
        lines.append(f"; run {run.label}")
        if run.model_files:
            lines.append(_model_files(run.model_files))
        if run.temp is not None:
            lines.append(f"temp( {fmt(float(run.temp))} )")
        for var, value in {**run.fixed, **run.desvars}.items():
            if not NAME_RE.match(var):
                raise OceanError(f"{var!r} is not a design variable name")
            lines.append(f"desVar( {_q(var)} {fmt(float(value))} )")
        lines.append(f"agRun( agPort {_q(run.label)} {_q(run.tag_text())} )")
    lines += [
        "",
        f'fprintf( agPort "AGEND rows=%d\\n" {len(runs)} )',
        "close( agPort )",
        'printf( "AG_OCEAN_DONE\\n" )',
        "",
    ]
    return "\n".join(lines)


# -- reading the table back ---------------------------------------------------
@dataclass
class SimRow:
    run: str
    status: str
    metrics: dict[str, float | None] = field(default_factory=dict)
    failed: list[str] = field(default_factory=list)
    unsettled: dict[str, str] = field(default_factory=dict)
    extra: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def as_dict(self) -> dict:
        out = {"run": self.run, "status": self.status, "metrics": self.metrics}
        if self.failed:
            out["failed_measures"] = self.failed
        if self.unsettled:
            out["unsettled"] = self.unsettled
        if self.extra:
            out.update(self.extra)
        return out


@dataclass
class SimTable:
    bench: str = ""
    rows: list[SimRow] = field(default_factory=list)
    complete: bool = False
    expected_rows: int | None = None
    #: Supply-current measure -> the variable (or voltage) behind it.
    supplies: dict[str, str] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    #: "runs" for nominal and PVT tables, "mc" for Monte Carlo.
    kind: str = "runs"
    #: Monte Carlo: the variation and the iterations asked for.
    meta: dict[str, str] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)


DEFAULT_SETTLE_TOL = 1e-3


def _add_power(row: SimRow, supplies: dict[str, str]) -> None:
    """power_w from each supply's current and that run's own supply voltage."""
    if not supplies or not row.ok:
        return
    total = 0.0
    for current, source in supplies.items():
        amps = row.metrics.get(current)
        volts = _number(row.extra.get(source, source))
        if amps is None or volts is None:
            return
        total += amps * volts
    row.metrics["power_w"] = total


def _pairs(text: str) -> list[tuple[str, float]]:
    out = []
    for item in text.split(","):
        name, _, value = item.partition(":")
        number = _number(value)
        if name and number is not None:
            out.append((name, number))
    return out


def _number(text: str) -> float | None:
    if text.lower() in ("nan", "nil", "inf", "-inf", ""):
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def parse_table(text: str, measures: list[Measure] | None = None,
                *, settle_tol: dict[str, float] | None = None) -> SimTable:
    """Parse a results table. Settling reads are withheld unless settled.

    ``measures`` (or ``settle_tol``, {metric: tolerance}) says which metrics
    are settling reads; for those, ``<metric>__span`` is the movement over
    the settling window and the value is kept only if the span is within
    tolerance of it. A value read off a circuit that is still moving is the
    other classic way to publish a confident wrong number.
    """
    table = SimTable()
    tolerances = dict(settle_tol or {})
    for m in measures or []:
        if m.settle_span:
            tolerances[m.name] = m.settle_tol
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("AGRES"):
            fields = dict(re.findall(r"(\w+)=(\S+)", line))
            table.bench = fields.get("bench", "")
            for name, tol in _pairs(fields.get("settle", "")):
                tolerances.setdefault(name, tol)
            table.supplies = dict(item.split(":", 1) for item in
                                  fields.get("supplies", "").split(",") if ":" in item)
            table.tags = [t for t in fields.get("tags", "").split(",") if t]
            table.kind = fields.get("kind", "runs")
            table.meta = {k: fields[k] for k in ("variation", "iterations", "start")
                          if k in fields}
        elif line.startswith("AGEND"):
            table.complete = True
            match = re.search(r"rows=(\d+)", line)
            if match:
                table.expected_rows = int(match.group(1))
        elif line.startswith("ROW"):
            fields = dict(re.findall(r"(\w+)=(\S+)", line))
            row = SimRow(run=fields.pop("run", "?"), status=fields.pop("status", "?"))
            for key in ("process", "temp", "iteration", *table.tags):
                if key in fields:
                    row.extra[key] = fields.pop(key)
            for key, value in fields.items():
                number = _number(value)
                row.metrics[key] = number
                if number is None and row.ok and not key.endswith("__span"):
                    row.failed.append(key)
            # A span with no stated tolerance is still judged, never ignored.
            for key in list(row.metrics):
                if key.endswith("__span"):
                    tolerances.setdefault(key[:-len("__span")], DEFAULT_SETTLE_TOL)
            for metric, tol in tolerances.items():
                if metric not in row.metrics and f"{metric}__span" not in row.metrics:
                    continue
                span = row.metrics.pop(f"{metric}__span", None)
                value = row.metrics.get(metric)
                if value is None:
                    continue
                if span is None:
                    row.unsettled[metric] = "no settling span was recorded"
                    row.metrics[metric] = None
                    continue
                limit = max(tol * abs(value), 1e-12)
                if span > limit:
                    row.unsettled[metric] = (
                        f"still moving by {span:.3g} over the settling window, "
                        f"more than {tol:g} of its value; withheld. Extend the "
                        "transient or read later")
                    row.metrics[metric] = None
            _add_power(row, table.supplies)
            table.rows.append(row)
    if not table.complete:
        table.problems.append(
            "the table has no AGEND line: the script stopped partway, so rows "
            "may be missing. Check the log with check_sim_log")
    elif table.expected_rows is not None and table.expected_rows != len(table.rows):
        table.problems.append(
            f"AGEND says {table.expected_rows} rows but {len(table.rows)} were read")
    errors = [r.run for r in table.rows if not r.ok]
    if errors:
        table.problems.append(
            f"{len(errors)} run(s) did not complete: {', '.join(errors[:10])}. "
            "Their numbers are not in this table; do not treat them as passing")
    return table


# -- PVT corners --------------------------------------------------------------
def _temp_label(temp: float) -> str:
    text = fmt(float(temp)).replace("-", "m").replace(".", "p")
    return f"{text}C"


def expand_pvt(*, processes: dict[str, list], temps: list[float],
               variables: dict[str, float], supply_tolerance: float | None = None,
               supply_values: dict[str, list[float]] | None = None,
               max_runs: int = 100) -> list[Run]:
    """Every combination of process, temperature and supply, as runs.

    ``processes`` maps a corner name to its model files, [[path, section],
    ...]; those are the designer's, from their PDK, and never stored here.
    The supply moves either together by ``supply_tolerance`` (low, nominal,
    high) or through explicit ``supply_values`` per design variable.
    """
    if not processes:
        raise OceanError("give the process corners: {name: [[model file, section]]}")
    if not temps:
        raise OceanError("give the temperatures to run, e.g. [-40, 27, 125]")
    if supply_tolerance is not None and supply_values:
        raise OceanError("give supply_tolerance or supply_values, not both")
    for name, files in processes.items():
        if not NAME_RE.match(name):
            raise OceanError(f"process corner {name!r} must be a plain name")
        if not files or not all(isinstance(f, (list, tuple)) and len(f) == 2
                                for f in files):
            raise OceanError(f"process {name}: model files are [[path, section], ...]")

    supply_sets: list[tuple[str, dict[str, float]]]
    if supply_tolerance is not None:
        tol = float(supply_tolerance)
        if not 0 < tol < 0.5:
            raise OceanError("supply_tolerance is a fraction, e.g. 0.1 for +/-10%")
        if not variables:
            raise OceanError("the bench has no supply variable to move")
        supply_sets = [(tag, {v: nominal * scale for v, nominal in variables.items()})
                       for tag, scale in (("vlo", 1 - tol), ("vnom", 1.0),
                                          ("vhi", 1 + tol))]
    elif supply_values:
        unknown = sorted(set(supply_values) - set(variables))
        if unknown:
            raise OceanError(f"no such supply variable on the bench: {unknown}; "
                             f"it has {sorted(variables)}")
        combos: list[dict[str, float]] = [dict(variables)]
        for var, values in supply_values.items():
            if not values:
                raise OceanError(f"{var}: give at least one value")
            combos = [{**c, var: float(v)} for c in combos for v in values]
        supply_sets = [(f"v{i + 1}", c) for i, c in enumerate(combos)]
    else:
        supply_sets = [("vnom", dict(variables))]

    count = len(processes) * len(temps) * len(supply_sets)
    if count > max_runs:
        raise OceanError(
            f"{count} runs requested, more than max_runs={max_runs}. Cut the "
            "grid (the extremes usually suffice) or raise max_runs knowingly")
    runs = []
    for name, files in processes.items():
        for temp in temps:
            for tag, values in supply_sets:
                runs.append(Run(
                    label=f"{name}_{_temp_label(temp)}_{tag}", temp=float(temp),
                    model_files=[(str(p), str(s)) for p, s in files],
                    desvars=values, tags={"process": name}))
    return runs


# -- Monte Carlo --------------------------------------------------------------
VARIATIONS = ("mismatch", "process", "processAndMismatch")


def render_monte_carlo(*, lib: str, cell: str, analyses: dict,
                       measures: list[Measure], iterations: int,
                       variation: str, results_dir: str, table_path: str,
                       model_files: list[tuple[str, str]] | None = None,
                       temp: float | None = None,
                       desvars: dict[str, float] | None = None,
                       saves: list[str] | None = None,
                       supplies: dict[str, str] | None = None,
                       fixed: dict[str, float] | None = None,
                       start_iter: int = 1) -> str:
    """OCEAN that runs Monte Carlo and writes one ROW per iteration.

    It uses OCEAN's statistical commands: monteCarlo, monteExpr, monteRun,
    then iterVsValue for each measure. Only iterations that produced a value
    are written; none is interpolated, and an iteration with no values at all
    is status=error.

    start_iter runs iterations start_iter .. start_iter+iterations-1 of the
    same sampling sequence, so machines given disjoint blocks together run
    one Monte Carlo of the whole count (farm_monte_carlo). Rows carry the
    global iteration number; a release that numbered them from 1 regardless
    would leave the block's rows missing, which reads as incomplete, never
    as samples. These commands' options have varied between releases;
    this is the part of the project most likely to need adjusting on a real
    installation (docs/manual-test-checklist.md).
    """
    if variation not in VARIATIONS:
        raise OceanError(f"variation must be one of {VARIATIONS}")
    iterations = int(iterations)
    start_iter = int(start_iter)
    if not 1 <= iterations <= 10000:
        raise OceanError("iterations must be between 1 and 10000")
    if start_iter == 1 and iterations < 2:
        raise OceanError("a Monte Carlo run needs at least 2 iterations")
    if not 1 <= start_iter <= 100000:
        raise OceanError("start_iter must be between 1 and 100000")
    if any(m.settle_span for m in measures):
        raise OceanError("settling reads are for single runs; measure a scalar "
                         "for Monte Carlo")
    run = Run("mc", temp=temp, model_files=list(model_files or []),
              desvars=dict(desvars or {}), fixed=dict(fixed or {}))
    head = render_script(lib=lib, cell=cell, runs=[run], analyses=analyses,
                         measures=measures, results_dir=results_dir,
                         table_path=table_path, saves=saves, supplies=supplies)
    # Keep the set-up and the header; replace the single run with the loop.
    setup = head[:head.index("\n; run mc\n")].rstrip("\n")
    tags = run.tag_text()
    lines = [
        setup.replace(
            '%s%s\\n"',
            f'%s%s kind=mc variation={variation} iterations={iterations} '
            f'start={start_iter}\\n"', 1),
        "",
        "; Monte Carlo set-up for this run.",
        *([_model_files(run.model_files)] if run.model_files else []),
        *([f"temp( {fmt(float(temp))} )"] if temp is not None else []),
        *[f"desVar( {_q(k)} {fmt(float(v))} )"
          for k, v in {**run.fixed, **run.desvars}.items()],
        (f"monteCarlo( ?numIters {iterations} ?startIter {start_iter} "
         f"?analysisVariation '{variation} ?saveData t )"),
        "foreach( m agMeasures monteExpr( car(m) cadr(m) ) )",
        "agMonteOk = errset( monteRun() nil )",
        "",
        ";; iteration -> value for one measure. Only iterations that produced a",
        ";; value are present: nothing is interpolated across a failed one.",
        "procedure( agMonteValues(name)",
        "  let( (w xs ys n tbl)",
        '    tbl = makeTable("agMc" nil)',
        "    w = car(errset(iterVsValue(name) nil))",
        "    when( w",
        "      xs = drGetWaveformXVec(w)",
        "      ys = drGetWaveformYVec(w)",
        "      n = drVectorLength(xs)",
        "      for( k 0 n - 1",
        "        tbl[round(drGetElem(xs k))] = drGetElem(ys k)))",
        "    tbl))",
        "",
        "procedure( agMonteRows(port first n tags)",
        "  let( (tables body got v)",
        "    foreach( m agMeasures tables = cons(agMonteValues(car(m)) tables))",
        "    tables = reverse(tables)",
        "    for( i first first + n - 1",
        '      body = ""',
        "      got = nil",
        "      foreach( (m tbl) agMeasures tables",
        "        v = tbl[i]",
        "        if( and(v numberp(v)) then",
        "            progn(",
        "              got = t",
        '              body = strcat(body sprintf(nil " %s=%.6g" car(m) v)))',
        "          else",
        '          body = strcat(body sprintf(nil " %s=nan" car(m)))))',
        '      fprintf(port "ROW run=mc%d status=%s iteration=%d %s%s\\n" i',
        '              if( got then "ok" else "error") i tags body))',
        "    n))",
        "",
        "if( and(agMonteOk car(agMonteOk)) then",
        f"    agRows = agMonteRows(agPort {start_iter} {iterations} {_q(tags)})",
        "  else",
        "    progn(",
        f'      fprintf(agPort "ROW run=mc status=error %s\\n" {_q(tags)})',
        "      agRows = 1))",
        "",
        'fprintf( agPort "AGEND rows=%d\\n" agRows )',
        "close( agPort )",
        'printf( "AG_OCEAN_DONE\\n" )',
        "",
    ]
    return "\n".join(lines)
