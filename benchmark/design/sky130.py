"""Two design tasks on a real open PDK: SKY130 with ngspice.

Every device is a SKY130 1.8 V transistor (``sky130_fd_pr__nfet_01v8`` and
``sky130_fd_pr__pfet_01v8``, typical corner, 27 C) from open_pdks commit
1689ac3f, installed with the ciel PDK manager. Nothing from the PDK is copied
into this repository: give its location in ``SKY130_PDK`` (the ``sky130A``
directory).

    python3 -m pip install ciel==3.0.0
    python3 -m ciel enable --pdk-root <dir> --pdk sky130 -l sky130_fd_pr \\
        1689ac3f2dc763876eaf967227c7dfe831b031ae
    export SKY130_PDK=<dir>/sky130A

Models are loaded slim: only the files the typical corner lists for the two
devices (plus ``lod.spice`` and ``.option scale=1.0u``). A whole run then takes about 0.1 s instead of about
13 s with the whole library. ``full_include`` is the whole library; the
benchmark re-simulates every final design with it, which also checks that
the two give the same answer.

Each amplifier is biased in unity-gain feedback for DC (a 1 GH inductor from
the output to the inverting input, which a 1 F capacitor grounds for AC), so
the operating point is the one the amplifier would really sit at, and the
AC response from the other input is the open-loop gain. The reference
currents are ideal sources into diode-connected SKY130 devices; every other
current flows through SKY130 transistors, and the power is the supply's,
reference branches included.
"""

from __future__ import annotations

import math
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

VDD = 1.8
SPICEINIT = "set ngbehavior=hsa\nset ng_nomodcheck\nset num_threads=1\n"
NFET, PFET = "sky130_fd_pr__nfet_01v8", "sky130_fd_pr__pfet_01v8"


def pdk_dir() -> Path:
    root = os.environ.get("SKY130_PDK")
    if not root:
        raise SystemExit("set SKY130_PDK to the sky130A directory (see the docstring)")
    path = Path(root)
    if not (path / "libs.tech" / "ngspice" / "sky130.lib.spice").exists():
        raise SystemExit(f"{path} is not a sky130A directory with ngspice models")
    return path


def slim_include(pdk: Path, corner: str = "tt") -> list[str]:
    """Only the nfet/pfet_01v8 files the corner lists: fast, same models."""
    ngspice = pdk / "libs.tech" / "ngspice"
    corner_file = ngspice / "corners" / f"{corner}.spice"
    incs = []
    for line in corner_file.read_text().splitlines():
        m = re.match(r'\s*\.include\s+"?([^"\s]+)"?', line, re.I)
        if m and re.search(r"sky130_fd_pr__[np]fet_01v8__", m.group(1)):
            incs.append(os.path.normpath(corner_file.parent / m.group(1)))
    if len(incs) < 4:
        raise RuntimeError(f"no nfet/pfet_01v8 includes found in {corner_file}")
    return [".option scale=1.0u", ".param mc_mm_switch=0 mc_pr_switch=0",
            f'.include "{ngspice / "parameters" / "lod.spice"}"',
            *[f'.include "{p}"' for p in incs]]


def full_include(pdk: Path, corner: str = "tt") -> list[str]:
    return [f'.lib "{pdk / "libs.tech" / "ngspice" / "sky130.lib.spice"}" {corner}']


def _um(x: float) -> str:
    return f"{x * 1e6:.6g}"


def _measure(points_per_decade: int) -> str:
    dev = f"@m.xm1.m{NFET}"
    return f"""
.control
op
echo "OP idd=$&i(vdd) vout=$&v(out) vdsat1=$&{dev}[vdsat] vds1=$&{dev}[vds]"
ac dec {points_per_decade} 1 10g
let phc = cph(v(out))
meas ac gain find vdb(out) at=1
meas ac ugbw when vdb(out)=0
meas ac ph find phc when vdb(out)=0
echo "AC gain=$&gain ugbw=$&ugbw ph=$&ph"
.endc
.end
"""


def ota_5t_netlist(v: dict, include: list[str], points: int, options: str) -> str:
    return "\n".join([
        "* 5T OTA, SKY130 1.8 V devices",
        *include, options, ".temp 27",
        f"VDD vdd 0 {VDD}",
        "Vin inp 0 dc 0.9 ac 1",
        "Lfb out inn 1e9",
        "Cg inn 0 1",
        f"XM1 x inp tail 0 {NFET} W={_um(v['w_in'])} L={_um(v['l_in'])} nf=1",
        f"XM2 out inn tail 0 {NFET} W={_um(v['w_in'])} L={_um(v['l_in'])} nf=1",
        f"XM3 x x vdd vdd {PFET} W={_um(v['w_ld'])} L={_um(v['l_ld'])} nf=1",
        f"XM4 out x vdd vdd {PFET} W={_um(v['w_ld'])} L={_um(v['l_ld'])} nf=1",
        f"XM5 tail nb 0 0 {NFET} W={_um(v['w_tail'])} L=1 nf=1",
        f"XMB nb nb 0 0 {NFET} W={_um(v['w_tail'])} L=1 nf=1",
        f"Iref vdd nb {v['i_tail']:.6g}",
        "CL out 0 1p",
    ]) + _measure(points)


