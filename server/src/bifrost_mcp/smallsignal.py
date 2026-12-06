"""Symbolic small-signal analysis: a schematic's transfer function as formulas.

Bifrost already reads a schematic into a circuit graph (topology.Circuit).
Here every device becomes its small-signal model and the nodal equations are
solved for Vout/Vin as a ratio of polynomials in s, with the devices'
parameters as symbols:

* a transistor is gm*vgs and gmb*vbs current sources from drain to source,
  gds from drain to source, and, with capacitances, Cgs, Cgd, Cdb and Csb;
* a resistor is 1/R, a capacitor s*C; an ideal current source is open;
* supplies, nets tied to them by a voltage source, and nets that only drive
  gates (bias inputs) are AC ground.

Matched devices share symbols: both halves of a differential pair are one
gm and one gds, and so are the devices of a mirror whose ratio is 1. That is
what turns a page of algebra into gm_M1/(gds_M2 + gds_M4).

With an operating point (the table check_operating_point reads) every symbol
has a value. The poles and zeros are then computed exactly, and each
coefficient of the transfer function is cut to the terms that carry its
value: the familiar approximations (gain, dominant pole, second pole, the
right-half-plane zero of a Miller-compensated stage) come out of the exact
answer, each with its error against the exact root, rather than out of
memory.

sympy does the algebra. It is an optional dependency (``pip install
bifrost-mcp[symbolic]``); everything else in Bifrost works without it.
"""

from __future__ import annotations

import cmath
import math
import re
from dataclasses import dataclass, field

from .errors import VVError
from .topology import Circuit
from .verify import parse_si

#: Past this many unknown nodes the symbolic determinant grows too large to
#: be worth reading; the caller is told to narrow the circuit.
MAX_NODES = 14
#: A coefficient is cut to the largest terms whose sum is within this
#: fraction of its full value (the loosest cut is tried first).
DEFAULT_TOLERANCE = 0.05
#: The cuts tried, loosest first: the shortest formula that is still close
#: to the exact answer is the one worth reading.
CUTS = (0.5, 0.3, 0.2, 0.1, 0.05, 0.02, 0.01, 0.0)
#: How close an approximate gain, pole or zero must be to the exact value.
GAIN_OK = 0.05
APPROX_OK = 0.10
#: Capacitances read from the operating point, per terminal pair.
CAP_KEYS = (("cgs", "G", "S"), ("cgd", "G", "D"), ("cdb", "D", "B"), ("csb", "S", "B"))


class SymbolicError(VVError):
    code = "small_signal"
    hint = ("Name the input net(s) and the output net exactly as the schematic does; "
            "get_schematic lists them.")


def _sympy():
    try:
        import sympy
    except ImportError as exc:                       # pragma: no cover - depends on install
        raise SymbolicError(
            "symbolic analysis needs sympy: pip install 'bifrost-mcp[symbolic]'") from exc
    return sympy


# ------------------------------------------------------------------ the model
@dataclass
class Element:
    """One small-signal branch: a conductance or a controlled current."""

    kind: str                  # "g" (between a and b) or "vccs" (a->b, controlled by c+ - c-)
    a: str
    b: str
    symbol: str
    cplus: str = ""
    cminus: str = ""
    capacitive: bool = False   # an admittance s*C rather than a conductance
    device: str = ""


@dataclass
class Model:
    elements: list[Element] = field(default_factory=list)
    ac_ground: set[str] = field(default_factory=set)
    #: symbol -> devices it stands for (several, where matched devices share it)
    stands_for: dict[str, list[str]] = field(default_factory=dict)
    #: symbol -> value, where one is known
    values: dict[str, float] = field(default_factory=dict)
    ignored: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def symbol(self, name: str, device: str, value: float | None = None) -> str:
        self.stands_for.setdefault(name, [])
        if device and device not in self.stands_for[name]:
            self.stands_for[name].append(device)
        if value is not None:
            # A shared symbol takes the mean of its devices' values.
            n = len(self.stands_for[name]) or 1
            old = self.values.get(name)
            self.values[name] = value if old is None else old + (value - old) / n
        return name


