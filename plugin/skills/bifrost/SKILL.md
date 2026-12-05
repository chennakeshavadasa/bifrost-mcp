---
name: bifrost
description: Connect to and operate a Cadence Virtuoso session over a VNC-only link - first-run calibration, bootstrapping the SKILL, the remote shell, safety rules and what to do when something stops responding. Use whenever the task involves Virtuoso, SKILL, the CIW, an EDA machine reachable only through VNC, or when any bifrost tool reports it is not connected or not calibrated.
---

# Driving Virtuoso over VNC

The floor is a VNC desktop: keystrokes and mouse events in, screen pixels
out, with no shell, file transfer or clipboard assumed. Everything here works
on that floor. Where a site also allows a shared filesystem, SSH or the VNC
clipboard, `probe_transports` measures them and the same tools run faster over
them (the `virtuoso-transports` skill); the rules below hold on every channel.

Do not drive the schematic editor by clicking. Type SKILL into the CIW and read
results back from a file a terminal displays. Clicking is for modal dialogs and
for ADE/ViVA, nothing else.

## Two channels, and only one of them is trustworthy

Every result says which it came from:

| Channel | What it is | Trust |
|---|---|---|
| `pixel(4b,2f)` | bytes painted as coloured terminal cells, CRC-checked | exact |
| `ocr` | tesseract on a screenshot | indicative only |

**Never write a value into a design based on something you only read via OCR.**
Re-read it exactly first. An OCR run that turns `l=150n` into `1=15Bn` looks
exactly like the truth at the point of use.

## First run

`status()` always names the next step. In order:

1. `vnc_connect`
2. `vnc_screenshot` — look at the desktop
3. `set_point("terminal", x, y)` — inside any xterm
4. `terminal_prepare`
5. `skill_bootstrap` — types ag_px.sh and agent.il onto the box. A few minutes;
   nothing touches Virtuoso yet.
6. `locate_pixel_window` — finds AGENT_PX automatically
7. `calibrate_pixel_channel`
8. `set_point("ciw_input", x, y)` — the CIW command line
9. `verify_ciw` — proves that window really evaluates SKILL. Worth the ten
   seconds: SKILL typed into a text editor lands in someone's file.
10. `load_skill` — the first thing that touches Virtuoso
11. `skill_run("ag_ping()")`

If a screenshot came back scaled, pass `space="image"` to `set_point` and
`set_region` with the coordinates you read off it. Getting this wrong puts
clicks in the wrong window, and the symptom — nothing happens — looks like a
dead link.

Working across several machines? Calibration belongs to one desktop layout:
`profile_save("eda01")`, then `profile_use("eda02")` and reconnect.

## There is a real shell on that machine

`shell_run` returns stdout, stderr and the exit status **byte-exact**:

```
shell_run("sos status -r ota_2stage")
shell_run("grep -c ERROR /proj/run/sim.log")
shell_capture("strmout -templateFile strmout.il", "/tmp/gds.log", confirm=true)
```

Reading commands — `ls`, `cat`, `grep`, `find`, `md5sum`, and chains of them —
run straight away. Anything else needs `confirm=true`, and you should say what
it will change first. A short list (`rm -rf`, `mkfs`, `dd if=`, `shutdown`) is
refused whatever you pass. Use `shell_capture` for anything slow or chatty.

## SKILL you have not used this session: look it up first

Names, signatures and argument orders differ between releases, and memory is
not evidence. The documentation installed with this Virtuoso is:
`skill_doc_info()` once, then `skill_find("dbOpenCell")` for the exact syntax
(`loaded: false` means documented but not defined here), `skill_doc(name)` for
what each argument means, and `skill_doc_search("phrase")` for a concept. A
miss in `fuzzy` mode is not proof of absence: try `prefix`, a shorter stem, or
`in_descriptions=true`.

## A new Virtuoso release: self-test first

`virtuoso_version` says whether this release has a compatibility record; with
none, run `/bf-selftest`. A call refused `[skill_unsupported]` cannot work here.

## Safety

The designer is watching: the session is shared, so every keystroke you send
appears on their screen live. Work in a way that reads clearly from across a
room — one action at a time, and say what you are about to do before you do it.

- **Writes go to a scratch library.** The allowlist defaults to
  `agent_scratch`. `copy_cell` brings a cell in; work there; hand the result
  back. Do not widen the allowlist to a production or PDK library unless asked
  to in so many words.
