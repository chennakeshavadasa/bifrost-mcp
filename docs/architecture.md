# Architecture

![architecture](architecture.svg)

## The constraint this is built to survive

The floor case is one channel: RFB. Keystrokes and pointer events in,
framebuffer out. No shell, no file transfer, clipboard disabled by policy.
Nothing may be installed on the EDA server, which is a stock RHEL-like box
with `xterm`, `bash` and coreutils.

Every design decision below follows from that, and the floor is where the
hard parts come from -- the colour codec, the typed uploads, the checksum on
every expression.

It is the floor, not the ceiling. A site that can open SSH, or leave the VNC
server's cut text forwarding on, gets those channels instead and the same
tool runs thousands of times faster over them. Capability and transport are
separate: what the agent asks for does not change, only how the bytes move.
Nothing is assumed about which channels exist -- `probe_transports` measures.

What does not vary with the channel is everything that makes a result
checkable: writes verified by readback, the PDK boundary consulted before any
read, the stop flag, and a result that names the transport that produced it.
The rate limit is the exception, on purpose: it guards the shared desktop
against a runaway loop, so it counts VNC typing and clicks and nothing else.

## Layers

```
server/src/bifrost_mcp/
  server.py        MCP tools; turns exceptions into advice
  session.py       ties it together; bootstrap; transport selection
  transport.py     capability vs channel; which one serves what
  sshlink.py       SSH, SFTP and SCP: the fast channel, verified
  tcprelay.py      the TCP relay: TLS, pinned certificate, token; off until asked
  relay.py         SKILL through two pipes, over SSH or the TCP relay
  clipboard.py     RFB cut text as a read channel, where it is on
  pdk.py           the PDK boundary: attached by path, never opened
  ciw.py           the SKILL call protocol and the typed verbs
  pixel.py         exact reads: calibrate, paint, decode, reassemble
  terminal.py      the typed shell: prepare, query, upload
  shell.py         exact command execution and its read-only allowlist
  colorchan.py     the codec: cksum, symbols, geometry, palette
  vnc.py           RFB: locking, reconnect, capture, typing, cut text
  dialogs.py       modal forms, found from X rather than from pixels
  licenses.py      lmstat, and telling a queued run from a hung one
  guard.py         stop flag, rate limit, allowlist, content filter
  keymap.py        what may be typed at all
  skillcheck.py    static checks on SKILL before it is sent
  assets.py        finding and stripping the SKILL sources
  remote.py        the shell snippets that get typed
  config.py        calibration and settings that survive restarts
  journal.py       a local audit log
  ocr.py           the convenience channel, clearly labelled
  topology.py      the netlist as a circuit: pairs, mirrors, cascodes
  review.py        ranked findings, each with why it matters
  options.py       topology candidates for a spec (H3)
  sizing.py        proposals, sweeps and Pareto ranking
  gmid.py          characterise a device, size from the table
  transaction.py   all-or-nothing edits, in one call (ag_txCommit)
  testbench.py     benches planned, built by SKILL and read back (H2)
  ocean.py         generated OCEAN and the exact results table
  corners.py       PVT grids and Monte Carlo, with yield bounds
  psf.py           PSF ASCII, measurements and spec checks
  opcheck.py       regions, gm/ID against plan, the H4 rules
  simcheck.py      run health: converged, settled, queued?
  physver.py       Calibre DRC and LVS through the shell
  maestro.py       an ADE Assembler setup, read and run
  optimiser.py     fenced fine-tuning that ends in a proposal
  mission.py       a sizing job run on a thread, stopping to ask
  tiers.py         the verification ledger and the system model
  rejection.py     CMRR and PSRR from one bench
  audit.py         decisions, evidence, and a replayable script
  verify.py        readback verification of writes
  cli.py           the command line
  errors.py        errors that say what to do next
  instructions.py  what the server tells a client about itself
```

## Decisions worth knowing about

**Type SKILL, do not click.** The schematic GUI over VNC is slow and
unverifiable. One typed line per action is fast, checksummable and reviewable,
and it leaves a journal that replays.

**The session is shared.** `VNCDoToolFactory.shared` is True, so the designer's
own viewer stays connected and they watch everything live. This is the single
most useful safety feature here, and it is free.

**The cursor is not composited.** Requesting the Cursor pseudo-encoding stops
the server painting the pointer into the framebuffer. Without it, a pointer
resting over the output window corrupts the pixels underneath — fatal for the
exact channel.

**Parking the pointer must not steal focus.** On a focus-follows-mouse desktop —
mwm, CDE, most stock EDA window managers, and a bare X server with no window
manager at all — moving the pointer off a window redirects every later keystroke
to the root window. So the pointer parks on the *last point clicked*, which is
inside the window being typed into and never the window being read from; and
before any typing, focus is quietly restored. Both of these were found by
watching keystrokes vanish on the test rig.

**Refreshes are bounded.** vncdotool's `captureRegion` still requests a full
framebuffer update — megabytes per screenshot over a VPN. `RegionClient` adds a
rectangle-limited, non-incremental refresh, so a read costs only the region.
Non-incremental matters: an incremental request on a static screen never
returns.

**Protocol methods return the client.** `ThreadedVNCClientProxy` chains every
call onto the factory's connection Deferred and keeps the last result as the
protocol object for the next call. Any method added to the client therefore has
to fire with `self`; data comes back by reading `proxy.protocol` attributes
after a synchronous refresh, which is safe because RFB only sends updates that
were asked for.

**Off-screen regions are an error, not a crop.** A window hanging off the bottom
of the screen keeps printing, but at its bottom line — which is exactly the part
that is not in the framebuffer. Silently cropping turns that into an
unexplained timeout half an hour later. `capture()` refuses instead and says
what to do.

**The remote side does the waiting.** "Wait until this token appears in the
file, then paint it" costs one round trip. Polling the screen every few hundred
milliseconds costs dozens, each a full region transfer across the VPN.

**Verification lives on whichever side is cheaper.** The remote box computes
checksums; the laptop compares them. Reading a 32-character md5 off the screen
exactly, through coloured cells, is easier than making OCR read hex reliably —
and it works before anything has been uploaded.

## Optional direct mode

If you have SSH to the machine running Virtuoso, you do not need a different
tool: `configure_ssh` points this one at it and SFTP carries files and results
at socket speed, with the same guarantees. Install it with the `ssh` extra.

If you would rather drive SKILL over a real IPC socket,
[skillbridge](https://github.com/unihd-cag/skillbridge) does that well and the
`direct` extra installs it. What this project adds above any transport —
circuit recognition, review, transactional edits, the verification ledger, the
PDK boundary — is the part that does not come from the channel.