def ac_ground_nets(circuit: Circuit, inputs: list[str], output: str,
                   extra: list[str] | None = None) -> set[str]:
    """Nets that carry no signal: supplies, nets a voltage source ties to
    them, nets that only drive gates (bias inputs), and any named."""
    ground = {n for n in circuit.nets if circuit.is_supply(n)}
    ground |= set(extra or [])
    keep = set(inputs) | {output}
    changed = True
    while changed:                       # a source on a source still ends at a rail
        changed = False
        for d in circuit.devices.values():
            if d.kind != "vsource":
                continue
            a, b = d.conns.get("PLUS"), d.conns.get("MINUS")
            for x, y in ((a, b), (b, a)):
                if x and y and y in ground and x not in ground and x not in keep:
                    ground.add(x)
                    changed = True
    for name, net in circuit.nets.items():
        if name in ground or name in keep:
            continue
        driven = any(term not in ("G", "B") for dev, term in net.pins
                     if circuit.devices.get(dev) is not None
                     and circuit.devices[dev].kind not in ("isource",))
        if not driven:
            ground.add(name)             # only gates (or a current source): a bias input
    return ground


def matched_groups(circuit: Circuit) -> dict[str, str]:
    """device -> the device whose symbols it shares (itself when unmatched)."""
    share: dict[str, str] = {}
    for pair in circuit.differential_pairs():
        if pair.matched:
            share.setdefault(pair.right, pair.left)
    for mirror in circuit.current_mirrors():
        for name in mirror.outputs:
            ratio = mirror.ratios.get(name)
            if ratio is not None and abs(ratio - 1.0) < 0.01:
                share.setdefault(name, mirror.reference)
    return share


def build(circuit: Circuit, inputs: list[str], output: str, *,
          op: dict | None = None, caps: bool = True, match: bool = True,
          load_cap: float | None = None, ground: list[str] | None = None,
          values: dict[str, float] | None = None) -> Model:
    """The small-signal model of a circuit, ready to be solved."""
    for net in list(inputs) + [output]:
        if net not in circuit.nets:
            raise SymbolicError(f"no net named {net!r} in the schematic; nets: "
                                f"{sorted(circuit.nets)[:30]}")
    model = Model()
    model.ac_ground = ac_ground_nets(circuit, inputs, output, ground)
    share = matched_groups(circuit) if match else {}
    op = op or {}

    def point(name: str, key: str) -> float | None:
        p = op.get(name)
        if p is None:
            return None
        v = p.get(key) if hasattr(p, "get") else None
        return None if v is None else abs(float(v))

    for d in circuit.devices.values():
        conns = d.conns
        if d.is_mos:
            D, G, S, B = d.drain, d.gate, d.source, d.bulk
            if not (D and G and S):
                model.ignored.append(f"{d.name}: a terminal is open")
                continue
            base = share.get(d.name, d.name)
            gm = model.symbol(f"gm_{base}", d.name, point(d.name, "gm"))
            gds = model.symbol(f"gds_{base}", d.name, point(d.name, "gds"))
            model.elements.append(Element("vccs", D, S, gm, G, S, device=d.name))
            model.elements.append(Element("g", D, S, gds, device=d.name))
            if B and B != S and not (B in model.ac_ground and S in model.ac_ground):
                gmb_value = point(d.name, "gmb")
                if gmb_value is not None or not op:
                    gmb = model.symbol(f"gmb_{base}", d.name, gmb_value)
                    model.elements.append(Element("vccs", D, S, gmb, B, S, device=d.name))
            if caps:
                terminal = {"G": G, "D": D, "S": S, "B": B or S}
                for key, t1, t2 in CAP_KEYS:
                    a, b = terminal[t1], terminal[t2]
                    if a == b or (a in model.ac_ground and b in model.ac_ground):
                        continue
                    value = point(d.name, key)
                    if op and value is None:
                        continue       # the simulator did not report it: leave it out
                    sym = model.symbol(f"{key[0].upper()}{key[1:]}_{base}", d.name, value)
                    model.elements.append(Element("g", a, b, sym, capacitive=True,
                                                  device=d.name))
        elif d.kind in ("resistor", "capacitor", "two_terminal"):
            a, b = conns.get("PLUS"), conns.get("MINUS")
            if not (a and b):
                model.ignored.append(f"{d.name}: a terminal is open")
                continue
            raw = d.params.get("r") or d.params.get("c") or d.params.get("value")
            value = parse_si(raw) if raw else None
            is_cap = d.kind == "capacitor" or ("c" in d.params and "r" not in d.params)
            if is_cap and not caps:
                model.ignored.append(f"{d.name}: a capacitor, left out (caps=false)")
                continue
            if is_cap:
                name = d.name if d.name.upper().startswith("C") else f"C_{d.name}"
                model.elements.append(Element("g", a, b, model.symbol(name, d.name, value),
                                              capacitive=True, device=d.name))
            else:
                name = d.name if d.name.upper().startswith("R") else f"R_{d.name}"
                sym = model.symbol(name, d.name, value)
                model.elements.append(Element("g", a, b, f"1/{sym}", device=d.name))
        elif d.kind == "isource":
            model.ignored.append(f"{d.name}: a current source, open for AC")
        elif d.kind == "vsource":
            pass                                  # a DC source: its nets are AC ground
        else:
            model.ignored.append(f"{d.name}: {d.kind}, no small-signal model here")
    if load_cap:
        model.elements.append(Element("g", output, "__gnd__", model.symbol("CL", "", load_cap),
                                      capacitive=True))
        model.ac_ground.add("__gnd__")
    if values:
        for k, v in values.items():
            model.values[k] = float(v)
    shared = {s: devs for s, devs in model.stands_for.items() if len(devs) > 1}
    if shared:
        model.notes.append("matched devices share symbols: " + "; ".join(
            f"{s} for {', '.join(devs)}" for s, devs in sorted(shared.items())))
    return model


