---
description: Read a schematic as a circuit and review it for the mistakes that cost silicon
argument-hint: <library> <cell> [view]
---

Review `$ARGUMENTS`.

1. `analyse_circuit` first — report what the circuit *is*: how many devices,
   which are differential pairs, which are current mirrors and at what ratios,
   any cascodes, what the supplies and bias nets are.
2. `review_schematic` — then go through the findings.

For each finding, give the user: what it is, why it matters in their terms, and
what you would want to know before calling it a real problem. **Treat every
finding as a question, not a verdict** — real circuits contain deliberate
asymmetries for good reasons.

Lead with anything at `high`. If there are none, say so plainly rather than
padding the answer with the `medium` items.

If the result says `exact: false`, the review is built on an OCR read. Say so
and do not act on the numbers — fix the pixel channel first.

Do not change anything. This is a read.
