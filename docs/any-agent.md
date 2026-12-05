# Any agent, any model

Bifrost is a plugin for the agent you already use, not an agent of its own.
Its core is an MCP server, `bifrost-mcp`, and the Model Context Protocol is
model-neutral: any client that speaks MCP can call the 124 tools, whatever
model is behind it, from a cloud provider or running on your own hardware.

What every client gets, with nothing else installed:

- **The tools.** All 124, with their arguments and descriptions.
- **The server's own instructions.** On connect, the server tells the client
  what it is for, the order of a first session, and the rules (type SKILL,
  never click the schematic editor; `confirm=true` for any change; never act on
  an OCR read). Any model reads them.
- **Errors that say what to do next.** A refused or failed call returns the
  next step, so a model that has never seen Bifrost can recover.

What the packaging adds on top is the way of working: 8 skills and 15 `/bf-*`
commands. They are plain markdown, and three agents load them natively.

| Client | Tools | Skills | Commands | How |
|---|---|---|---|---|
| Claude Code | yes | yes | yes | the plugin in `plugin/` |
| Gemini CLI | yes | yes | yes | the extension in `gemini/` |
| Codex CLI | yes | yes | no | an MCP entry, and the skill folders |
| any other MCP client | yes | by hand | no | an MCP entry |

First, on the machine the agent runs on:

```bash
git clone https://github.com/chennakeshavadasa/bifrost-mcp
cd bifrost-mcp
pip install ./server          # add [ssh] for the SSH channel, [ocr] for the OCR fallback
export VNC_PASSWORD='...'     # read from the environment, never written to a file
```

## Claude Code

```bash
claude mcp add bifrost -- bifrost-mcp
```

or install the plugin in `plugin/`, which registers the server and adds the
skills and commands. Then `/bf-setup`.

## Gemini CLI

```bash
gemini extensions install ./gemini
```

The extension starts the same server, loads the same 8 skills, and gives the
same 15 commands (`/bf-setup`, `/bf-review`, ...). Gemini CLI passes only the
environment variables an extension declares, so the extension declares
`VNC_PASSWORD` as a sensitive setting: it asks for it on install and keeps it
in the system keychain (`gemini extensions config bifrost` changes it). Then
`/bf-setup`.

`gemini/` is generated from `plugin/` by `scripts/make_gemini.py`; never edit
it by hand. `tests/test_gemini.py` fails if the two drift apart.

## Codex CLI

In `~/.codex/config.toml`:

```toml
[mcp_servers.bifrost]
command = "bifrost-mcp"
env_vars = ["VNC_PASSWORD"]
```

`env_vars` passes the variable through from your shell. Codex reads skills in
the same `SKILL.md` format: copy the folders in `plugin/skills/` to where your
Codex installation loads skills from (see Codex's skills documentation). There
are no slash commands; ask in words ("set up the Virtuoso connection", "review
demo_lib ota_5t"), or paste a command's text from `plugin/commands/`.

## Any other MCP client

Most clients take an entry like this; the name of the top-level key and the
file it goes in differ between clients, so check yours:

```json
{
  "mcpServers": {
    "bifrost": {
      "command": "bifrost-mcp",
      "args": []
    }
  }
}
```

Start the client from a shell where `VNC_PASSWORD` is set, or use the client's
own way to pass an environment variable to a server. Do not write the password
into the file.

Without native skills, give the agent the procedure in its instructions file
(`AGENTS.md` or whatever your client reads), for example:

```
Before any Cadence Virtuoso task, read plugin/skills/bifrost/SKILL.md from the
bifrost-mcp checkout, and the skill in plugin/skills/ that matches the task.
```

## Choosing a model

Bifrost does not depend on the model; the work depends on the model's tool use.
A session is long and stateful: connect, calibrate, then dozens of calls, each
result read before the next. Models that are good at multi-step tool use do
well; the guards (checksums, readback, `confirm=true`, the scratch-library
allowlist, the stop flag) are there whichever model you pick.

Screen content and results from a design server can be covered by a
non-disclosure agreement. Use a model your employer has approved for that data:
a hosted model under an enterprise agreement, or one that runs on your own
hardware behind an MCP client.

## What has been checked

- The server and its instructions: by the unit tests, independent of client.
- The Claude Code plugin: `tests/test_plugin.py`.
- The Gemini CLI extension: `tests/test_gemini.py` checks that it matches the
  plugin, that the manifest launches the same server with the password taken
  from the environment, and that every command is valid TOML. It has not yet
  been installed into Gemini CLI by a test.
- Codex and other clients: the configuration above follows their published
  formats; not yet run end to end here.
