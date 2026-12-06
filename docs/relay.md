# The SKILL relay: SKILL over SSH, with nothing listening

Where a site allows SSH, Bifrost runs commands and moves files over it. The
relay carries SKILL over it too, without what the other tools use for that:
a server inside Virtuoso that listens on a socket.

```
Bifrost ── SSH channel ── ag_relay.sh bridge ──> req pipe ──> ag_relay.sh serve ──> Virtuoso
        <─ (one, kept open) ─                <── resp pipe <──  (Virtuoso's child)  <── ag_relayReply
```

- `skill_relay("start", confirm=true)` puts `ag_relay.sh` on the server and
  types one call, `ag_relayStart()`, into the CIW. Virtuoso starts
  `ag_relay.sh serve` as its own child (`ipcBeginProcess`), which makes two
  named pipes in `~/.bifrost/relay`: the directory mode 700, the pipes 600,
  so only this account can open them.
- Bifrost opens one SSH channel running `ag_relay.sh bridge` and keeps it.
  Each SKILL call writes one line to the request pipe and reads the answer
  from the reply pipe: one round trip over a connection already open.
- The line is exactly the `ag_rq(...)` call Bifrost would have typed, with
  the expression's checksum; `ag_relayServe` evaluates nothing else, and
  evaluates it through `ag_rq`, so the result is the same as typed. The
  answer is every line at once (`AGRS tok status n`, the lines, `AGEND tok`),
  so a long result needs no paging.
- If a call cannot go through (Virtuoso busy past the timeout, the helper
  gone, the channel dropped), it is typed instead and the relay is marked
  down until started again. `skill_relay("status")` says which is happening,
  and every result names the channel it came through.
- When Virtuoso exits, the helper removes the pipes and ends.

**What it does not change.** No port is opened and no socket listens: the
only way to the pipes is this account's own login, which can already change
`agent.il` itself. The guards are the same as for a typed call (the forbidden
list, the write allowlist, the PDK boundary, the stop flag, the compatibility
gate), because they apply before the line is built.

**What is tested.** `tests/test_relay.py` runs the real `ag_relay.sh` on both
sides, with a stand-in playing Virtuoso: the pipes and their modes, the
framing, a corrupted call refused, the fallback to typing when the helper
goes. Not yet run against a real Virtuoso: checklist section 7s.
