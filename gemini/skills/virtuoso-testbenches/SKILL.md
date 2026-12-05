---
name: virtuoso-testbenches
description: Build and run testbenches for an analog block in tiers - an ideal-source bench first, then the chip's real loads, bias and clocks - with generated OCEAN that writes an exact results table, settled reads, one confirming run, every PVT corner and Monte Carlo yield; slew, settling, THD, noise, PSRR and CMRR; and reading and running an existing Maestro (ADE Assembler) setup. Use when asked to build, set up or run a testbench, simulate a block with its real loads, run corners or Monte Carlo, measure PSRR, CMRR, noise or distortion, run a Maestro view, or confirm a chosen design point.
---

# Testbenches, ideal first and then real (H2)

A bench is built in two tiers. **Ideal**: analogLib sources and loads, so a
failure is the block's own. **Real**: the chip's real load, bias and clock
cells in place of the ideal ones, so the block is seen as the chip sees it.
Verify against the ideal bench before building the real one.

## Plan it, and show the designer

```
plan_testbench("agent_scratch", "ota_5t", {
    "VDD":   {"supply": 0.9},
    "VSS":   {"ground": true},
    "inp":   {"input": {"dc": 0.45, "ac": 0.5}},
    "inn":   {"input": {"dc": 0.45, "ac": -0.5}},
    "out":   {"output": true, "load_cap": 1e-12},
    "ibias": {"bias_current": 20e-6, "into_dut": true}})
```

Every pin on the symbol needs exactly one role, and **every value comes from
the spec**: the chip's own supply, bias current, clock period and input level.
Each supply becomes a design variable (`v_VDD`), so corners can move it.
Nothing is assumed, and a role with a missing number is refused; ask the
designer rather than inventing one. Anything that was defaulted (only a clock's
duty cycle can be) is listed under `defaulted`. Other roles: `bias_voltage`,
`clock` ({low, high, period, rise}), and `input` with `sine` or `pulse`.

For the real tier, list the chip's cells and say how each connects:

```
plan_testbench("agent_scratch", "ota_5t", roles, tier="real",
    real=[{"name": "XLOAD", "lib": "chip_lib", "cell": "sar_cdac",
           "connect": {"in": "out", "vss": "gnd!"}}])
```

`still_ideal` in the plan says what has not yet been replaced.

## Build it, and check the build

```
build_testbench("ota_5t_tb_ideal", confirm=true)
```

It is built in the scratch library by SKILL from a data file, with each
terminal connected by a wire stub and a net label; nothing is clicked. An
existing bench is never overwritten, so a rebuild needs a new `bench_cell`.
The bench is then read back and every connection compared with the plan.
**If `verified` is false, stop and show the designer the problems.** Ask them
to open the bench and review it before anything is simulated.

## Run it, read it after settling

```
testbench_script("ota_5t_tb_ideal",
    {"dc": {"saveOppoint": true}, "ac": {"start": 1, "stop": 1e10, "dec": 20}},
    [{"metric": "dc_gain_db", "net": "out"}, {"metric": "ugbw_hz", "net": "out"},
     {"metric": "phase_margin_deg", "net": "out"}, {"metric": "power_w"}])
run_ocean("~/.bifrost/sim/ota_5t_tb_ideal/nominal.ocn", confirm=true)
check_sim_log("~/.bifrost/ocean.log")
read_sim_table("~/.bifrost/sim/ota_5t_tb_ideal/nominal.txt",
               spec={"dc_gain_db": {"min": 50}})
```

The measuring happens inside OCEAN; what comes back is a few hundred bytes of
table through the exact channel. A run that failed reads `status=error` and is
never counted as passing. A transient read (`final_value_v`) is taken over the
end of the run and **withheld if the waveform is still moving**: extend the
transient rather than quote it. The designer's own OCEAN expression can be a
measure, `{"name": "swing", "expr": "ymax(VT(\"/out\"))"}`; it may only measure.

## Step response, distortion and noise

Each takes the window or band it is measured over; nothing is assumed.

```
{"metric": "slew_rate_v_per_s", "net": "out", "window": [1e-6, 2e-6]}
{"metric": "settling_time_s", "net": "out", "window": [1e-6, 2e-6], "percent": 0.1}
{"metric": "overshoot_pct", "net": "out", "window": [1e-6, 2e-6]}
{"metric": "thd_pct", "net": "out", "window": [1e-6, 2e-6], "fundamental": 1e7}
{"metric": "noise_out_vrms", "band": [1e3, 1e6]}
{"metric": "noise_in_v_per_rthz", "net": "out", "freq": 1e3}
```

