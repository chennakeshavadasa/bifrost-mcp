# Documentation

![architecture](architecture.png)

## Start here

| | |
|---|---|
| **[getting-started.md](getting-started.md)** | A first session, end to end, with what to expect at each step and what to do when it goes wrong. |
| **[concepts.md](concepts.md)** | Why the tool is shaped this way. Every odd decision traced to the constraint or the failure that caused it. |
| **[any-agent.md](any-agent.md)** | Claude Code, Gemini CLI, Codex or any MCP client, with any model: how to set each up. |

## Reference

| | |
|---|---|
| [tools.md](tools.md) | All 150 tools, grouped. Generated from the live registry. |
| [configuration.md](configuration.md) | Every setting and its default. Generated from the dataclasses. |
| [architecture.md](architecture.md) | The shape of the code, module by module. |
| [protocol.md](protocol.md) | The wire format: how bytes become coloured cells and back. |
| [calibration.md](calibration.md) | What calibration measures, and why it is measured rather than configured. |
| [relay.md](relay.md) | SKILL over SSH with nothing listening on the design server: how the relay works and fails safe. |
| [mirror.md](mirror.md) | The schematic mirror: each cell read is kept on the laptop and answered from there, checked against Virtuoso with one short call. |
| [transactions.md](transactions.md) | Edits that land together or not at all: the plan, checked and committed in one call, what Virtuoso refuses and why. |
| [missions.md](missions.md) | A sizing job handed over whole: the server runs its rounds, stops at checkpoints to ask, and ends in a proposal. |
| [tcp-relay.md](tcp-relay.md) | The TCP relay: a fast channel where SSH is closed, off until asked for; its safeguards and what it still is. |
| [selftest.md](selftest.md) | How Bifrost checks a Virtuoso release before relying on it, and what it refuses there. |

## When it misbehaves

| | |
|---|---|
| [troubleshooting.md](troubleshooting.md) | Symptoms and what they usually mean. |
| [manual-test-checklist.md](manual-test-checklist.md) | **Validating against a real Virtuoso.** Nothing here has run against a real CIW yet; this is the script for the first session that does. |

## Methodology and direction

| | |
|---|---|
| [design-flow.md](design-flow.md) | Design down, verify up: the flow this implements, with the tool behind each step and an honest note where nothing does yet. |
| [ngspice-backend.md](ngspice-backend.md) | A sketch of running the design layer on ngspice and an open PDK. |
| [../BACKLOG.md](../BACKLOG.md) | Every request made, with its status — including what was agreed and not built. |
| [../SECURITY.md](../SECURITY.md) | NDA, company policy, the PDK boundary, and an honest threat model. |

## Regenerating

Two files here are generated and will fail the build if edited by hand:

```bash
python3 docs/make_reference.py      # tools.md, configuration.md
python3 docs/make_architecture.py   # architecture.svg
rsvg-convert -w 2652 docs/architecture.svg -o docs/architecture.png
```

The README's two pictures, `readme-architecture.png` and
`readme-design-flow.png`, are the website's figures (made by the portfolio's
`scripts/gen-bifrost-figs.mjs`), rendered at twice their size with Chromium.
Render them again when those figures change.

The figure generator checks its own output before writing: no two boxes may
overlap, no arrow may be diagonal or shorter than 16px, and no label may be
wider than the box it sits in.
