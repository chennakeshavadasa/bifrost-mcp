# Concepts

Why this tool is shaped the way it is. Every odd decision here is a
consequence of one constraint or one failure mode, and this page names which.

## The constraint

A locked-down EDA environment gives you a VNC desktop and nothing else. No
SSH, no file transfer, clipboard disabled by policy, nothing installable on
the server. The only channels are **keystrokes in** and **screen pixels out**.

Everything unusual below follows from that. It is the floor, not the ceiling:
a site that allows more gets more, through the same tool.

## Exact reads

Reading the screen with OCR and acting on what it says is not good enough.
An OCR run that turns `l=150n` into `1=15Bn` looks entirely plausible, and a
plausible wrong number written into somebody's design is worse than a crash,
because nothing reports it.

So bytes come back **painted as coloured terminal cells**. A small POSIX
shell script on the EDA box renders a file as blocks of colour at 4, 2 or 1
bits per cell; the server decodes them out of the raw framebuffer and checks
the result against a POSIX `cksum` the box computed. A frame that fails its
CRC is retried, not used.

Two details worth knowing:

- **3 bits per cell does not divide a byte** and silently truncates. The code
  permits 1, 2 and 4 only, and enforces it.
- The window is found by **self-locating signal bars** — a coloured prefix,
  nibble cells, a magenta suffix — so the channel needs no calibration to
  bootstrap itself.

Every result says which channel produced it. A number read exactly and a
number read by OCR are different kinds of fact, and a result that cannot say
which it is cannot be checked.

## Typed writes

Everything that goes the other way is typed, one character at a time, and
every SKILL expression carries an **Adler-32 checksum** computed on both
ends — zlib here, hand-rolled in SKILL there, without modulo or bit
operations so it behaves the same across releases. A damaged expression is
refused by Virtuoso rather than executed.

That matters because a SKILL expression that lost a character can still be
valid SKILL, and still mean something — just not what was sent.

## Transports

The pixel channel needs nothing opened, which is why it is the floor. It is
also slow. Capability and transport are separate concerns: *what* the agent
asks for never changes, only how the bytes move.

| Channel | Gives | Needs | Speed |
|---|---|---|---|
| shared filesystem | read, write | a directory both machines mount | local |
| SSH · SFTP | all three | SSH opened for the account | ~20 MB/s |
| TCP relay | all three, and SKILL | a TCP port open to the server; off until you ask (`docs/tcp-relay.md`) | network speed |
| clipboard | read | the VNC server forwarding cut text | fast |
| VNC pixel channel | all three | nothing | ~50 kB/s on text (test rig) |

Try the **share** first. An EDA shop almost always has one — `/proj`,
`/home` — mounted on the designer's workstation already, which makes it the
one fast channel that needs nobody's permission: the access exists and is
simply not being used.

Nothing is assumed. `probe_transports` writes a nonce on the far side and
checks it comes back *exactly*. A local path holding a file of the right name
and the wrong contents is rejected — a stale copy would otherwise be read
instead of the real result for a whole session, silently.

**Nothing about the guarantees changes with the channel**: writes verified by
readback, the PDK boundary before any read, the stop flag, and a result that
names the transport behind it. Only the speed differs. The rate limit guards
only the shared desktop (VNC typing and clicks), against a runaway loop; it
would slow the fast channels for no gain, and 0 turns it off.

## The PDK boundary

One rule, and the module refuses to grow a second:

> The contents of a file under a declared PDK root are never returned.

A PDK path is **attached** to whatever needs it — a model file to a Spectre
run, a rule deck to Calibre. The simulator reads it, inside the simulator,
where that belongs.

The PDK itself produces nothing. The simulation does: Spectre computes,
Maestro runs it and collects the results. A gm/ID table, an operating point,
a DRC report is an ordinary result with no restriction attached. A tool that
quarantined results because a foundry model was attached to the run would be
useless for the work it exists to do.

The check sits on `Guard`, which every component that can read already holds,
so a channel added later inherits it rather than having to remember.

**What this is not:** a cryptographic boundary. Anyone with a shell reads what
their account can read. This stops an *agent* from wandering into the PDK, and
records every refusal. Describing it as more than that to a foundry would be
worse than not having it.

## Transactions

A differential pair with one side resized is worse than one that was never
touched: it looks finished and it is broken.

So edits are staged and applied together. `tx_begin` snapshots every device
(read through the schematic mirror, checked against Virtuoso), `tx_stage`
queues changes, `tx_diff` is what you show the designer, and `tx_commit`
applies them. With agent.il 1.5.0 the commit is one SKILL call
(`ag_txCommit`): Virtuoso refuses the plan, writing nothing, if a value
changed since `tx_begin` or the cell has unsaved edits; otherwise it sets
every value, reads every one back once all callbacks have run, and saves once,
or puts every value back. With an older agent.il each change is written and
read back in turn, and everything already applied is put back if any single
write fails. A plan that would leave a matched differential pair mismatched
is refused unless `allow_unmatched=true`. If a commit returns `clean: false`
the cell is in a mixed state and needs a person.
[docs/transactions.md](transactions.md) has the details.

## Verification in tiers

Each tier stands on one already checked, so a failure is localised to one
tier rather than the whole design.

1. **Checks** — `check_schematic` (Virtuoso's own `schCheck`: unconnected
   nets, floating pins) then `review_schematic` (what `schCheck` has no
   opinion about: a mismatched pair, a mirror ratio built the wrong way, a
   minimum-length device in a current source)
2. **Operating point** — every device's region and gm/ID. The tier most often
   skipped and the one that most often explains everything above it: **a
   differential pair in triode makes every AC number fiction, and nothing in
   the AC result says so.**
3. **Run health** — converged? settled? queued for a licence?
4. **Block alone** — gain, bandwidth, margins
5. **Did it help?** — against an earlier label
6. **Layout** — DRC and LVS

Pass `block=` to each and the **ledger** records it: `verification_status`
then says how far a block is verified and flags any result standing on a tier
that was never cleared.

## Evidence, not verdicts

Every finding is phrased as a question, because a deliberate asymmetry is a
normal thing to find in a working circuit. Every sizing proposal names **what
gets worse**, because in analog design nothing improves alone and a proposal
without its cost is advice a designer cannot use. Every yield is quoted with
its lower bound, because 200 of 200 passing supports about 98.5 % at 95 %
confidence, not 100 %.

`audit_export` writes the record: each decision with its reason, numbers
attributed to the file they came from, and a replay script — the same changes
as plain SKILL, one call per line, each with its previous value in a comment,
so the work can be reviewed, reproduced or undone by someone without this
tool.

## What is deliberately absent

An **optimiser pointed at an unverified circuit** will find a sizing that
exploits a modelling artefact. So the optimiser exists, is fenced behind the
ledger, only moves variables the designer bounded, and ends in a proposal —
never a write.

**Nothing deletes anything.** `agent.il` contains no delete calls and the
server refuses to type one.
