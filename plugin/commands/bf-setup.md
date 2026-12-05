---
description: Connect to the Virtuoso VNC desktop and walk through first-run calibration
argument-hint: "[host] [port]"
---

Set up a working session against the Virtuoso VNC desktop$ARGUMENTS.

Work through this in order, calling `status()` whenever you are unsure what
comes next — it always names the next step.

1. `vnc_connect` (pass host/port if the user gave them above)
2. `vnc_screenshot` and **look at it**. Find an xterm and the Virtuoso CIW.
   Describe what you can see before clicking anything.
3. `set_point("terminal", x, y)` inside the xterm. If the screenshot came back
   scaled, pass `space="image"` with the coordinates you read off the picture.
4. `terminal_prepare`
5. `skill_bootstrap` — this types two files onto the machine and takes a few
   minutes. Tell the user that before starting it. Nothing touches Virtuoso yet.
6. `locate_pixel_window` then `calibrate_pixel_channel`
7. `set_point("ciw_input", x, y)` on the CIW command line
8. `verify_ciw` — do not skip this. It proves that window really evaluates
   SKILL, and SKILL typed into a text editor lands in someone's file.
9. `load_skill`, then `skill_run("ag_ping()")`
10. `virtuoso_version` — record it. Several SKILL calls changed signature
    between IC6.1.8 and IC23.1, and knowing the release turns a later mystery
    into a known issue. Its note says whether this release has a compatibility
    record. If it has none (a new machine, or Virtuoso was updated), run
    `/bf-selftest` before the first change to a design.
11. `profile_save("<machine>")` so the next session skips steps 3 to 8.

Then report: what is connected, what the pixel channel's capacity is, and which
library writes are allowed in. If anything fails, say which step and what the
error suggests rather than retrying blindly.