# ------------------------------------------------------------------ solving
@dataclass
class Transfer:
    """Vout/Vin = N(s)/D(s), each a polynomial in s with symbolic coefficients."""

    numerator: list        # sympy expressions, coefficient of s**k at index k
    denominator: list
    symbols: dict          # name -> sympy Symbol
    s: object              # the sympy Symbol s

    def expression(self):
        sp = _sympy()
        n = sum(c * self.s ** k for k, c in enumerate(self.numerator))
        d = sum(c * self.s ** k for k, c in enumerate(self.denominator))
        return sp.Mul(n, sp.Pow(d, -1, evaluate=False), evaluate=False)


def solve(model: Model, inputs: list[str], output: str) -> Transfer:
    """Nodal analysis: Vout/Vin by Cramer's rule, as polynomials in s."""
    sp = _sympy()
    s = sp.Symbol("s")
    symbols = {name: sp.Symbol(name, positive=True) for name in model.stands_for}
    known = {}
    if len(inputs) == 1:
        known[inputs[0]] = sp.Integer(1)
    elif len(inputs) == 2:
        known[inputs[0]], known[inputs[1]] = sp.Rational(1, 2), sp.Rational(-1, 2)
    else:
        raise SymbolicError("give one input net (single-ended) or two (differential: "
                            "the first gets +vin/2, the second -vin/2)")
    nets = set()
    for e in model.elements:
        nets |= {e.a, e.b, e.cplus, e.cminus}
    nets.discard("")
    unknown = sorted(n for n in nets if n not in model.ac_ground and n not in known)
    if output not in unknown:
        raise SymbolicError(f"the output {output!r} is AC ground or an input here; name "
                            "the net the signal comes out on")
    if len(unknown) > MAX_NODES:
        raise SymbolicError(
            f"{len(unknown)} signal nodes is past {MAX_NODES}: the formulas would be pages "
            "long. Analyse one stage at a time, or pass caps=false.")
    index = {n: i for i, n in enumerate(unknown)}
    size = len(unknown)
    Y = sp.zeros(size, size)
    rhs = sp.zeros(size, 1)

    def value_of(e: Element):
        if e.symbol.startswith("1/"):
            v = 1 / symbols[e.symbol[2:]]
        else:
            v = symbols[e.symbol]
        return s * v if e.capacitive else v

    def add(row: str, col: str, v) -> None:
        if row not in index:
            return
        if col in index:
            Y[index[row], index[col]] += v
        elif col in known:
            rhs[index[row]] -= v * known[col]

    for e in model.elements:
        v = value_of(e)
        if e.kind == "g":
            add(e.a, e.a, v)
            add(e.b, e.b, v)
            add(e.a, e.b, -v)
            add(e.b, e.a, -v)
        else:          # current v*(c+ - c-) leaves a and enters b
            add(e.a, e.cplus, v)
            add(e.a, e.cminus, -v)
            add(e.b, e.cplus, -v)
            add(e.b, e.cminus, v)
    den = sp.expand(sp.together(Y.det(method="berkowitz")))
    Yn = Y.copy()
    Yn[:, index[output]] = rhs
    num = sp.expand(sp.together(Yn.det(method="berkowitz")))
    # Clear the 1/R denominators so both sides are polynomials.
    num_n, num_d = sp.fraction(sp.together(num))
    den_n, den_d = sp.fraction(sp.together(den))
    ratio = sp.cancel(sp.expand(num_n * den_d) / sp.expand(den_n * num_d))
    top, bottom = sp.fraction(ratio)
    top, bottom = sp.expand(top), sp.expand(bottom)
    if bottom == 0:
        raise SymbolicError("the nodal equations are singular: a node has no path to "
                            "ground; check the input, output and ground nets")
    return Transfer([sp.expand(c) for c in reversed(sp.Poly(top, s).all_coeffs())],
                    [sp.expand(c) for c in reversed(sp.Poly(bottom, s).all_coeffs())],
                    symbols, s)