- **Mutating tools need `confirm=true`.** Say plainly what will change, in
  which cell, from what to what.
- `set_dry_run(true)` makes every write report what it would have done.
- `stop()` halts typing immediately.
- Nothing deletes anything. agent.il contains no delete calls and the server
  refuses to type one.

## The PDK is a black box

Ask early where the PDK is installed, and declare it:

```
declare_pdk(["/opt/pdk/<their kit>"])
```

From then on, **the contents of a file under that root are never read back** —
not by `cat_file`, not by `read_remote_file`, not through the shell. The
refusal happens before a keystroke is sent.

That is the whole restriction, and it is worth being precise about what it is
not. **Attach** a PDK path to any tool that needs it — a model file to
`gmid_characterise` or `pvt_script`, a rule deck to `drc_run`. The simulator
reads it where reading it belongs.

The PDK does not produce results; the simulation does. Spectre computes,
Maestro runs it and collects the outputs, and **what comes back is an ordinary
result with no restriction attached**: a gm/ID table, an operating point, a
DRC report, a corner sweep. Use them freely. Treating a result as contaminated
because a foundry model was attached to the run would break the sizing and
verification work this tool exists to do.

`pdk_report()` shows which PDK paths were handed to simulators without being
opened, and any read that was refused. Show it in a design review.

If the designer has not said where the PDK lives, nothing is declared and
nothing is refused. Say so rather than implying a protection that is not on.

## Version control (SOS)

If the design is under SOS, check before editing:

```
sos_status("<path>")
```

Editing a cellview somebody else holds is work that will be redone, and the
only cheap moment to find that out is before starting.

`sos_checkout` is dry-run by default and `-dryrun` is passed to SOS itself,
so what comes back is what SOS says it would do. **The exit code is not the
state**: `sos co` returns zero in several cases where nothing was locked, so
the state is read back afterwards and the result reports what is true.

`sos_checkin` needs explicit confirmation and a comment that means something —
"wip" is refused. Checking in says the work is finished, which is the
designer's statement to make, not yours. Ask before offering it.

## When something stops responding

- **A call times out — check for a dialog first.** `list_dialogs()`. A modal
  Virtuoso form blocks the CIW completely, and over VNC that is
  indistinguishable from a slow machine, so retrying types into a window that
  is not listening. This asks X what windows exist rather than reading the
  screen, and it keeps working while the CIW is frozen because a Virtuoso form
  is application-modal and the xterm is a different application. The timeout
  message already says whether it found one.
- **A simulation produces nothing for a long time — check the licence queue.**
  `check_sim_log` reports `waiting for licence` when the simulator is queued
  for a token rather than computing. A queued run makes no output and no
  error, so it looks exactly like a crash or a slow machine. When that is what
  it is: wait, do not kill it, and **do not start another** — a retry takes a
  second place in the queue behind the first and makes the wait longer for
  everyone. `license_status()` says how many are free and who is holding the
  rest, which turns "no licences" into something a person can act on.
- **Checksum mismatch.** Virtuoso refused a damaged expression and changed
  nothing. Raise `typing.key_delay_s` and retry.
- **Reads come back as `ocr`.** The pixel channel is not calibrated or the
  window moved. Re-run `locate_pixel_window` then `calibrate_pixel_channel`.
- **Decoding keeps failing.** `calibrate_pixel_channel(bits=2)` — an unusual
  terminal colour scheme can make 16 colours ambiguous.
- **Nothing you type arrives.** The pointer may have left the window on a
  focus-follows-mouse desktop. `vnc_click` the target point and retry.

### Answering a dialog

`close_dialog(id, confirm=true)` asks one to close, the way its own title-bar
button does — for an ordinary notice that is Cancel, and it commits nothing.
It reads the window list again afterwards, so it reports what happened rather
than what was asked for.

**It refuses outright on anything whose title mentions saving, replacing or
discarding, and you should too.** "Save changes before closing?" has no safe
automatic answer: cancelling loses the work as surely as answering No. Show
the designer what the dialog says and let them answer it.

For any other button, `list_dialogs` gives exact geometry, so a deliberate
`vnc_click` lands on the button it was aimed at instead of where a screenshot
suggested. Say which button you are about to press, and why, before pressing it.

## Before a cloud model sees any of this

Screen content from this machine may contain PDK and design data under NDA.
Check what your employer's policy actually says. The repository's SECURITY.md
covers it; if unsure, read it to the designer and let them decide.