The window lies inside the transient. Slew is taken between 10 % and 90 % of
the step unless `levels` says otherwise; settling needs the band from the
designer's spec. THD is refused unless the window holds a whole number of
periods (anything else is spectral leakage, not distortion). Noise needs a
noise analysis, `{"noise": {"start": 1, "stop": 1e9, "dec": 20, "p": "/out",
"n": "/gnd!"}}`; input-referred noise also needs the AC analysis, since it
divides by the gain.

## PSRR and CMRR

Every AC magnitude and phase on a planned bench is a design variable, so one
bench is driven three ways in one script: as planned, with every AC input in
common mode, and from each supply in turn.

```
rejection_script("ota_5t_tb_ideal", {"start": 1, "stop": 1e9, "dec": 20}, "out",
                 freq=1e3)
run_ocean("~/.bifrost/sim/ota_5t_tb_ideal/rejection.ocn", confirm=true)
summarise_rejection("~/.bifrost/sim/ota_5t_tb_ideal/rejection.txt",
                    {"cmrr_db": {"min": 70}, "psrr_db": {"min": 60}},
                    block="mylib/ota_5t")
```

CMRR is the differential gain less the common-mode gain, PSRR the
differential gain less the gain from each supply, all in dB at one frequency.
The PSRR limit applies to the worst supply. A single-ended bench has no CMRR
run. A drive that failed is named, never a pass.

## One confirming run

After a sizing is chosen from a sweep, run it once more on its own and compare
it with what the sweep predicted:

```
testbench_script("ota_5t_tb_ideal", analyses, measures, label="confirm")
read_sim_table("~/.bifrost/sim/ota_5t_tb_ideal/confirm.txt", label="confirm")
compare_measurements("predicted", "confirm")
```

Then show the designer the bench and the result together. Both are theirs to
accept.

## Before a big run: check the licences

```
license_status("spectre", runs=27)
```

Simulator tokens are shared and finite; twenty-seven corner runs started
without looking can take a team's afternoon. Say how many you are about to
start, and check first. A run that comes back queued rather than finished is
covered in the bifrost skill: wait, and do not start another.

## Every corner (PVT)

When the block meets its spec at the typical corner, run it everywhere the
chip will put it. The model files and sections are the designer's, from their
PDK; ask for them, never guess a path, and never write them into the repository.

```
pvt_script("ota_5t_tb_real", analyses, measures,
    processes={"tt": [["<their models.scs>", "tt"]],
               "ss": [["<their models.scs>", "ss"]],
               "ff": [["<their models.scs>", "ff"]]},
    temps=[-40, 27, 125], supply_tolerance=0.1)
run_ocean("~/.bifrost/sim/ota_5t_tb_real/pvt.ocn", confirm=true)
check_sim_log("~/.bifrost/ocean.log")
summarise_corners("~/.bifrost/sim/ota_5t_tb_real/pvt.txt",
                  {"dc_gain_db": {"min": 50}, "power_w": {"max": 1e-4}})
```

Every combination is one run (27 here), refused beyond `max_runs`; the
extremes usually suffice. `supply_values` gives explicit voltages per supply
instead. The summary names, per metric, the worst value, its corner and its
margin, and every failing corner. **A corner that did not complete is never a
pass**; say which and why rather than quoting the rest.

## Mismatch (Monte Carlo)

```
monte_carlo_script("ota_5t_tb_real", analyses, measures, iterations=200,
    variation="mismatch", model_files=[["<their models.scs>", "<mc section>"]])
run_ocean("~/.bifrost/sim/ota_5t_tb_real/mc.ocn", confirm=true)
summarise_monte_carlo("~/.bifrost/sim/ota_5t_tb_real/mc.txt",
                      {"dc_gain_db": {"min": 50}})
```

Measures must be scalars; a settled transient read is refused here. The
summary gives mean, standard deviation, mean +/- 3 sigma and the sigmas to
each limit, and the yield with its **lower bound**: 200 of 200 passing
supports about 98.5 % at 95 % confidence, not 100 %. Quote the bound. Failed
iterations are excluded and called out; find out why before quoting a yield.
OCEAN's Monte Carlo options vary between releases, so read the first log.

## A Maestro setup the designer already has

When the bench already lives in an ADE Assembler (Maestro) view, use it
rather than writing a new one:

```
maestro_read("mylib", "ota_tb")             # tests, analyses, outputs, corners
maestro_run("agent_scratch", "ota_tb", confirm=true)
maestro_results("~/.bifrost/mae/agent_scratch_ota_tb_maestro",
                spec={"gain_db": {"min": 50}}, block="agent_scratch/ota")
```

Reading opens the view read-only and changes nothing. A run saves a history
into the view, so it runs only in the scratch library: copy the cell there
first. It is a separate batch Virtuoso, so the CIW and the designer's windows
stay free. Results are every output at every corner, Maestro's own spec and
pass/fail, and with `spec` the corners outside the designer's limits. A
corner with no value (an evaluation error) is named, never a pass.
