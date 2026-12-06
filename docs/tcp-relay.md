# The TCP relay: a fast channel where SSH is closed

Some sites close SSH and leave the network between the designer's machine and
the design server open. There every byte has gone through the VNC channels, the
pixel channel at tens of kilobytes a second. The TCP relay is a small server,
`ag_tcp.py` (Python 3.6 or later, standard library only), that Bifrost types
onto the design server through the VNC terminal and starts there, and then
talks to directly.

```
Bifrost ── TLS, certificate pinned ──> ag_tcp.py on the design server (the designer's account)
   │        token, one client              ├── run, read, write (SHA-256 of what is on disk)
   │                                       └── skill ──> req pipe ──> ag_relay.sh serve ──> Virtuoso
   └── VNC: types ag_tcp.py, starts it, reads back port + fingerprint + token exactly
```

It is the one Bifrost channel that listens on a port. So it is off by
default, never looked for, and started only by
`tcp_relay("start", confirm=true)`.

## What start does

1. Checks the server has `python3` (3.6 or later) and `openssl`.
2. Types `ag_tcp.py` to `~/.bifrost/`, verified by readback like every write.
3. Starts it with `nohup`, detached from the terminal. Nothing secret is on its
   command line, so `ps` shows nothing worth having.
4. The relay makes an RSA-2048 certificate valid for a day, and a 128-bit
   token. It writes the port, the certificate's SHA-256 fingerprint and the
   token to `~/.bifrost/tcp.hello`, mode 600.
5. Bifrost reads that file back through the exact pixel channel (or another
   exact channel). The token is never typed, never on a command line and never
   in a shell's history.
6. Bifrost connects to `host:port` (the VNC host unless `host=` says
   otherwise). It accepts that certificate and no other, then logs in with the
   token. The relay deletes `tcp.hello` at that moment.
7. The relay becomes the `tcp` transport (rank 20: behind a shared filesystem
   and SSH, ahead of the clipboard and VNC). Commands, reads and writes go over
   it from then on. `skill_relay("start", confirm=true)` carries SKILL over it
   when SSH is closed.

If this machine cannot reach the port (the site's firewall), start says so and
stops the relay on the server. Give `port=` to use one that is open.

## How narrow it is

| Safeguard | What it stops |
|---|---|
| TLS 1.2 or later, certificate pinned by fingerprint | Reading or changing the traffic, and a machine in the middle posing as the server: the fingerprint came over the VNC session, not the network. |
| 128-bit token, compared in constant time, required within 5 s | Anyone else on the network using the relay. |
| Three failed connections (bad TLS or bad token) end it | Guessing, and scanning that keeps poking it. |
| One client at a time | A second user riding along on the same relay. |
| Idle timeout (10 minutes by default), 8-hour lifetime | A relay forgotten and left running. |
| Key, certificate, token and pid removed when it ends; key mode 600 | Anything left behind on disk. |
| Runs as the designer, with no privilege | It can do only what the designer's own shell can. |
| The same guards as every channel | The PDK boundary, the never-run list, the confirm rule, the stop flag and verified writes are applied by Bifrost before each request. |

`tcp_relay("stop")` ends it at once. If the connection has already gone, it
ends the process through the VNC shell.

## What it still is

A listening TCP port on the design server, for as long as it runs. A security
scan of that machine will see an open port with a TLS service on it, and a
site that forbids user-run network services forbids this, however narrow it
is. Ask before using it where that is the rule. The SSH relay (`docs/relay.md`)
opens no port; use that where SSH is allowed.

## SKILL calls that lose their answer

Over any relay, a call that certainly did not reach Virtuoso is typed instead:
the helper gone before the line was written, or the connection closed before
it was sent. A call that reached Virtuoso and whose answer was lost may have
run. It is not typed again, because a second run could repeat a change. It
ends in `[relay_lost]`, and the relay is marked down until it is started again.

## Tests

`tests/test_tcprelay.py` starts the real `ag_tcp.py` on 127.0.0.1 and covers:

- the token's mode and its deletion at login;
- commands, reads and verified writes, and a command killed at its timeout;
- the guards;
- a wrong certificate, three wrong tokens and plain TCP without TLS;
- the idle timeout;
- SKILL through the same pipes as over SSH, with the stand-in Virtuoso.

It has not been run against a real design server's firewall.