# -------------------------------------------------- dominant terms and roots
def _value(expr, subs) -> float:
    """expr at the given values: every symbol replaced, so a plain number."""
    v = expr.xreplace(subs)
    try:
        return float(v)
    except TypeError:
        return complex(v.evalf()).real


_TERMS: dict = {}


def _ranked_terms(expr, subs):
    """The terms of a sum with their values, largest first (cached per expression)."""
    sp = _sympy()
    key = (expr, id(subs))
    if key not in _TERMS:
        terms = list(sp.Add.make_args(sp.expand(expr)))
        valued = [(t, _value(t, subs)) for t in terms]
        valued.sort(key=lambda tv: -abs(tv[1]))
        _TERMS[key] = valued
    return _TERMS[key]


def dominant(expr, subs: dict, tol: float = DEFAULT_TOLERANCE):
    """The fewest terms of a sum of products whose total is within tol of it."""
    sp = _sympy()
    valued = _ranked_terms(expr, subs)
    if len(valued) == 1:
        return expr, 0.0
    full = sum(v for _, v in valued)
    if full == 0:
        return expr, 0.0
    kept, total = [], 0.0
    for t, v in valued:
        kept.append(t)
        total += v
        if abs(total - full) <= tol * abs(full):
            break
    return sp.Add(*kept), abs(total - full) / abs(full)


#: Factoring is skipped for coefficients longer than this many terms: it
#: would take longer than the rest of the analysis.
FACTOR_MAX_TERMS = 400
_FACTORED: dict = {}


def _factors(expr):
    """expr as a product of factors, each a sum that can be cut on its own."""
    sp = _sympy()
    if expr not in _FACTORED:
        if len(sp.Add.make_args(expr)) > FACTOR_MAX_TERMS:
            _FACTORED[expr] = None
        else:
            _FACTORED[expr] = sp.factor(expr)
    return _FACTORED[expr]


def dominant_factored(expr, subs: dict, cut: float):
    """Cut each factor of expr to its dominant terms, then multiply back.

    A coefficient like 2*(gds1 + gds3)*(gds6 + gds7)*(2*gm1*gm3 + gm1*gds3 + ...)
    then keeps (gds1 + gds3) whole and drops what is small inside the last
    factor, which a cut of the expanded sum cannot do.
    """
    sp = _sympy()
    factored = _factors(expr)
    if factored is None:
        return dominant(expr, subs, cut)[0]
    parts = []
    for f in sp.Mul.make_args(factored):
        base, power = f.as_base_exp()
        if isinstance(base, sp.Add):
            parts.append(dominant(base, subs, cut)[0] ** power)
        else:
            parts.append(f)
    return sp.Mul(*parts)


def _tidy(expr) -> str:
    sp = _sympy()
    n, d = sp.fraction(sp.cancel(sp.together(expr)))
    return str(sp.factor(n) / sp.factor(d))


def _roots(coeffs: list[float]) -> list[complex]:
    import numpy as np
    c = list(coeffs)
    while c and c[-1] == 0:
        c.pop()
    while c and c[0] == 0:          # roots at s = 0 are not poles or zeros of interest
        c.pop(0)
    if len(c) < 2:
        return []
    return sorted((complex(r) for r in np.roots(c[::-1])), key=abs)


def _hz(root: complex) -> dict:
    """A root of the polynomial in s, as frequencies: where and which half-plane."""
    out = {"hz": round(abs(root) / (2 * math.pi), 4 if abs(root) < 1e3 else 1),
           "half_plane": "left" if root.real < 0 else "right" if root.real > 0 else "axis"}
    if abs(root.imag) > 1e-9 * abs(root):
        out["q"] = round(abs(root) / (2 * abs(root.real)), 3) if root.real else None
    return out


