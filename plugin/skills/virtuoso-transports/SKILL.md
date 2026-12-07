---
name: virtuoso-transports
description: Choose and measure the channel to the EDA machine - a shared filesystem both machines already mount, SSH with SFTP, the VNC clipboard, or the pixel channel that needs nothing opened. Same capabilities and same guarantees on each; only the speed differs. Use when asked to make Virtuoso work faster, to set up SSH or a share, when reads or uploads are slow, when a transport fails mid-session, or to explain which channel a result came from.
---

# Channels to the EDA machine

The pixel channel needs nothing opened and always works, which is why it is
the floor. On a site that allows anything else it is also the slow one, by a
factor of thousands. Find out which this is rather than assuming.

The pixel channel needs nothing opened, which is why it is the default. It is
not the only option, and on a site with SSH it is the slow one.

```
probe_transports()
```

Measures what this site actually permits, in this order:

| Channel | Gives | Needs |
|---|---|---|
| shared filesystem | read, write | a directory both machines already mount |
| SSH · SFTP | all three | SSH opened for the account |
| clipboard | read | the VNC server forwarding cut text |
| VNC pixel channel | all three | nothing at all |

**Try the share first and say so.** An EDA shop almost always has one —
`/proj`, `/home` — mounted on the designer's workstation already. Using it
needs nobody's permission, because the access exists and is simply not being
used. It is also the fastest of the four by a wide margin.

The mapping between the two names for the same directory is *measured*: a
nonce is written on the box and the local paths are searched for it. A path
that holds a file of the right name but the wrong contents is rejected — a
stale local copy would otherwise be read instead of the real result for the
rest of the session, with nothing to suggest anything was wrong.

The clipboard is read-only and text-only. Many sites disable paste *into* a
locked desktop and leave copy *out* of it alone, so where it survives it is a
byte-exact channel for free. All of these are measured, never assumed.

To set up the fast path:

```
configure_ssh("eda1", user="cad", key_file="~/.ssh/id_eda")
```

Keys and the SSH agent only; **no password is accepted or stored**. An unknown
host is refused unless `trust_on_first_use` is set, and a host whose key has
*changed* is refused either way.

What does not change with the channel: writes are verified by reading them
back, reads pass the PDK boundary, the stop flag applies, and
**every result names the transport that produced it**. Only the speed differs.
Report that name when you quote a number — a result that cannot say how it was
obtained cannot be checked.

The rate limit counts only what touches the shared desktop (VNC typing and
clicks). If it trips, something is looping: stop and find out what, rather
than asking the designer to raise it.

`transport_status()` says what is serving what. `pin_transport("read", "vnc")`
forces one channel; a pin that cannot be honoured fails loudly rather than
falling back, because a silent downgrade would leave the designer believing a
channel is in use when it is not.


## When one fails mid-session

A channel that fails is **benched** rather than retried on every call, and
the fallback is reported rather than silent. Say when it happens and say what
the session fell back to: a result whose provenance changed without anyone
noticing is a result nobody can check.

`probe_transports()` again after fixing whatever broke. A policy can change
under a running session.


## Other machines

A farm machine is reached the same way: `farm_add_host` with route
`via_primary` (ssh run on the design server, so nothing new is opened from
outside), `ssh` (from here) or `primary` (the design server itself).
`farm_hosts(probe=true)` gives each machine its own stack: a channel that runs
commands, and the shared simulation directory, proved with a nonce read there
and an acknowledgement read back here. The corner workflow is `/bf-corners`.

## SKILL itself, over SSH: the relay

With SSH working, SKILL calls need not be typed into the CIW either.
`skill_relay("start", confirm=true)` has Virtuoso start a small helper as its
own child process; Bifrost keeps one SSH channel open to it, and every SKILL
call then goes through it in one round trip, checksummed and evaluated exactly
as a typed call, with every page of the answer at once. Nothing listens on
the design server: the helper talks through two named pipes in
`~/.bifrost/relay` that only this account can open. Say that when you offer
it. If the relay fails before a call reaches Virtuoso, the call is typed
instead. A call that reached it and lost its answer ends in `[relay_lost]`
and is not typed again, because it may have run: read the state back before
repeating it. `skill_relay("status")` says which is happening, and each
result says which channel it was read through.

Calls that do not depend on each other's answers (six devices' parameters,
four writes and then their read-backs) go together with `skill_batch`. Over
the relay the batch waits about one round trip instead of one per call; each
call is still checksummed, vetted and answered on its own, and Virtuoso runs
them one after another in the order given. Without the relay they are typed
one at a time. One refused expression stops the batch before anything is
sent. If the relay loses an answer part way, that call is `[relay_lost]` (it
may have run) and the calls it had not sent are `[not_run]`: read the state
back, then send again only what did not run.

## Where SSH is closed: the TCP relay

Some sites close SSH but leave the network to the design server open.
`tcp_relay("start", confirm=true)` types `ag_tcp.py` onto the server through
the VNC terminal and starts it there as the designer. Bifrost connects over
TLS, accepts only the certificate whose fingerprint it read back through the
pixel channel, and logs in with a 128-bit token made on the server and never
typed. From then on commands, reads and verified writes go over it, and
`skill_relay("start", confirm=true)` carries SKILL over it too.

It is the one channel that **listens on a port**. Offer it only where SSH is
closed and the pixel channel is too slow for the work. Say plainly that a
security scan of the server will see the port while the relay runs, and that
a site forbidding user-run network services forbids this. Never start it
without the designer's yes.

One client is allowed at a time. Three failed logins, the idle timeout
(10 minutes by default; `tcp_relay("start", idle_minutes=30, confirm=true)` for longer) or eight hours end it. `tcp_relay("stop")`
ends it now; `tcp_relay("status")` says whether it is up. If the site's
firewall blocks the port, start says so and stops it on the server; `port=`
picks one that is open.

