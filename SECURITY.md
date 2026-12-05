# Security, NDA and company policy

## Read this before connecting anything to a cloud model

This tool reads the screen of a machine that very likely holds **PDK data and
design data under NDA**. A foundry PDK licence and a typical employment
agreement both place hard limits on where that data may go. Sending a
screenshot of a schematic, a netlist dump, or a `.cdsinit` to a third-party API
may breach either, regardless of the provider's data-retention promises.

**That decision is not this project's to make, and it is not the agent's
either.** Before you point an agent at a production machine:

1. Read your employer's policy on third-party AI services, in its current form.
2. Check your PDK licence for restrictions on disclosure of PDK contents —
   device names, model parameters and CDF structures are often covered.
3. Ask whoever owns that decision where you work, in writing.

If the answer is "no cloud", this still works: the MCP server is a local Python
process and is deliberately **model-backend agnostic**. Point it at a locally
hosted model and no design data leaves your network.

## The PDK boundary

Declare where the foundry kit is installed and the tool will not read inside
it:

```
declare_pdk(["/opt/pdk/<your kit>"])
```

One rule follows, and exactly one:

> **The contents of a file under a declared root are never returned to the
> session.**

That holds across every read path the server has — the pixel channel's file
read, the SKILL `ag_cat`, and the remote shell — because all three consult the
boundary before anything is typed. A channel added later inherits it by using
those same primitives. The refusal happens *before* a keystroke is sent, which
is asserted in the tests rather than claimed here.

**Everything else is unrestricted, deliberately.** Attach a PDK path to any
tool that needs one: a model file to `gmid_characterise`, `pvt_script` or
`monte_carlo_script`, a rule deck to `drc_run`. The simulator reads it inside
the simulator, where that belongs.

The PDK itself yields nothing. The simulation produces the results — Spectre
computes, Maestro runs it and collects the outputs — and a gm/ID table, an
operating point, a DRC report or a corner sweep is an ordinary result with no
restriction attached. A tool that quarantined results because a foundry model
was attached to the run would be useless for the sizing and verification work
it exists to do.

`pdk_report()` lists every PDK path handed to a simulator without being opened,
and every read that was refused. It is meant to be shown in a design review.

### What this is not

This stops an **agent** from reading inside the PDK: by accident, through a
confused instruction, or because a plausible-looking path appeared in a log.
That is the realistic failure and it is the one this addresses.

It is **not** a cryptographic boundary, and describing it to a foundry as one
would be worse than not having it. Anyone with a shell on that machine can
read whatever their account can read; this changes no file permissions and
does not try to. The shell check refuses any command that *mentions* a
declared root rather than parsing the command, so a path assembled at runtime
is not caught — `tests/test_pdk.py` asserts that limit explicitly so nobody
reads the suite and concludes otherwise. In a commercial deployment this sits
alongside filesystem ACLs, not instead of them.

Until a root is declared, nothing is declared and nothing is refused. The
report says so plainly rather than implying a protection that is not on.

`tests/test_pdk.py` is written to be handed to a CAD team or a foundry and run
by them. It takes under a second.

## What this repository must never contain

- PDK files, device models, techfiles, `display.drf`, CDF definitions
- Real library, cell, net or instance names from a production design
- Screenshots of a real Virtuoso session
- `.cdsinit`, `cds.lib` or site configuration from a real site

Everything in `examples/` is invented. If you contribute, keep it that way —
and check your screenshots before attaching them to an issue. The pixel channel
renders design data as coloured blocks, which are not human-readable but are
**trivially decodable**, so a screenshot of the AGENT_PX window is as sensitive
as the text it carries.

## What the tool does and does not do

**Does:**

- Connects to a VNC server you name, with a password from `$VNC_PASSWORD`.
- Types into windows you have calibrated, on a desktop you already had access to.
- Writes two files on the remote box, under `~/.bifrost` by default.
- Keeps a local journal of everything it did, at
  `~/.config/bifrost-mcp/session.jsonl`.

**Does not:**

- Store the VNC password. It is read from the environment at connect time and
  never written to the config file. There is a test for this.
- Delete anything. `skill/agent.il` contains no delete calls, a test fails the
  build if one appears, and the server refuses to type one.
- Write outside the allowlisted scratch library (`agent_scratch` by default).
- Escalate privileges. It has exactly the access your VNC session already had.

## Threat model, honestly stated

This is a **safety** tool, not a security boundary. The allowlist and the
forbidden-substring filter exist to stop a confused agent doing damage by
accident. They are not designed to resist a determined adversary with control
of the model's output, and you should not deploy it as though they were.

The real boundaries are the ones your IT already has: the account's filesystem
permissions, the library's write permissions, and your backups. Make sure the
account you run this under has no more access than it needs, and make sure the
design data is in version control or has a snapshot before you start.

Name injection is defended properly: library, cell, view, instance and
parameter names must match `[A-Za-z0-9_][A-Za-z0-9_.$-]*`, so a crafted name
cannot close a SKILL string and append an expression. Paths are shell-quoted,
with expansion allowed only for `~` and `$VAR` in otherwise-safe strings.

## Reporting a vulnerability

Open a GitHub issue for anything that is not itself sensitive. For something
that is, use GitHub's private vulnerability reporting on the repository.

Please do not include real design data, PDK content, or screenshots of a
production session in a report — a redacted reproduction is always enough.