def shortest(top, bottom, target: float, subs, within: float):
    """The shortest top/bottom, cut loosest first, that is within `within` of target.

    Returns (expression, relative error); the full ratio when no cut is close.
    """
    best, passing = None, []
    candidates, seen = [], set()
    for cut in CUTS:
        for pair in ((dominant_factored(top, subs, cut), dominant_factored(bottom, subs, cut)),
                     (dominant(top, subs, cut)[0], dominant(bottom, subs, cut)[0])):
            if pair not in seen:
                seen.add(pair)
                candidates.append(pair)
    for t, b in candidates:
        bv = _value(b, subs)
        if bv == 0:
            continue
        value = _value(t, subs) / bv
        error = abs(value - target) / abs(target) if target else 0.0
        if best is None or error < best[1]:
            best = (t / b, error)
        if error <= within:
            # Length as printed: a candidate cut factor by factor prints as a
            # product, one cut from the expanded sum as every term written out.
            passing.append((len(str(t)) + len(str(b)), error, t / b))
    if passing:
        # Shortest once factored: (gds1 + gds3)*(gds6 + gds7) is shorter than three
        # of its four terms written out, and more accurate.
        length, error, expr = min(passing, key=lambda c: (c[0], c[1]))
        return expr, error
    return best if best else (top / bottom, 0.0)


def _approx_roots(coeffs, values: list[float], exact: list[complex], subs):
    """p_k = -c_{k-1}/c_k from the cut coefficients, where the roots are far apart."""
    out = []
    order = len(values) - 1
    first = next((k for k, v in enumerate(values) if v != 0), 0)
    for k in range(first + 1, order + 1):
        i = k - first - 1
        if i >= len(exact):
            break
        root = exact[i]
        entry = {**_hz(root),
                 "exact_rad_s": round(root.real, 4) if abs(root.imag) < 1e-9 * abs(root)
                 else [round(root.real, 4), round(root.imag, 4)]}
        if values[k - 1] == 0 or values[k] == 0 or abs(root.imag) > 1e-9 * abs(root):
            entry["note"] = "a complex pair or a missing term: the exact value stands"
            out.append(entry)
            continue
        expr, error = shortest(-coeffs[k - 1], coeffs[k], root.real, subs, APPROX_OK)
        if error > APPROX_OK:
            entry["note"] = ("the roots are not far enough apart for a one-line "
                             "approximation; the exact value stands")
        else:
            entry["approx"] = _tidy(expr)
            entry["approx_error_pct"] = round(100 * error, 2)
        out.append(entry)
    return out


def _frequency_figures(num: list[float], den: list[float]) -> dict:
    """Gain crossover and phase margin of Vout/Vin, from the exact polynomials."""
    def h(w):
        jw = 1j * w
        n = sum(c * jw ** k for k, c in enumerate(num))
        d = sum(c * jw ** k for k, c in enumerate(den))
        return n / d if d else complex("inf")
    a0 = abs(h(1e-3))
    if a0 <= 1:
        return {}
    lo, hi = 1e-3, 1e15
    for _ in range(200):                    # |H| falls through 1 somewhere: bisect in log
        mid = math.sqrt(lo * hi)
        if abs(h(mid)) > 1:
            lo = mid
        else:
            hi = mid
        if hi / lo < 1.0001:
            break
    wu = math.sqrt(lo * hi)
    if wu >= 1e14:
        return {}
    phase0 = cmath.phase(h(1e-3))
    # Unwrap the phase along a sweep up to the crossover.
    steps = 400
    phase, last = 0.0, phase0
    for i in range(1, steps + 1):
        w = 1e-3 * (wu / 1e-3) ** (i / steps)
        p = cmath.phase(h(w))
        dp = p - last
        while dp > math.pi:
            dp -= 2 * math.pi
        while dp < -math.pi:
            dp += 2 * math.pi
        phase += dp
        last = p
    lag = -math.degrees(phase)
    return {"unity_gain_hz": round(wu / (2 * math.pi), 1),
            "phase_margin_deg": round(180.0 - lag, 2)}


