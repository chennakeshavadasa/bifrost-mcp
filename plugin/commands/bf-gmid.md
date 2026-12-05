---
description: Characterise a device on the designer's own models and size from the gm/ID table
argument-hint: <model name> <n|p> [lengths]
---

Build a gm/ID table for `$ARGUMENTS` and size from it.

Textbook scalings are not a deep-submicron process. A square-law estimate at
such a node is off by enough to be misleading, which is the whole reason this
exists.

The model name, the model file and the section are the **designer's**. Ask for
them. Never guess, and never write them into the repository. For a subcircuit
model, `op_path` names the device inside it (often `M0.main` — ask).

```
gmid_characterise(<model>, "n"|"p", lengths=[...], vdd=..., model_files=[[...]])
run_ocean(..., confirm=true)
check_sim_log("~/.bifrost/ocean.log")
load_gmid_table(...)
```

Then explore before choosing:

```
gmid_explore(<model>)
```

Current density, gm/gds, fT and VDSAT at each length and gm/ID. Show this.

**Choosing gm/ID and L is the designer's call.** The trade is real and it is
theirs: high gm/ID for noise and efficiency, low for speed and for mirrors that
have to match, long L for gain. Lay out the trade; do not resolve it.

Once they choose:

```
gmid_size(<model>, l=..., gm_id=..., gm=..., instance="M1")
```

W, ID, gds, Cgg, VGS and VDSAT from their choice. A gm/ID the device cannot
reach is refused rather than extrapolated, and lengths are never interpolated.
A W far from the characterised width is flagged — use fingers.

Keep the `plan` it returns. Feed it to `check_operating_point` once the circuit
is built, so the silicon is checked against the choice rather than against a
memory of it.

**The table stays on the EDA machine and in this session.** It is derived from
the designer's PDK models: never save it elsewhere, paste it, or put it in a
file that leaves the machine.
