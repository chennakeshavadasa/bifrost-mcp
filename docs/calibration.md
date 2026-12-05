# Calibration

![calibration](calibration.gif)

Calibration teaches the server where things are on *this* desktop. It is stored
in `~/.config/bifrost-mcp/config.json` and survives restarts, so this is a
once-per-layout job rather than a once-per-session one.

## What has to be calibrated

| Name | Kind | What it is |
|---|---|---|
| `terminal` | point + region | an xterm used for file transfer |
| `pixel` | point + region | the AGENT_PX window carrying exact reads |
| `ciw_input` | point | the CIW command line |
| `output` | region | the AGENT_OUT window (human view, OCR fallback) |
| `ciw` | region | the CIW log area, for reading Virtuoso's own messages |

## Coordinates and scaled screenshots

`vnc_screenshot` downscales large screens, and the reply says by how much:

```json
{"full_size": [2560, 1600], "image_size": [1280, 800], "scale": 0.5,
 "coordinate_note": "..."}
```

Pass `space="image"` to `set_point` and `set_region` with the coordinates you
read off the picture and the server converts them. Getting this wrong puts
clicks in the wrong window, and the symptom — nothing happens — looks like a
dead link rather than a bad coordinate.

## The automatic part

`locate_pixel_window` makes AGENT_PX paint a dense red/green checkerboard across
its whole width and finds it in a full screenshot. Nothing else on a Virtuoso
desktop looks like that. The detected band is only the top eight rows — the rest
of the calibration frame is the palette ramp, which is neither red nor green —
so the full region is derived from the band's cell pitch and the terminal's own
`stty size`.

`calibrate_pixel_channel` then reads the frame properly and learns:

- **cell pitch and origin**, from the checkerboard's transitions. This works
  whatever font, border or window size is in play.
- **the real palette**, from sixteen solid rows. Users retheme their terminals;
  the stock xterm colours are only a starting guess. If two learned colours are
  closer than 24 in RGB the calibration is refused with a suggestion to drop to
  `bits=2`, rather than producing frames that decode wrongly.

The number of cells comes from the terminal's `stty size`, not from the region's
dimensions — a region may include a window border — and one row is held back for
the shell prompt.

## Window layout that works

- Make AGENT_PX as large as will fit, with a small font. Every character cell
  carries four bits, so a 200×52 grid at 7-point is about 4.9 kB per read while
  80×24 is 900 bytes.
- Keep every calibrated window **entirely on screen**. `set_region` refuses a
  region that hangs off the edge, because a terminal always prints at its bottom
  line and that is precisely the part that would be missing.
- Do not let anything overlap AGENT_PX. A dialog on top of it corrupts the
  cells underneath; the sync row catches it, but you lose the read.
- AGENT_OUT is for humans. Give it a large font and put it where the designer
  can see it.

## Re-calibrating

Re-run `locate_pixel_window` and `calibrate_pixel_channel` whenever the window
moves, is resized, or changes font. The per-frame sync row means you will be
told rather than left guessing: decoding fails with "the window moved, was
resized, or something is drawn on top of it".