def analyse(circuit: Circuit, inputs: list[str], output: str, *, op: dict | None = None,
            caps: bool = True, match: bool = True, load_cap: float | None = None,
            ground: list[str] | None = None, values: dict[str, float] | None = None,
            tol: float = DEFAULT_TOLERANCE, roles: dict[str, str] | None = None) -> dict:
    """Build, solve and read the transfer function Vout/Vin of a circuit."""
    sp = _sympy()
    _TERMS.clear()
    _FACTORED.clear()
    model = build(circuit, inputs, output, op=op, caps=caps, match=match,
                  load_cap=load_cap, ground=ground, values=values)
    tf = solve(model, inputs, output)
    out: dict = {
        "input": inputs[0] if len(inputs) == 1 else f"{inputs[0]} - {inputs[1]} (differential)",
        "output": output,
        "model": {
            "ac_ground": sorted(n for n in model.ac_ground if n != "__gnd__"),
            "symbols": {s: devs for s, devs in sorted(model.stands_for.items())},
            "ignored": model.ignored, "notes": model.notes,
        },
        "order": {"zeros": len(tf.numerator) - 1, "poles": len(tf.denominator) - 1},
    }
    gain = tf.numerator[0] / tf.denominator[0] if tf.denominator[0] != 0 else None
    exact_text = str(sp.factor(sp.cancel(gain))) if gain is not None else None
    out["dc_gain"] = {"exact": exact_text if exact_text and len(exact_text) < 600
                      else (exact_text[:600] + " ...") if exact_text else None}
    missing = sorted(name for name in model.stands_for if name not in model.values)
    if missing:
        out["values"] = {"missing": missing,
                         "note": "give the operating point (op_table) or values= for these; "
                                 "the formulas below are exact but not cut to their "
                                 "dominant terms, and there are no numbers"}
        out["transfer_function"] = {
            "numerator": [str(c) for c in tf.numerator][:6],
            "denominator": [str(c) for c in tf.denominator][:6],
            "note": "coefficients of s^0, s^1, ... (the first six)"}
        return out
    subs = {tf.symbols[k]: v for k, v in model.values.items() if k in tf.symbols}
    num = [_value(c, subs) for c in tf.numerator]
    den = [_value(c, subs) for c in tf.denominator]
    a0 = num[0] / den[0] if den[0] else None
    if a0:
        expr, error = shortest(tf.numerator[0], tf.denominator[0], a0, subs, GAIN_OK)
        out["dc_gain"].update({
            "approx": _tidy(expr), "value": round(a0, 4),
            "db": round(20 * math.log10(abs(a0)), 2),
            "approx_error_pct": round(100 * error, 2)})
    poles = _roots(den)
    zeros = _roots(num)
    out["poles"] = _approx_roots(tf.denominator, den, poles, subs)
    out["zeros"] = _approx_roots(tf.numerator, num, zeros, subs)
    out.update(_frequency_figures(num, den))
    out["reading"] = reading(out, model, roles or {})
    return out


def reading(result: dict, model: Model, roles: dict[str, str]) -> list[str]:
    """Plain sentences: what sets the gain and each pole, by device and role."""
    lines = []

    def who(expr_text: str) -> str:
        found = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", expr_text))
        parts = []
        for name in sorted(found & set(model.stands_for)):
            devs = model.stands_for.get(name) or []
            role = next((roles[d] for d in devs if d in roles), "")
            label = f"{name} ({', '.join(devs)}{': ' + role if role else ''})" if devs else name
            parts.append(label)
        return "; ".join(parts)

    g = result.get("dc_gain", {})
    if g.get("approx"):
        lines.append(f"DC gain {g.get('db')} dB, set by {g['approx']}: {who(g['approx'])}.")
    for k, p in enumerate(result.get("poles", []), 1):
        side = "" if p["half_plane"] == "left" else f", {p['half_plane']}-half-plane"
        if p.get("approx_error_pct", 100) <= 100 * APPROX_OK:
            lines.append(f"Pole {k} at {p['hz']:,} Hz{side}: {p['approx']} (within "
                         f"{p['approx_error_pct']} %), from {who(p['approx'])}.")
        else:
            lines.append(f"Pole {k} at {p['hz']:,} Hz{side}: too close to its neighbours "
                         "for a short formula.")
    for k, z in enumerate(result.get("zeros", []), 1):
        side = ("right-half-plane: it adds phase lag, not lead"
                if z["half_plane"] == "right" else "left-half-plane")
        if z.get("approx_error_pct", 100) <= 100 * APPROX_OK:
            lines.append(f"Zero {k} at {z['hz']:,} Hz, {side}: {z['approx']} (within "
                         f"{z['approx_error_pct']} %).")
        else:
            lines.append(f"Zero {k} at {z['hz']:,} Hz, {side}: too close to its "
                         "neighbours for a short formula.")
    if "phase_margin_deg" in result:
        lines.append(f"Unity gain at {result['unity_gain_hz']:,} Hz with "
                     f"{result['phase_margin_deg']} degrees of phase margin, from this "
                     "linear model; check it against the simulated AC response.")
    return lines
