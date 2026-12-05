# Getting started

A first session, end to end, with what to expect at each step and what to do
when a step does not go as described.

Read [concepts.md](concepts.md) first if you want to know *why* any of this
works the way it does. This page is the what.

## Before you start

**Check your employer's policy on third-party AI services.** This tool reads
the screen of a machine that holds design data, and probably PDK data, under
NDA. That decision is not the tool's to make and not the agent's. If the
answer is "nothing to a cloud service", this still works: the MCP server is a
local process and is deliberately model-backend agnostic. Point it at a
locally hosted model and nothing leaves your network.

You need:

- a VNC desktop you can reach, with Virtuoso running on it
- an xterm somewhere on that desktop, or the ability to open one
- the CIW visible
- a scratch library you are willing to let an agent write to
- `VNC_PASSWORD` in the environment — it is never read from a file

You do **not** need SSH, file transfer, a clipboard, or anything installed on
the EDA machine. If you happen to have those, the tool will find and use
them, and everything will be faster. See [transports](concepts.md#transports).

## Install

```bash
pip install -e "./server[dev,ocr]"      # add ,ssh for the SSH transport
```

Then either register the MCP server with your client, or install the plugin
in `plugin/`, which registers it and brings the skills and `/bf-*` commands
with it.

## The first session

`/bf-setup` walks through all of this. What follows is what it does, so you
can tell whether it is going well.

### 1. Connect

```
vnc_connect("eda-desktop", 5901)
```

The session is **shared**: your own viewer stays connected and you will see
every keystroke the agent sends, live. That is deliberate. Watch the first
session.

### 2. Look at the screen

```
vnc_screenshot()
```

The agent should describe what it can see before it clicks anything. If it
cannot find an xterm or the CIW, that is the moment to fix the desktop
layout, not after something has been typed into the wrong window.

### 3. Point at the terminal

```
set_point("terminal", x, y)
terminal_prepare
```

`terminal_prepare` works out which shell is there and what utilities exist
(`base64`, `md5sum`, `cksum`, maybe `watch`). It types nothing into Virtuoso.

### 4. Bootstrap

```
skill_bootstrap
```

This types two files onto the machine, one base64 character at a time,
checksumming each chunk. **It takes a few minutes**, and the agent should
warn you before starting it. Nothing touches Virtuoso yet. A file already
there with the same checksum is left alone, so a second run is quick.

### 5. Calibrate the read channel

```
locate_pixel_window
calibrate_pixel_channel
```

This finds the helper window and learns its cell geometry and palette. After
this, reads are byte-exact rather than OCR guesses.

If decoding keeps failing, try `calibrate_pixel_channel(bits=2)` — an unusual
terminal colour scheme can make sixteen colours ambiguous.

### 6. Point at the CIW, and prove it

```
set_point("ciw_input", x, y)
verify_ciw
```

**Do not skip `verify_ciw`.** It proves that window really evaluates SKILL.
SKILL typed into a text editor lands silently in somebody's file.

### 7. Load, and ping

```
load_skill
skill_run("ag_ping()")
virtuoso_version
profile_save("eda-desktop")
```

`virtuoso_version` is worth recording: several SKILL calls changed signature
between IC6.1.8 and IC23.1, and knowing the release turns a later mystery
into a known issue. `profile_save` means the next session skips steps 3 to 6.

### 8. Declare the PDK

```
declare_pdk(["/opt/pdk/<your kit>"])
```

From then on the contents of a file under that root are never read back, on
any channel. Paths are still attached to simulators freely. See
[the PDK boundary](concepts.md#the-pdk-boundary).

### 9. Find the fast channels

```
probe_transports()
```

Measures what your site actually allows. Start here if anything feels slow.

## Your first real task

```
/bf-review <library> <cell>
```

Reads the cell, reports what the circuit *is* — differential pairs, current
mirrors and their ratios, cascodes — and then what is probably wrong with it,
ranked, each finding with the reason it matters.

Nothing is written. Reviewing is a read.

When you want to change something, `/bf-size` proposes changes with **what
gets worse** attached to each, and applies them as a transaction that rolls
back entirely if any single write fails.

## When something goes wrong

| What you see | What it usually is |
|---|---|
| A call times out | A modal dialog. `list_dialogs()` — it asks X, not the screen, and works while the CIW is frozen. |
| Reads come back as `ocr` | The pixel channel is not calibrated, or the window moved. Re-run `locate_pixel_window` then `calibrate_pixel_channel`. |
| Checksum mismatch | Virtuoso refused a damaged expression and changed nothing. Raise `typing.key_delay_s`. |
| Nothing you type arrives | Focus-follows-mouse. `vnc_click` the target and retry. |
| A simulation produces nothing for ages | Check `check_sim_log` for `waiting for licence`. A queued run is not a hung run — do not start another. |
| Everything is slow | `probe_transports()`. The pixel channel is the floor, not the only option. |

[troubleshooting.md](troubleshooting.md) goes further.

## What to read next

- [concepts.md](concepts.md) — why it works this way
- [tools.md](tools.md) — all 141 tools
- [configuration.md](configuration.md) — every setting
- [architecture.md](architecture.md) — the shape of the code
- [manual-test-checklist.md](manual-test-checklist.md) — **validating against a
  real Virtuoso, which has not been done yet**
