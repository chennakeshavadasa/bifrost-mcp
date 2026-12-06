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

If it is taken up again: the Python process's command line no longer holds
`ag_relay.sh`, so anything that stops the helper by name (bench.py's
teardown, `pkill -f ag_relay.sh`) misses it. An old `serve` that outlives its
Virtuoso then removes the next `serve`'s pipes when it notices, within 5 s.
Pass `"$0"` on to python3, and remove the pipes only while `serve.pid` still
names this process. To time it, copy it over `skill/ag_relay.sh` and run
`bench.py`, alternating with the shipped helper.
