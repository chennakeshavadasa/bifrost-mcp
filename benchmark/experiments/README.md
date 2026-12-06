# Measured, and not shipped

Ideas that were built, timed against what ships, and left out. Kept so the
work is not done twice.

## `ag_relay_python.sh`: the relay helper in Python (2026-12-06)

`skill/ag_relay.sh` with `serve` and `bridge` rewritten in Python (standard
library only, run as `python3 -E -S -c`), falling back to the shell where
python3 is missing or `AG_RELAY_SHELL=1` is set. Same pipes, same protocol;
it reads in blocks instead of a byte per system call, and needs no `head`
for long answers. Written in the hope of making skillbridge lose the short
SKILL calls.

Bifrost's SKILL relay over SSH (paramiko), medians, against the shell helper
that ships (measured at 9b9540c):

| | Python helper (two runs) | Shell helper |
|---|---|---|
| Short call, loopback | 0.95, 1.14 ms | 1.15 ms |
| Short call, +20 ms | 21.62, 21.91 ms | 21.55 ms |
| 100 kB answer, +20 ms | 23.39, 23.27 ms | 24.5 ms |
| 1 MB answer, +20 ms | 37.66, 35.44 ms | 35.42 ms |
| Open the path, first call, +20 ms | 268, 270 ms | 253 ms |

skillbridge in the same two runs: 21.2 and 21.27 ms for a short call at
+20 ms. Locally, without SSH, a short call after 60 ms idle took the same
through either helper: Python 0.57, 0.58, 0.54 ms; shell 0.51, 0.65, 0.56
ms (three alternating pairs). Back to back, 0.12 against 0.15 ms.

Not shipped: no gain on a short call, which is what it was for; 15 ms more
to open a connection (Python starting); and a second implementation of the
relay to keep.

Two faults found then are fixed in the experiment (13b9c09): python3's
command line now names the script (`"$0"`), so anything that stops the
helper by name (bench.py's teardown, `pkill -f ag_relay.sh`) finds it; and a
`serve` removes the pipes only while `serve.pid` names it, so an old one that
outlives its Virtuoso no longer takes a newer one's pipes away.

### On whole tasks (2026-12-06)

The question left for the owner: would the Python helper put Bifrost ahead
of skillbridge on the work an agent does? `race_python_helper.py` runs the
task race's three tasks over SSH (`benchmark/tasks/race.py`: review a cell,
resize a differential pair, fifty short calls) through Bifrost with the
shell helper, Bifrost with the Python helper (both ends, `serve` and
`bridge`) and skillbridge, in the same interleaved rounds on the race's rig,
against the stand-in Virtuoso, not a real one. Medians of 15 runs, ms; 0 of
720 runs had an error; code at 13b9c09, results in
`race_python_helper.json`.

Round trip +20 ms:

| Task | Way | Shell helper (ships) | Python helper | skillbridge |
|---|---|---|---|---|
| review | one at a time | 213.88 | 208.00 | 200.91 |
| review | merged by hand | 74.83 | 68.87 | 67.91 |
| review | pipelined | 76.18 | 71.15 | - |
| resize | one at a time | 230.33 | 227.79 | 223.46 |
| resize | merged by hand | 69.35 | 68.52 | 66.91 |
| resize | pipelined | 71.22 | 70.07 | - |
| fifty | one at a time | 1151.63 | 1149.28 | 1148.96 |
| fifty | merged by hand | 23.11 | 22.76 | 22.34 |
| fifty | pipelined | 35.70 | 31.69 | - |

Loopback:

| Task | Way | Shell helper (ships) | Python helper | skillbridge |
|---|---|---|---|---|
| review | one at a time | 15.93 | 9.24 | 4.05 |
| review | merged by hand | 8.49 | 3.92 | 2.29 |
| review | pipelined | 10.25 | 5.05 | - |
| resize | one at a time | 10.11 | 8.84 | 4.08 |
| resize | merged by hand | 3.46 | 2.63 | 1.79 |
| resize | pipelined | 5.21 | 4.06 | - |
| fifty | one at a time | 47.61 | 43.52 | 20.62 |
| fifty | merged by hand | 1.42 | 1.08 | 0.80 |
| fifty | pipelined | 12.30 | 10.34 | - |

Nearer, not ahead. Over 20 ms the Python helper took 0.35 to 6 ms off each
task, most where the answers are long (the review: 5.9 ms one at a time, 6.0
ms merged by hand), and made pipelining cheaper (fifty calls 35.7 to 31.7
ms). Run the same way, skillbridge was still ahead at every task: by 0.3 to
7.1 ms (0.03 to 3.5 %) against the Python helper, and 0.8 to 13 ms (0.2 to
10 %) against the shell helper. On loopback, where nothing hides the cost of
a call, skillbridge was still twice as fast per call or more: the extra
process (the bridge) and the pipes opened per line remain with either
helper. Pipelined with the Python helper, Bifrost reviewed the cell in 71.15
ms, 3.2 ms behind skillbridge merged by hand, without the calls rewritten
into one.

Still not shipped, and the evidence for leaving it out is now on whole tasks:
a few milliseconds a task over a network (0.2 to 11 % of the task's time),
against 15 ms more to open the path and a second relay to keep. An agent's own turns take
seconds. The owner's call; the experiment stays here, timed, if the
question comes back. To time it again: `race_python_helper.py` (about 5
minutes on the race's rig); or copy it over `skill/ag_relay.sh` and run
`bench.py`, alternating with the shipped helper.