def two_stage_netlist(v: dict, include: list[str], points: int, options: str) -> str:
    return "\n".join([
        "* two-stage Miller OTA, SKY130 1.8 V devices",
        *include, options, ".temp 27",
        f"VDD vdd 0 {VDD}",
        "Vin inb 0 dc 0.9 ac 1",
        "Lfb out ina 1e9",
        "Cg ina 0 1",
        f"XM1 x ina tail 0 {NFET} W={_um(v['w1'])} L={_um(v['l1'])} nf=1",
        f"XM2 o1 inb tail 0 {NFET} W={_um(v['w1'])} L={_um(v['l1'])} nf=1",
        f"XM3 x x vdd vdd {PFET} W=10 L=1 nf=1",
        f"XM4 o1 x vdd vdd {PFET} W=10 L=1 nf=1",
        f"XM5 tail nb1 0 0 {NFET} W=50 L=1 nf=1",
        f"XMB1 nb1 nb1 0 0 {NFET} W=50 L=1 nf=1",
        f"I1 vdd nb1 {v['i1']:.6g}",
        f"XM6 out o1 vdd vdd {PFET} W={_um(v['w6'])} L=0.5 nf=1",
        f"XM7 out nb2 0 0 {NFET} W=80 L=1 nf=1",
        f"XMB2 nb2 nb2 0 0 {NFET} W=80 L=1 nf=1",
        f"I6 vdd nb2 {v['i6']:.6g}",
        f"Cc o1 out {v['cc']:.6g}",
        "CL out 0 2p",
    ]) + _measure(points)


UM, UA, PF = 1e-6, 1e-6, 1e-12   # metres, amperes and farads per unit
CIRCUITS = {
    "ota_5t": {
        "title": "5T OTA, SKY130, 6 variables",
        "netlist": ota_5t_netlist,
        "variables": {
            "w_in": {"min": 1 * UM, "max": 90 * UM, "start": 10 * UM},
            "l_in": {"min": 0.15 * UM, "max": 4 * UM, "start": 1 * UM},
            "w_ld": {"min": 1 * UM, "max": 90 * UM, "start": 10 * UM},
            "l_ld": {"min": 0.15 * UM, "max": 4 * UM, "start": 1 * UM},
            "w_tail": {"min": 1 * UM, "max": 90 * UM, "start": 10 * UM},
            "i_tail": {"min": 2 * UA, "max": 400 * UA, "start": 50 * UA},
        },
        "spec": {"dc_gain_db": {"min": 40}, "ugbw_hz": {"min": 50e6},
                 "phase_margin_deg": {"min": 60}},
        "objective": {"metric": "power_w", "goal": "min"},
        "load": "1 pF",
    },
    "two_stage": {
        "title": "Two-stage Miller OTA, SKY130, 6 variables",
        "netlist": two_stage_netlist,
        "variables": {
            "w1": {"min": 1 * UM, "max": 90 * UM, "start": 10 * UM},
            "l1": {"min": 0.15 * UM, "max": 4 * UM, "start": 1 * UM},
            "i1": {"min": 2 * UA, "max": 200 * UA, "start": 20 * UA},
            "w6": {"min": 1 * UM, "max": 90 * UM, "start": 50 * UM},
            "i6": {"min": 5 * UA, "max": 800 * UA, "start": 100 * UA},
            "cc": {"min": 0.1 * PF, "max": 10 * PF, "start": 1 * PF},
        },
        "spec": {"dc_gain_db": {"min": 70}, "ugbw_hz": {"min": 20e6},
                 "phase_margin_deg": {"min": 60}},
        "objective": {"metric": "power_w", "goal": "min"},
        "load": "2 pF",
    },
}


def simulate(circuit: dict, values: dict, include: list[str], *, points: int = 20,
             options: str = "", core: int | None = None) -> tuple[dict | None, float]:
    """One ngspice run: the metrics (None if it failed) and its wall time."""
    with tempfile.TemporaryDirectory(prefix="bf-sky-") as tmp:
        work = Path(tmp)
        (work / ".spiceinit").write_text(SPICEINIT)
        (work / "run.cir").write_text(circuit["netlist"](values, include, points, options))
        cmd = ["ngspice", "-b", "run.cir"]
        if core is not None:
            cmd = ["taskset", "-c", str(core), *cmd]
        t0 = time.monotonic()
        try:
            out = subprocess.run(cmd, cwd=work, capture_output=True, text=True,
                                 timeout=300, check=False).stdout
        except subprocess.TimeoutExpired:
            return None, time.monotonic() - t0
        seconds = time.monotonic() - t0
    fields: dict[str, str] = {}
    for line in out.splitlines():
        if line.startswith(("OP ", "AC ")):
            fields.update(re.findall(r"(\w+)=(\S+)", line))
    if "idd" not in fields:
        return None, seconds

    def num(key):
        try:
            x = float(fields[key])
        except (KeyError, ValueError):
            return None
        return x if math.isfinite(x) else None

    idd, gain, ugbw, ph = num("idd"), num("gain"), num("ugbw"), num("ph")
    return {"dc_gain_db": gain, "ugbw_hz": ugbw,
            "phase_margin_deg": None if ph is None else 180.0 + math.degrees(ph),
            "power_w": None if idd is None else VDD * -idd,
            "vout_v": num("vout")}, seconds
