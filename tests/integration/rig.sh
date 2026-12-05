#!/bin/sh
# Start a throwaway VNC desktop that stands in for the EDA box.
#
#   ./rig.sh start     launch Xvnc :1 and three xterms
#   ./rig.sh stop      kill them
#   ./rig.sh status    report what is running
#
# The window layout deliberately mirrors a real session: a wide terminal for
# file transfer, a small-font window for the exact pixel channel, and a viewer
# window showing the output file. Every window is placed so that it lies
# entirely within the framebuffer, because a window hanging off the bottom of
# the screen prints where nothing can read it.

set -eu

DISPLAY_NUM=${VV_DISPLAY:-:1}
PORT=$((5900 + $(printf %s "$DISPLAY_NUM" | tr -d ':')))
GEOMETRY=${VV_GEOMETRY:-1280x800}
FONT=${VV_FONT:-DejaVu Sans Mono}
LOG=${TMPDIR:-/tmp}/bf-rig

start() {
    mkdir -p "$LOG"
    if ! command -v Xvnc >/dev/null 2>&1; then
        echo "Xvnc not found: apt-get install tigervnc-standalone-server xterm" >&2
        exit 1
    fi
    Xvnc "$DISPLAY_NUM" -geometry "$GEOMETRY" -depth 24 \
        -SecurityTypes None -AlwaysShared > "$LOG/xvnc.log" 2>&1 &
    sleep 3

    # AGENT_PX: small font, maximum cells, top-left.
    DISPLAY=$DISPLAY_NUM xterm -T AGENT_PX -geometry 200x52+0+0 \
        -fa "$FONT" -fs 7 -bg black -fg white -b 0 > "$LOG/px.log" 2>&1 &
    sleep 2
    # AGENT_TERM: readable, used for file transfer.
    DISPLAY=$DISPLAY_NUM xterm -T AGENT_TERM -geometry 100x8+0+640 \
        -fa "$FONT" -fs 11 -bg black -fg white > "$LOG/term.log" 2>&1 &
    sleep 2
    # AGENT_OUT: what a human watches.
    DISPLAY=$DISPLAY_NUM xterm -T AGENT_OUT -geometry 40x8+910+640 \
        -fa "$FONT" -fs 11 -bg black -fg white > "$LOG/out.log" 2>&1 &
    sleep 2
    echo "rig up on $DISPLAY_NUM (vnc port $PORT); logs in $LOG"
}

stop() {
    pkill -f "xterm -T AGENT_" 2>/dev/null || true
    pkill -f "Xvnc $DISPLAY_NUM" 2>/dev/null || true
    echo "rig down"
}

status() {
    pgrep -af "Xvnc $DISPLAY_NUM" || echo "Xvnc not running"
    pgrep -af "xterm -T AGENT_" || echo "no agent xterms"
}

case "${1:-start}" in
    start) start ;;
    stop) stop ;;
    restart) stop; sleep 1; start ;;
    status) status ;;
    *) echo "usage: $0 start|stop|restart|status" >&2; exit 2 ;;
esac
