"""Testbenches (H2): ideal sources first, then the chip's real ones.

The methodology asks for benches built in tiers. The first drives the block
from ideal sources, so a failure is the block's and nothing else's. The
second swaps in the chip's real loads, bias and clocks, so the block is seen
as the chip will see it. In both, the stimuli are the chip's own: a supply,
a bias current, a clock period, an input level all come from the system spec
and are never invented here. A role with a missing value is refused.

A bench is built as a schematic in the scratch library, not as a netlist, so
the designer can open it and review it like any other bench (the slide's
"designer reviews bench + result"). It is built by SKILL from a plain data
file -- BENCH, INST, PARAM and NET lines, never evaluated -- with each
terminal connected by a short wire stub and a net label. Nothing is clicked,
an existing cellview is never overwritten, and after the build the bench is
read back and every connection compared with this plan.

The ideal sources are analogLib's vdc, idc, vsin, vpulse, cap and res,
which every Virtuoso installation carries.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .ocean import fmt

GROUND = "gnd!"
ROLES = ("supply", "ground", "bias_current", "bias_voltage", "input", "clock",
         "output")
TIERS = ("ideal", "real")
#: Bench names, instance names and net names all end up in SKILL and Spectre.
CELL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
NET_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_<>:]*!?$")


class BenchError(ValueError):
    """A bench request that would produce a wrong or ambiguous bench."""


@dataclass
class Element:
    name: str
    lib: str
    cell: str
    conns: dict[str, str]
    params: dict[str, str] = field(default_factory=dict)
    view: str = "symbol"
    ideal: bool = True
    why: str = ""

    def as_dict(self) -> dict:
        out = {"instance": self.name, "master": f"{self.lib}/{self.cell}",
               "connections": self.conns, "ideal": self.ideal}
        if self.params:
            out["parameters"] = self.params
        if self.why:
            out["from"] = self.why
        return out


@dataclass
class Bench:
    lib: str
    cell: str
    tier: str
    dut: Element
    elements: list[Element] = field(default_factory=list)
    pin_nets: dict[str, str] = field(default_factory=dict)
    #: Supply source instance -> its nominal voltage.
    supplies: dict[str, float] = field(default_factory=dict)
    #: Supply source instance -> the design variable that sets it.
    supply_vars: dict[str, str] = field(default_factory=dict)
    #: AC magnitudes and phases are design variables too, so one script can
    #: drive the inputs differentially, in common mode, or a supply instead
    #: (PSRR and CMRR). Input pin -> (magnitude var, phase var).
    input_ac: dict[str, tuple[str, str]] = field(default_factory=dict)
    #: Supply source instance -> its AC magnitude variable (0 unless asked).
    supply_ac: dict[str, str] = field(default_factory=dict)
    #: Every AC variable at its planned value.
    ac_values: dict[str, float] = field(default_factory=dict)
    ac_drive: float = 0.0
    defaulted: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def all_elements(self) -> list[Element]:
        return [self.dut, *self.elements]

    @property
    def supply_variables(self) -> dict[str, float]:
        """The supply voltages, at nominal: what a PVT run moves."""
        return {self.supply_vars[inst]: volts for inst, volts in self.supplies.items()}

    @property
    def fixed_variables(self) -> dict[str, float]:
        """The AC magnitudes and phases, as planned: set in every run."""
        return dict(self.ac_values)

    @property
    def variables(self) -> dict[str, float]:
        """Every design variable the bench needs, at its nominal value."""
        return {**self.supply_variables, **self.fixed_variables}

    def file_text(self) -> str:
        """The data file ag_makeBench reads. Whitespace-separated, no quoting."""
        lines = [f"BENCH {self.lib} {self.cell}"]
        for el in self.all_elements:
            lines.append(f"INST {el.name} {el.lib} {el.cell} {el.view}")
        for el in self.all_elements:
            for key, value in el.params.items():
                lines.append(f"PARAM {el.name} {key} {value}")
        for el in self.all_elements:
            for term, net in el.conns.items():
                lines.append(f"NET {el.name} {term} {net}")
        return "\n".join(lines) + "\n"

    def expected(self) -> dict[tuple[str, str], str]:
        return {(el.name, term): net
                for el in self.all_elements for term, net in el.conns.items()}

    def review(self) -> dict:
        """What the designer should read before the bench is built."""
        remaining = [el.name for el in self.elements if el.ideal]
        out = {
            "bench": f"{self.lib}/{self.cell}",
            "tier": self.tier,
            "dut": self.dut.as_dict(),
            "elements": [el.as_dict() for el in self.elements],
            "pin_nets": self.pin_nets,
            "design_variables": self.variables,
            "ac_drive_v": self.ac_drive,
            "notes": self.notes,
        }
        if self.defaulted:
            out["defaulted"] = self.defaulted
        if self.tier == "real":
            out["still_ideal"] = remaining
        return out


def _value(role: str, pin: str, spec: dict, key: str, *,
           positive: bool = False) -> float:
    value = spec.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BenchError(
            f"pin {pin}: {role} needs '{key}' as a number from the spec. The "
            "bench uses the chip's own stimuli only, so nothing is assumed")
    if positive and value <= 0:
        raise BenchError(f"pin {pin}: {role} '{key}' must be positive")
    return float(value)


def _safe(name: str, what: str) -> str:
    if not CELL_RE.match(name):
        raise BenchError(f"{what} {name!r} must be a plain identifier")
    return name


def _inst_name(prefix: str, pin: str) -> str:
    return prefix + "_" + re.sub(r"[^A-Za-z0-9_]", "_", pin)


def plan(*, dut_lib: str, dut_cell: str, pins: list[str], roles: dict,
         tier: str = "ideal", bench_lib: str = "agent_scratch",
         bench_cell: str | None = None, real: list[dict] | None = None) -> Bench:
    """Build the bench plan. Raises BenchError on anything ambiguous.

    ``roles`` maps every DUT pin to one role:

    - ``{"supply": 0.9}`` an ideal supply to ground
    - ``{"ground": true}`` tied to gnd!
    - ``{"bias_current": 20e-6, "into_dut": true}`` an ideal current source
    - ``{"bias_voltage": 0.45}``
    - ``{"input": {"dc": 0.45, "ac": 0.5, "ac_phase": 180}}``, optionally with
      ``"sine": {"amplitude", "frequency"}`` or
      ``"pulse": {"low", "high", "period", "width", "rise"}``
    - ``{"clock": {"low": 0, "high": 0.9, "period": 1e-9, "rise": 20e-12}}``
    - ``{"output": true, "load_cap": 1e-12, "load_res": 1e4}``

    Any role may carry ``"net": "name"`` to name the net, which is how a real
    cell in the ``real`` list is wired to the DUT: each entry is
    ``{"name": "XLOAD", "lib": ..., "cell": ..., "connect": {term: net}}``.
    """
    if tier not in TIERS:
        raise BenchError(f"tier must be one of {TIERS}")
    _safe(dut_lib, "library"); _safe(dut_cell, "cell"); _safe(bench_lib, "library")
    cell = _safe(bench_cell or f"{dut_cell}_tb_{tier}", "bench cell")
    real = list(real or [])
    if tier == "ideal" and real:
        raise BenchError("real cells belong in the real tier. Verify the block "
                         "against ideal sources first, then build tier 'real'")
    if tier == "real" and not real:
        raise BenchError("a real-tier bench needs at least one real cell: the "
                         "chip's load, bias or clock that the ideal bench stood in for")

    missing = [p for p in pins if p not in roles]
    unknown = [p for p in roles if p not in pins]
    if missing:
        raise BenchError(f"every DUT pin needs a role; missing: {missing}")
    if unknown:
        raise BenchError(f"roles name pins the symbol does not have: {unknown}")

    bench = Bench(lib=bench_lib, cell=cell, tier=tier,
                  dut=Element("DUT", dut_lib, dut_cell, {}, ideal=False,
                              why="the block under test"))
    for pin in pins:
        role = roles[pin]
        if not isinstance(role, dict):
            raise BenchError(f"pin {pin}: role must be a mapping")
        kinds = [k for k in ROLES if k in role]
        if len(kinds) != 1:
            raise BenchError(f"pin {pin}: give exactly one of {ROLES}, got {kinds}")
        kind = kinds[0]
        net = GROUND if kind == "ground" else str(role.get("net", pin))
        if not NET_RE.match(net):
            raise BenchError(f"pin {pin}: {net!r} is not a usable net name")
        bench.pin_nets[pin] = net
        bench.dut.conns[pin] = net
        _add_role(bench, pin, kind, role, net)

    names = {el.name for el in bench.all_elements}
    for entry in real:
        name = _safe(str(entry.get("name", "")), "real instance name")
        if name in names:
            raise BenchError(f"instance name {name} is used twice")
        names.add(name)
        conns = dict(entry.get("connect") or {})
        if not conns:
            raise BenchError(f"{name}: say how it connects, {{terminal: net}}")
        for term, net in conns.items():
            if not NET_RE.match(str(net)) or not NET_RE.match(str(term)):
                raise BenchError(f"{name}: {term}={net} is not a plain connection")
        bench.elements.append(Element(
            name, _safe(str(entry.get("lib", "")), "library"),
            _safe(str(entry.get("cell", "")), "cell"),
            {str(k): str(v) for k, v in conns.items()},
            view=str(entry.get("view", "symbol")), ideal=False,
            why=str(entry.get("why", "the chip's own cell"))))

    for entry in real:
        for net in (entry.get("connect") or {}).values():
            if net != GROUND and net not in bench.pin_nets.values():
                bench.notes.append(f"{entry.get('name')} connects to {net}, which "
                                   "no DUT pin is on; check it is intended")
    if tier == "real":
        ideal_loads = [el.name for el in bench.elements
                       if el.ideal and el.cell in ("cap", "res")]
        if ideal_loads:
            bench.notes.append("ideal loads remain alongside real cells: "
                               + ", ".join(ideal_loads))
    return bench


def _add_role(bench: Bench, pin: str, kind: str, role: dict, net: str) -> None:
    def add(prefix: str, cell: str, conns: dict, params: dict, why: str) -> None:
        bench.elements.append(Element(_inst_name(prefix, pin), "analogLib", cell,
                                      conns, params, why=why))

    if kind == "ground":
        return
    if kind == "supply":
        # A design variable rather than a number, so that PVT runs can move
        # the supply with desVar; every generated script sets it.
        volts = _value(kind, pin, role, "supply")
        inst = _inst_name("VS", pin)
        var = _inst_name("v", pin)
        bench.supplies[inst] = volts
        bench.supply_vars[inst] = var
        ac_var = _inst_name("ac", pin)
        bench.supply_ac[inst] = ac_var
        bench.ac_values[ac_var] = 0.0
        add("VS", "vdc", {"PLUS": net, "MINUS": GROUND},
            {"vdc": var, "acm": ac_var},
            f"supply {pin}: design variable {var}, nominal {fmt(volts)} V; "
            f"AC {ac_var}, 0 unless a PSRR run drives it")
    elif kind == "bias_voltage":
        volts = _value(kind, pin, role, "bias_voltage")
        add("VB", "vdc", {"PLUS": net, "MINUS": GROUND}, {"vdc": fmt(volts)},
            f"bias voltage {pin} = {fmt(volts)} V")
    elif kind == "bias_current":
        amps = _value(kind, pin, role, "bias_current", positive=True)
        into = role.get("into_dut")
        if not isinstance(into, bool):
            raise BenchError(f"pin {pin}: bias_current needs 'into_dut': true or "
                             "false; the direction is not guessed")
        conns = ({"PLUS": GROUND, "MINUS": net} if into
                 else {"PLUS": net, "MINUS": GROUND})
        add("IB", "idc", conns, {"idc": fmt(amps)},
            f"bias current {fmt(amps)} A {'into' if into else 'out of'} {pin}")
    elif kind == "input":
        spec = role["input"]
        if not isinstance(spec, dict):
            raise BenchError(f"pin {pin}: input must be a mapping with 'dc'")
        dc = _value("input", pin, spec, "dc")
        params: dict[str, str] = {}
        cell = "vdc"
        if "sine" in spec and "pulse" in spec:
            raise BenchError(f"pin {pin}: give sine or pulse, not both")
        if "sine" in spec:
            sine = spec["sine"]
            cell = "vsin"
            params = {"vo": fmt(dc),
                      "va": fmt(_value("sine", pin, sine, "amplitude")),
                      "freq": fmt(_value("sine", pin, sine, "frequency",
                                         positive=True))}
        elif "pulse" in spec:
            pulse = spec["pulse"]
            cell = "vpulse"
            params = {"v1": fmt(_value("pulse", pin, pulse, "low")),
                      "v2": fmt(_value("pulse", pin, pulse, "high")),
                      "per": fmt(_value("pulse", pin, pulse, "period", positive=True)),
                      "pw": fmt(_value("pulse", pin, pulse, "width", positive=True)),
                      "tr": fmt(_value("pulse", pin, pulse, "rise", positive=True)),
                      "tf": fmt(_value("pulse", pin, pulse, "rise", positive=True))}
            if "delay" in pulse:
                params["td"] = fmt(_value("pulse", pin, pulse, "delay"))
        else:
            params = {"vdc": fmt(dc)}
        described = ""
        if "ac" in spec:
            ac = _value("input", pin, spec, "ac")
            phase = 180.0 if ac < 0 else float(spec.get("ac_phase", 0))
            mag_var, ph_var = _inst_name("ac", pin), _inst_name("ph", pin)
            params["acm"], params["acp"] = mag_var, ph_var
            bench.input_ac[pin] = (mag_var, ph_var)
            bench.ac_values[mag_var] = abs(ac)
            bench.ac_values[ph_var] = phase
            bench.ac_drive += abs(ac)
            described = f", ac {fmt(abs(ac))} V at {fmt(phase)} deg ({mag_var}, {ph_var})"
        add("VI", cell, {"PLUS": net, "MINUS": GROUND}, params,
            f"input {pin}: dc {fmt(dc)} V" + described)
    elif kind == "clock":
        clk = role["clock"]
        if not isinstance(clk, dict):
            raise BenchError(f"pin {pin}: clock must be a mapping")
        period = _value("clock", pin, clk, "period", positive=True)
        rise = _value("clock", pin, clk, "rise", positive=True)
        duty = clk.get("duty")
        if duty is None:
            duty = 0.5
            bench.defaulted.append(f"{pin}: clock duty cycle 0.5")
        if not 0 < float(duty) < 1:
            raise BenchError(f"pin {pin}: duty must be between 0 and 1")
        params = {"v1": fmt(_value("clock", pin, clk, "low")),
                  "v2": fmt(_value("clock", pin, clk, "high")),
                  "per": fmt(period),
                  "pw": fmt(period * float(duty) - rise),
                  "tr": fmt(rise), "tf": fmt(rise)}
        if period * float(duty) <= rise:
            raise BenchError(f"pin {pin}: the rise time does not fit in the high phase")
        if "delay" in clk:
            params["td"] = fmt(_value("clock", pin, clk, "delay"))
        add("VC", "vpulse", {"PLUS": net, "MINUS": GROUND}, params,
            f"clock {pin}: period {fmt(period)} s")
    elif kind == "output":
        if "load_cap" in role:
            farads = _value("output", pin, role, "load_cap", positive=True)
            add("CL", "cap", {"PLUS": net, "MINUS": GROUND}, {"c": fmt(farads)},
                f"load {fmt(farads)} F on {pin}")
        if "load_res" in role:
            ohms = _value("output", pin, role, "load_res", positive=True)
            add("RL", "res", {"PLUS": net, "MINUS": GROUND}, {"r": fmt(ohms)},
                f"load {fmt(ohms)} ohm on {pin}")
        if "load_cap" not in role and "load_res" not in role and bench.tier == "ideal":
            bench.notes.append(f"output {pin} is unloaded")


def symbol_pins(lines: list[str]) -> list[str]:
    """Pin names from ag_getSymbol's PIN lines."""
    pins = []
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "PIN":
            pins.append(parts[1].strip('"'))
    return pins


