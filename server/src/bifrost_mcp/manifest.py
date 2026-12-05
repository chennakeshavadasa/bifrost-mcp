"""Create a schematic from a manifest: instances, parameters, nets and pins.

A manifest is data the agent writes and the designer reviews before anything
is built:

    {"lib": "agent_scratch", "cell": "ota_5t_copy",
     "instances": [{"name": "M1", "lib": "pdk_lib", "cell": "nmos",
                    "x": 0, "y": 0, "orient": "R0",
                    "params": {"w": "2u", "l": "1u", "nf": "2"}}, ...],
     "nets": {"inp": ["M1.G"], "tail": ["M1.S", "M2.S", "M5.D"], ...},
     "pins": [{"net": "inp", "direction": "input"}, ...],
     "symbol": true}

It becomes a file of plain words (CELL, INST, PARAM, NET, PIN and SYMBOL
lines) that agent.il reads as data and never evaluates, the way testbenches
are built (testbench.py). Connectivity is by name: every terminal gets a short
wire stub with a net label, and each pin carries its net's name, so no route
is drawn and nothing depends on where a wire happens to run. Coordinates are
honoured where given (an exact recreation); instances without them are placed
in a row. Like a bench, the cell goes into a write-allowlisted library only,
and a cellview that already exists is never overwritten.

After the build the schematic is read back and compared with the manifest,
terminal by terminal, parameter by parameter and pin by pin (verify).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .errors import VVError
from .verify import compare

ORIENTS = ("R0", "R90", "R180", "R270", "MX", "MY", "MXR90", "MYR90")
DIRECTIONS = ("input", "output", "inputOutput")
MAX_INSTANCES = 500

#: Library, cell, view, instance and parameter names: plain words.
WORD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,79}$")
#: Net and terminal names may also carry a bus index or a global "!".
NET_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_<>:\[\]!]{0,79}$")
#: A parameter value is one word: a number with a suffix, a name, an
#: expression without spaces. No quotes, which would change how it is read.
VALUE_RE = re.compile(r"^[^\s\"'\\]{1,80}$")


class ManifestError(VVError):
    code = "bad_manifest"
    hint = "Fix the manifest and call again; nothing was built."


@dataclass
class Placed:
    name: str
    lib: str
    cell: str
    view: str = "symbol"
    x: float | None = None
    y: float | None = None
    orient: str = "R0"
    params: dict[str, str] = field(default_factory=dict)
    #: terminal -> net, filled from the manifest's nets.
    conns: dict[str, str] = field(default_factory=dict)


@dataclass
class Pin:
    net: str
    direction: str
    x: float | None = None
    y: float | None = None


@dataclass
class Manifest:
    lib: str
    cell: str
    instances: list[Placed]
    pins: list[Pin]
    symbol: bool = False

    @property
    def nets(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for inst in self.instances:
            for term, net in inst.conns.items():
                out.setdefault(net, []).append(f"{inst.name}.{term}")
        return out

    def summary(self) -> dict:
        return {"cell": f"{self.lib}/{self.cell}", "instances": len(self.instances),
                "parameters": sum(len(i.params) for i in self.instances),
                "connections": sum(len(i.conns) for i in self.instances),
                "nets": len(self.nets), "pins": len(self.pins),
                "placed_by_hand": sum(1 for i in self.instances if i.x is not None),
                "symbol": self.symbol}

    def file_text(self) -> str:
        """The build file agent.il reads: plain words, one record per line."""
        lines = [f"CELL {self.lib} {self.cell}", f"SYMBOL {'yes' if self.symbol else 'no'}"]
        for i in self.instances:
            x = "-" if i.x is None else _num(i.x)
            y = "-" if i.y is None else _num(i.y)
            lines.append(f"INST {i.name} {i.lib} {i.cell} {i.view} {x} {y} {i.orient}")
        for i in self.instances:
            for key, value in i.params.items():
                lines.append(f"PARAM {i.name} {key} {value}")
        for i in self.instances:
            for term, net in i.conns.items():
                lines.append(f"NET {i.name} {term} {net}")
        for p in self.pins:
            x = "-" if p.x is None else _num(p.x)
            y = "-" if p.y is None else _num(p.y)
            lines.append(f"PIN {p.net} {p.direction} {x} {y}")
        return "\n".join(lines) + "\n"


def _num(v: float) -> str:
    return f"{float(v):.4f}".rstrip("0").rstrip(".") or "0"


def _word(value, what: str, pattern=WORD_RE) -> str:
    value = str(value).strip()
    if not pattern.match(value):
        raise ManifestError(f"{what} {value!r} is not a plain name")
    return value


def _coord(raw: dict, key: str, what: str) -> float | None:
    if key not in raw or raw[key] is None:
        return None
    try:
        value = float(raw[key])
    except (TypeError, ValueError):
        raise ManifestError(f"{what}: {key} must be a number, not {raw[key]!r}") from None
    if abs(value) > 100000:
        raise ManifestError(f"{what}: {key}={value} is off any sensible sheet")
    return value


def parse(raw: dict) -> Manifest:
    """A checked manifest, or ManifestError naming the first problem."""
    if not isinstance(raw, dict):
        raise ManifestError("a manifest is a JSON object")
    known = {"lib", "cell", "instances", "nets", "pins", "symbol"}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ManifestError(f"unknown manifest key(s) {unknown}; known: {sorted(known)}")
    lib = _word(raw.get("lib", ""), "library")
    cell = _word(raw.get("cell", ""), "cell")
    insts_raw = raw.get("instances") or []
    if not isinstance(insts_raw, list) or not insts_raw:
        raise ManifestError("instances must be a non-empty list")
    if len(insts_raw) > MAX_INSTANCES:
        raise ManifestError(f"{len(insts_raw)} instances; at most {MAX_INSTANCES} in one build")

    instances: dict[str, Placed] = {}
    for item in insts_raw:
        if not isinstance(item, dict):
            raise ManifestError("each instance is an object with name, lib and cell")
        extra = sorted(set(item) - {"name", "lib", "cell", "view", "x", "y", "orient", "params"})
        if extra:
            raise ManifestError(f"instance {item.get('name')!r}: unknown key(s) {extra}")
        name = _word(item.get("name", ""), "instance name")
        if name in instances:
            raise ManifestError(f"instance {name} appears twice")
        orient = str(item.get("orient", "R0"))
        if orient not in ORIENTS:
            raise ManifestError(f"{name}: orient must be one of {list(ORIENTS)}")
        if ("x" in item) != ("y" in item):
            raise ManifestError(f"{name}: give both x and y, or neither")
        params = {}
        for key, value in (item.get("params") or {}).items():
            key = _word(key, f"{name} parameter")
            value = str(value).strip()
            if not VALUE_RE.match(value):
                raise ManifestError(f"{name}.{key} = {value!r}: a value is one word, "
                                    "without spaces or quotes")
            params[key] = value
        instances[name] = Placed(
            name=name, lib=_word(item.get("lib", ""), f"{name} library"),
            cell=_word(item.get("cell", ""), f"{name} cell"),
            view=_word(item.get("view", "symbol"), f"{name} view"),
            x=_coord(item, "x", name), y=_coord(item, "y", name), orient=orient,
            params=params)

    nets_raw = raw.get("nets") or {}
    if not isinstance(nets_raw, dict):
        raise ManifestError('nets is an object: {"net": ["INST.TERM", ...]}')
    for net, ends in nets_raw.items():
        net = _word(net, "net", NET_RE)
        if not isinstance(ends, list) or not ends:
            raise ManifestError(f"net {net} connects nothing")
        for end in ends:
            inst_name, sep, term = str(end).partition(".")
            if not sep:
                raise ManifestError(f"{end!r} on {net}: write INSTANCE.TERMINAL")
            inst = instances.get(inst_name)
            if inst is None:
                raise ManifestError(f"{end!r} on {net}: no instance {inst_name}")
            term = _word(term, f"{inst_name} terminal", NET_RE)
            if term in inst.conns:
                raise ManifestError(f"{inst_name}.{term} is on {inst.conns[term]} and {net}; "
                                    "a terminal joins one net")
            inst.conns[term] = net

    pins: list[Pin] = []
    seen: set[str] = set()
    nets = {n for i in instances.values() for n in i.conns.values()}
    for item in raw.get("pins") or []:
        if not isinstance(item, dict):
            raise ManifestError('each pin is {"net": ..., "direction": ...}')
        net = _word(item.get("net", ""), "pin net", NET_RE)
        direction = str(item.get("direction", ""))
        if direction not in DIRECTIONS:
            raise ManifestError(f"pin {net}: direction must be one of {list(DIRECTIONS)}")
        if net in seen:
            raise ManifestError(f"pin {net} appears twice")
        if net not in nets:
            raise ManifestError(f"pin {net} is on no net any instance uses")
        seen.add(net)
        pins.append(Pin(net, direction, _coord(item, "x", f"pin {net}"),
                        _coord(item, "y", f"pin {net}")))

    unconnected = [i.name for i in instances.values() if not i.conns]
    if unconnected:
        raise ManifestError(f"instances with no connection: {unconnected}")
    symbol = bool(raw.get("symbol", False))
    if symbol and not pins:
        raise ManifestError("a symbol needs pins: give the cell's pins, or symbol=false")
    return Manifest(lib, cell, list(instances.values()), pins, symbol)


def verify(m: Manifest, circuit) -> dict:
    """Compare the schematic read back with the manifest it was built from."""
    problems: list[str] = []
    checked = 0
    for inst in m.instances:
        device = circuit.devices.get(inst.name)
        if device is None:
            problems.append(f"{inst.name} is missing")
            continue
        if device.master != f"{inst.lib}/{inst.cell}":
            problems.append(f"{inst.name} is {device.master}, the manifest says {inst.lib}/{inst.cell}")
        for term, net in inst.conns.items():
            checked += 1
            got = device.conns.get(term)
            if got is None:
                problems.append(f"{inst.name}.{term} is not connected")
            elif got.rstrip("!") != net.rstrip("!"):
                problems.append(f"{inst.name}.{term} is on {got}, the manifest says {net}")
        for key, value in inst.params.items():
            got = device.params.get(key)
            if got is None:
                problems.append(f"{inst.name}.{key} was not set")
            elif compare(value, got).status not in ("verified", "normalised"):
                # 1k read back as 1K or 1000 is the same value; 1k as 2k is not.
                problems.append(f"{inst.name}.{key} is {got}, the manifest says {value}")
    extra = sorted(set(circuit.devices) - {i.name for i in m.instances})
    if extra:
        problems.append(f"instances not in the manifest: {extra}")
    for pin in m.pins:
        got = circuit.pins.get(pin.net)
        if got is None:
            problems.append(f"pin {pin.net} is missing")
        elif got != pin.direction:
            problems.append(f"pin {pin.net} is {got}, the manifest says {pin.direction}")
    return {
        "verified": not problems, "connections_checked": checked,
        "pins_checked": len(m.pins), "problems": problems,
        "verdict": ("the schematic matches its manifest, terminal by terminal"
                    if not problems else
                    "the schematic does not match its manifest; show the designer the "
                    "problems below before using it"),
    }
