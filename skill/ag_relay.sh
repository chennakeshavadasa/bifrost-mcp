#!/bin/sh
# ag_relay.sh -- SKILL over SSH, with nothing listening on this machine.
#
#   sh ag_relay.sh serve    started by Virtuoso itself (ag_relayStart), never by hand
#   sh ag_relay.sh bridge   run over SSH by Bifrost: one request per line in, the answers out
#
# serve makes two named pipes in ~/.bifrost/relay (the directory 700, the pipes
# 600: only this account can open them). It passes each request from the req
# pipe to Virtuoso on its standard output; Virtuoso evaluates it, exactly as if
# it had been typed (an ag_rq call, checksum and all), and writes the answer to
# serve's standard input, which serve copies to the resp pipe. bridge writes
# each request to req and copies the answer from resp to its standard output.
#
# No port is opened and no socket listens: the only way in is the account's
# own SSH login, which can already change agent.il itself. When Virtuoso goes,
# serve goes too and removes the pipes, unless a newer serve (another Virtuoso
# of this account) has made them since: those are the newer one's.

set -u
DIR=${AG_RELAY_DIR:-$HOME/.bifrost/relay}

# answer: copy one answer from standard input to standard output, the header,
# the lines it counts and the end marker; serve copies Virtuoso's answer to the
# resp pipe with it, bridge copies it from the pipe to SSH. got is 1 when the
# end marker came, 0 when the input ended first, 3 when head copied a long one.
#
# No process is started for a short answer: starting one (a cat for every
# call, as bridge did) cost a millisecond, more than the rest of the call. The
# shell's read takes one byte per system call (it must not read past its line),
# which is cheap for a few lines but made a megabyte take a third of a second,
# so an answer over 32 lines goes through head, which copies in blocks: the
# header says how many lines follow; head copies them and the end marker, and
# stops. Nothing follows an answer until the next request, so its blocks hold
# nothing of another answer. A short answer goes out in one write, not one per
# line, so it crosses SSH in one packet.
answer() {
    got=0
    IFS= read -r r || return 0
    n=${r##* }
    case "$r" in
        "AGRS "*" "*)
            case "$n" in
                ''|*[!0-9]*) ;;
                *) if [ "$n" -gt 32 ]; then
                       printf '%s\n' "$r"
                       head -n "$((n + 1))"
                       got=3
                       return 0
                   fi ;;
            esac ;;
    esac
    out=$r
    k=1
    while :; do
        case "$r" in AGEND*) got=1; break ;; esac
        IFS= read -r r || break
        if [ "$k" -lt 40 ]; then
            out="$out
$r"
            k=$((k + 1))
        else
            # Not a header that counts its lines: pass them on as they come.
            printf '%s\n' "$out"
            out=$r
        fi
    done
    printf '%s\n' "$out"
}

serve() {
    umask 077
    mkdir -p "$DIR" && chmod 700 "$DIR" || exit 1
    rm -f "$DIR/req" "$DIR/resp"
    mkfifo -m 600 "$DIR/req" "$DIR/resp" || exit 1
    echo $$ > "$DIR/serve.pid"
    me=$$
    parent=$PPID
    # Only while serve.pid names this serve: a newer one may own the pipes.
    cleanup() {
        [ "$(cat "$DIR/serve.pid" 2>/dev/null)" = "$me" ] &&
            rm -f "$DIR/req" "$DIR/resp" "$DIR/serve.pid"
    }
    trap 'cleanup; exit 0' TERM INT HUP
    # Watch the parent (Virtuoso): when it is gone, take the pipes away. The
    # watcher ends with this serve (killed outright, no trap runs), so it never
    # outlives it to signal a process that has since taken its number.
    ( while kill -0 "$parent" 2>/dev/null; do
          kill -0 "$me" 2>/dev/null || exit 0
          sleep 5
      done
      cleanup; kill "$me" 2>/dev/null ) &
    while :; do
        IFS= read -r line < "$DIR/req" || continue
        printf '%s\n' "$line"
        answer > "$DIR/resp"
        # head stopped short only if Virtuoso has gone.
        if [ "$got" = 3 ]; then
            if kill -0 "$parent" 2>/dev/null; then got=1; else got=2; fi
        fi
        # No AGEND: standard input closed, so Virtuoso has gone.
        [ "$got" = 1 ] || { cleanup; exit 0; }
    done
}

bridge() {
    pid=$(cat "$DIR/serve.pid" 2>/dev/null)
    if [ -z "$pid" ] || ! kill -0 "$pid" 2>/dev/null || [ ! -p "$DIR/req" ]; then
        echo "AGRELAY down"
        exit 1
    fi
    echo "AGRELAY up"
    while IFS= read -r line; do
        # Checked before each line, so a line is never written to a pipe
        # nobody will read: "down" means this call did not reach Virtuoso.
        if ! kill -0 "$pid" 2>/dev/null || [ ! -p "$DIR/req" ]; then
            echo "AGRELAY down"
            exit 1
        fi
        printf '%s\n' "$line" > "$DIR/req"
        answer < "$DIR/resp"
    done
}

case "${1:-}" in
    serve) serve ;;
    bridge) bridge ;;
    *) echo "usage: sh ag_relay.sh serve|bridge" >&2; exit 2 ;;
esac
