---
name: node-migration
description: Port a block to another process using the company's own porting script, then check the circuit survived it - every device present, differential pairs still matched, mirror ratios intact after width snapping - and say what still has to be re-verified on the new node. Use when asked to port, migrate or move a design to a different process or PDK, to run an existing porting flow, or what is left to do after a port.
---

# Porting to another node

**Do not write a porting script.** Companies that port between nodes have
them already, written over years against their own kits and conventions.
Replacing one is a bad trade: a new porting tool has to earn trust the
existing one already has.

Ask what their flow is, register it, and run it. `list_migration_hooks` shows what is already registered:

```
register_migration_hook("port", "port.sh {src_lib} {src_cell} {dst_lib} {dst_cell}")
migrate_cell("port", "demo_lib", "ota_5t", "new_node_lib", confirm=true)
```

Placeholders available: `{src_lib} {src_cell} {src_view} {dst_lib} {dst_cell}`
`{dst_view} {src_pdk} {dst_pdk} {workdir}`. Every value is quoted. A
placeholder this tool does not fill is refused rather than expanded to
nothing — that is how a script ends up running against the wrong library.

## What is checked, and what is not

**Sizes are expected to change.** That is what porting is, and a report that
flagged every changed width would be useless.

What is checked is the structure:

| | |
|---|---|
| a device present before and missing after | a port that drops a device has changed the circuit, not moved it |
| a differential pair whose halves no longer match | becomes input-referred offset directly, and a parameter dump looks unremarkable |
| a mirror ratio that drifted more than 2 % | widths snap to a grid on a new node, so 1:4 built from unit devices can return as 1:3.9 — which matches far worse than the number suggests |
| a device that appeared | often correct, since a kit may need explicit bulk ties or dummies. Confirm it was intended. |

If `structure_held` is false, **stop**. Do not size it and do not simulate
it until it is the same circuit.

## The port is not finished when the schematic exists

That is the step that feels like finishing. Read `still_to_do` out loud:

- characterise the **new** kit's devices and size from that table, not from
  the old widths
- `check_operating_point` on the new process — where a port usually first
  goes wrong
- the benches again, against the same spec
- corners and Monte Carlo before anybody calls it ported

**The ledger for the target block starts empty, and correctly so.** Evidence
gathered on one process says nothing about another. If the designer asks why
the new cell shows nothing verified, that is the answer.
