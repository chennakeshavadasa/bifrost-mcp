---
description: Measure which channels this site allows and use the fastest working one
argument-hint: "[probe|status|ssh <host>]"
---

Sort out the transport for `$ARGUMENTS`.

The pixel channel needs nothing opened and always works, which is why it is
the default. On a site that allows SSH it is also the slow one, by a factor of
thousands. Find out which this is rather than assuming.

1. `probe_transports()` — measures rather than assumes. It looks for four
   channels: a **shared filesystem** both machines mount, **SSH/SFTP** if a
   host is configured, the **clipboard** if the VNC server forwards cut text,
   and the **pixel channel**, which always works.

   Lead with the share. An EDA shop almost always has `/proj` or `/home`
   mounted on the designer's workstation already, which makes it the one fast
   channel that needs nobody's permission — the access exists and is simply
   not being used. Ask the designer where their site mounts the project area
   if the search does not find it.

   Everything is proven with a nonce, including the share: a local path
   holding a file of the right name but the wrong contents is rejected, since
   a stale copy would be read instead of the real result all session.
2. `transport_status()` — what is serving `exec`, `read` and `write` now.

To set up SSH:

```
configure_ssh("<host>", user="<user>", key_file="<their key>")
```

Keys and the SSH agent only. **No password is accepted here and none is
stored**, so nothing secret reaches the config file or the audit record. An
unknown host is refused unless the designer asks for `trust_on_first_use`, and
a host whose key has *changed* is refused either way — that is the case worth
refusing, because this account can reach design data.

Ask the designer for the host, user and key path. Never guess them, and never
write them into the repository.

## What to tell them

Report the throughput difference plainly, and then the part that matters more:
**nothing about the guarantees changes with the channel.** Writes are verified
by reading them back, reads pass the PDK boundary, the stop flag and the rate
limit apply. A faster channel buys speed and nothing else — it does not open
the PDK and it does not relax the write allowlist.

When you quote a number later, say which transport produced it. A result that
cannot say how it was obtained is one nobody can check.

If a channel fails mid-session it is benched rather than retried on every
call, and the fallback is reported rather than silent. Say when that happens.
