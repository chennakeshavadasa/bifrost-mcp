# Troubleshooting

Start with `status()`. It reports what is connected, what is calibrated, and
what to do next.

## Nothing I type arrives

**Focus-follows-mouse.** On mwm, CDE, most stock EDA window managers, and a bare
X server with no window manager, keystrokes go to whatever window the pointer is
over. The server restores focus before typing, but a stray `vnc_click` elsewhere
will move it. Click the target point and retry.

**The point is in the wrong window.** Check `list_calibration` against a fresh
screenshot. If the screenshot was scaled and you typed its coordinates directly,
they are wrong by that factor — use `space="image"`.

**A modal dialog is swallowing input.** Take a *full* screenshot. This looks
exactly like a slow machine.

## "no signal bar with nonce ... within Ns"

The shell did not answer. In order of likelihood:

1. **The window is partly off screen.** A terminal prints at its bottom line; if
   that line is outside the framebuffer it cannot be read. `set_region` refuses
   such a region — if you set it before that check existed, set it again.
2. **The shell is wedged inside a heredoc** because a terminator was mangled.
   The upload path recovers from this automatically; if you hit it by hand,
   `vnc_key("ctrl-c")`.
3. **The shell is not POSIX.** `terminal_prepare` starts a nested
   `bash --noprofile --norc`, but if bash is absent and the login shell is tcsh,
   the helper definitions are rejected. Install bash or set a POSIX login shell.
4. **The font is too small to resolve cells.** Unlikely in a terminal, but a
   sub-pixel-antialiased 4-point font can blur a one-cell block.

## Reads come back as `ocr`

The pixel channel is not calibrated, or the window moved. Re-run
`locate_pixel_window` then `calibrate_pixel_channel`. Until then, **do not write
anything based on what you read** — OCR output is not exact, and the result says
so.

## "sync row wrong in N/200 cells"

The AGENT_PX window moved, was resized, had its font changed, or something is
drawn on top of it. Re-calibrate. This is the check doing its job: without it
the frame would decode into plausible-looking rubbish.

## "palette entries A and B differ by only N in RGB"

The terminal's colour scheme has two colours too close to tell apart. Either fix
the scheme (a plain black background with stock ANSI colours is ideal) or call
`calibrate_pixel_channel(bits=2)`, which uses four widely separated colours at
the cost of half the throughput.

## "checksum mismatch ... it was NOT evaluated"

A keystroke was lost on the way to the CIW. Nothing was changed — that is the
whole point of the checksum. Raise `typing.key_delay_s` in the config (0.012 is
the default; 0.03–0.05 suits a congested VPN) and retry.

## A write came back as MISMATCH

The database does not hold the value you asked for. This is the check doing its
job rather than a bug in it. The usual cause is the device's CDF callback: many
PDKs derive the visible parameters from each other, so setting total width when
fingers are fixed gets clamped to a legal step, and setting a length outside the
device's allowed range is overridden silently.

Read the `before`, `after` and `verification` lines together, call
`get_instance` to see the whole parameter set, and decide which parameter you
actually meant to change. **Do not report the change as made.**

`unverified` is different: the write may well have worked, but the two values
could not be compared — often because one of them uses a bare `M`, which means
milli to Spectre and mega to some CDF forms. Guessing there would turn a
thousandfold error into a silent pass, so it refuses to. Re-read the instance
and look.

## verify_ciw says NOT confirmed

The probe was typed and nothing evaluated it within the timeout. Either point
`ciw_input` is on the wrong window, Virtuoso is busy, or a dialog is blocking
it. Take a full screenshot before doing anything else — and note that the probe
has already been typed wherever that point is, so if it was a text editor, there
is now a line of SKILL in someone's file.

## Uploads keep failing a chunk

Lower `upload.chunk_lines` (default 40) so a retry costs less, and raise
`typing.key_delay_s`. If a chunk fails repeatedly at any speed, check whether
the terminal is dropping characters for another reason — a `watch` loop in the
same window, or a screensaver repainting over it.

## The link keeps dropping

`vnc_reconnect` retries with backoff and calibration survives. If the VPN drops
regularly, raise `connection.retries` and `connection.backoff_max_s`. Uploads
resume from the last verified chunk rather than starting over.

## Virtuoso is busy and everything times out

Raise `timeout_s` on the call. A long `schCheck` on a big hierarchy can take
minutes. For simulations use `run_ocean`, which detaches — running a sim inside
the CIW blocks the only input channel for as long as it takes, and a blocked CIW
is indistinguishable from a crashed one over VNC.

## It is all too slow

It is typing. Rough numbers: two minutes to bootstrap `agent.il`, about a second
per SKILL call, five kilobytes per exact read. To go faster:

- Make AGENT_PX bigger with a smaller font — throughput is cells per frame.
- Lower `typing.key_delay_s` on a LAN; 0.004 is usually fine.
- Keep results small. Filter in SKILL rather than dumping and filtering locally.
- Write large results to a file and read specific pages.

If you have shell access to the machine, use skillbridge instead. This project
is for when you do not.
