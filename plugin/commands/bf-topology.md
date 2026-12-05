---
description: Get ranked topology candidates for a block spec, with what each costs, before any sizing
argument-hint: "<block> <spec: gain, swing, input CM, power, offset>"
---

Find the topology for `$ARGUMENTS`.

This comes **before** sizing. Sizing a topology that cannot meet a hard limit
is work spent on an answer that was ruled out before it started.

1. Collect the spec as numbers. Gain, output swing, input common-mode range,
   supply, power budget, offset. Ask for whatever is missing rather than
   assuming a value — the estimates are only as good as the limits given.
2. `topology_options` with that spec and the designer's `vdd`.
3. If the designer has their own process assumptions (intrinsic gain,
   overdrive, threshold), pass them as `assumptions`. Without them the numbers
   are generic, not the designer's process. Say so when you present them.

Present the candidates with all four parts each: why it fits, what it costs,
its risks, and what to verify first. Then give the structures that were **ruled
out** and the number that ruled each one out — a swing budget lost to stacked
overdrives is a more useful answer than a shortlist.

**The topology is the designer's call.** Show the candidates and stop. Do not
pick one, and do not start sizing.

When they choose, record it so the audit carries the reason:

```
choose_topology("<block>", "<their pick>", "<their reason>", alternatives=[...])
```

If they pick something not on the list, record that too. The list is first-order
and generic; a designer with a reason beats it.
