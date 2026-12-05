---
name: analog-schematic-review
description: Read a Cadence schematic as a circuit rather than a device list, and review it for the mistakes that cost silicon - unmatched differential pairs, current-mirror ratios built the wrong way, minimum-length devices in analog roles, floating gates. Use when asked to look at, check, review, critique or explain an analog schematic, OTA, amplifier, current mirror or bias network.
---

# Reading and reviewing an analog schematic

Do not reason about a netlist in your head. Two tools have already done it.

## Finding the cell first

If the user named a cell but not its library ("look at my OTA"), do not guess a
path — a wrong library is a silent wrong answer, not an error.

```
list_libs("demo|work|scratch")   # pattern is a regular expression
list_cells("my_analog_lib", "ota|amp")
list_views("my_analog_lib", "ota_5t")
```

`list_views` is worth the extra call when a cell has both `schematic` and
`schematic_wrapper`, or a `veriloga` view that is what actually simulates.

```
analyse_circuit("demo_lib", "ota_5t")
review_schematic("demo_lib", "ota_5t")
```

`analyse_circuit` returns the circuit as structures — differential pairs and
whether their halves match, current mirrors with their reference and ratios,
cascodes, bias nets, supplies, output devices. `review_schematic` ranks what is
probably wrong and says why. Both are computed locally from a netlist that
arrived byte-exact, so they cost one read and no round trips.

**Run the review early.** It costs a second, needs no simulation, and routinely
removes the reason a simulation would have been confusing.

## What the findings mean

| Finding | Why it matters |
|---|---|
| `diff_pair_mismatch` | any difference between the halves becomes input-referred offset directly. Watch for total widths being **equal** with only `nf` differing — a parameter dump looks fine and the matching is not |
| `mirror_unit_mismatch` | a ratio made by changing finger width matches far worse than one made from identical unit devices, because edge effects, LOD and WPE no longer cancel |
| `mirror_ratio_awkward` | a ratio that is not a ratio of small integers cannot be laid out as unit devices |
| `min_length_analog` | short channels: poor gds so low intrinsic gain, worse matching, more flicker noise |
| `floating_gate`, `open_terminal` | wiring mistakes that often still simulate plausibly |
| `bulk_tie` | body effect and headroom — but frequently deliberate in a triple-well design |
| `asymmetric_loading` | expected in a single-ended-output stage, a real problem in a fully differential one |

## Treat findings as questions, not verdicts

Real circuits contain deliberate asymmetries for good reasons. Put each finding
to the designer in their terms — what it is, why it matters, and what you would
want to know before calling it a problem. Do not "fix" anything on the strength
of a finding alone.

If the result says `exact: false`, the review is built on an OCR read. Say so
and do not act on the numbers.

## Going deeper

```
get_instance("demo_lib", "ota_5t", "M1")   # every CDF parameter
get_hierarchy("demo_lib", "top")           # the tree, depth-capped
get_layout("demo_lib", "ota_5t")           # instances, boundary, shape counts
get_symbol("demo_lib", "ota_5t")           # what a parent sees
```

`get_schematic` returns the raw netlist if you want it, paginated at 40 lines.

## Analog judgement worth stating out loud

These are trade-offs, not rules. Name the trade rather than quietly picking.

- **Length.** Minimum length is rarely right for an analog device in a
  deep-submicron node. Current mirrors and differential pairs usually want
  several times `Lmin`; switches want minimum.
- **Fingers.** Changing finger count at constant total width changes
  parasitics and matching, not `gm`. Keep fingers identical between a mirror's
  reference and output branches.
- **Multiplicity.** Prefer `m` over one very wide device when ratios matter: a
  1:4 mirror of four identical units matches far better than one device four
  times as wide.
- **Flavour.** LVT buys headroom and `gm/Id` at the cost of leakage and
  matching. Standard VT is the default for mirrors and references.
- **Operating point.** `gm/Id` is the dial: roughly 15–20 /V for a low-noise
  input pair, 5–10 /V where speed or headroom dominates.