def _norm(net: str | None) -> str:
    return (net or "").strip().rstrip("!").lower()


def verify(bench: Bench, circuit) -> dict:
    """Compare a bench read back from the database with its plan."""
    problems: list[str] = []
    checked = 0
    for el in bench.all_elements:
        device = circuit.devices.get(el.name)
        if device is None:
            problems.append(f"{el.name} is missing from the bench")
            continue
        if device.master != f"{el.lib}/{el.cell}":
            problems.append(f"{el.name} is {device.master}, planned "
                            f"{el.lib}/{el.cell}")
        for term, net in el.conns.items():
            checked += 1
            got = device.conns.get(term)
            if got is None:
                problems.append(f"{el.name}.{term} is not connected")
            elif _norm(got) != _norm(net):
                problems.append(f"{el.name}.{term} is on {got}, planned {net}")
        for key, value in el.params.items():
            got = device.params.get(key)
            if got is not None and got.strip('"') != value:
                problems.append(f"{el.name}.{key} is {got}, planned {value}")
    extra = sorted(set(circuit.devices) - {el.name for el in bench.all_elements})
    if extra:
        problems.append(f"instances not in the plan: {extra}")
    return {
        "verified": not problems,
        "connections_checked": checked,
        "problems": problems,
        "verdict": ("every planned connection is in the database" if not problems
                    else "the bench does not match its plan; do not simulate it "
                         "until the problems below are understood"),
    }
