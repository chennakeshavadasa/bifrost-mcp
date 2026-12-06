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
# serve goes too and removes the pipes.

set -u
DIR=${AG_RELAY_DIR:-$HOME/.bifrost/relay}

serve() {
    umask 077
    mkdir -p "$DIR" && chmod 700 "$DIR" || exit 1
    rm -f "$DIR/req" "$DIR/resp"
    mkfifo -m 600 "$DIR/req" "$DIR/resp" || exit 1
    echo $$ > "$DIR/serve.pid"
    me=$$
    parent=$PPID
    cleanup() { rm -f "$DIR/req" "$DIR/resp" "$DIR/serve.pid"; }
    trap 'cleanup; exit 0' TERM INT HUP
    # Watch the parent (Virtuoso): when it is gone, take the pipes away.
    ( while kill -0 "$parent" 2>/dev/null; do sleep 5; done
      cleanup; kill "$me" 2>/dev/null ) &
    while :; do
        IFS= read -r line < "$DIR/req" || continue
        printf '%s\n' "$line"
        got=0
        {
            # A long answer goes through head, which copies in blocks: the
            # shell's read takes one byte per system call (it must not read
            # past its line), which made a megabyte take a third of a second.
            # The header says how many lines follow; head copies them and the
            # end marker, and stops. Nothing follows an answer until the next
            # request, so its blocks hold nothing of another answer. A short
            # answer stays in the loop, cheaper than starting head.
            if IFS= read -r r; then
                printf '%s\n' "$r"
                n=${r##* }
                case "$r" in
                    AGEND*) got=1 ;;
                    "AGRS "*" "*)
                        case "$n" in
                            ''|*[!0-9]*) ;;
                            *) if [ "$n" -gt 32 ]; then
                                   head -n "$((n + 1))"
                                   # Stopped short only if Virtuoso has gone.
                                   if kill -0 "$parent" 2>/dev/null; then got=1; else got=2; fi
                               fi ;;
                        esac ;;
                esac
                [ "$got" != 0 ] || while IFS= read -r r; do
                    printf '%s\n' "$r"
                    case "$r" in AGEND*) got=1; break ;; esac
                done
            fi
        } > "$DIR/resp"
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
        cat "$DIR/resp"
    done
}

case "${1:-}" in
    serve) serve ;;
    bridge) bridge ;;
    *) echo "usage: sh ag_relay.sh serve|bridge" >&2; exit 2 ;;
esac
