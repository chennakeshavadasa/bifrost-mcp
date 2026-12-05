---
description: Report what is connected, calibrated and safe right now, and what the next step is
---

Call `status()` and report it plainly:

- is the VNC link up, and to what
- which points and regions are calibrated, and which are missing
- is the pixel channel calibrated, and what its capacity per read is
- which libraries writes are allowed in, and whether dry-run is on
- whether the stop flag is set

End with the single next step `status()` names. If everything is ready, say so
and suggest `/bf-review` on a cell.

If anything is missing, say what calling it would involve rather than just
naming the tool — the user may not know that `skill_bootstrap` takes minutes.
