"""A TCP forwarder that adds a fixed one-way delay, to stand in for a network.

Every tool in the comparison reaches the EDA host through one SSH connection
(the SKILL daemons through a port forward inside it), so delaying that one
connection delays everything each tool sends, in both directions. Order is
kept; bandwidth is not limited; nothing is dropped. One-way delay *d* gives a
round trip of 2*d.

A connection is accepted here at once, so opening one costs no round trip.
That is right where every connection is opened before the clock starts. A
client that opens a connection per call (virtuoso-bridge-lite's, reaching its
daemon over the network with SSH closed: benchmark/tasks/race.py) would pay a
round trip per call for the TCP handshake on a real network; ``--handshake``
charges it: a new connection's first bytes reach the far end no sooner than
they would after a handshake (3*d after the connection opened, and 4*d for
the answer's), then each chunk takes *d* as before.

    python3 delay.py <listen port> <target port> <one-way delay, ms> [--handshake]
"""

from __future__ import annotations

import asyncio
import sys
import time


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
               delay_s: float, not_before: float = 0.0) -> None:
    """Copy *reader* to *writer*, each chunk *delay_s* late, and none before
    *not_before* (time.monotonic())."""
    queue: asyncio.Queue = asyncio.Queue()

    async def pump() -> None:
        while True:
            chunk = await reader.read(1 << 16)
            await queue.put((max(time.monotonic() + delay_s, not_before), chunk))
            if not chunk:
                return

    async def deliver() -> None:
        while True:
            due, chunk = await queue.get()
            wait = due - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            if not chunk:
                if writer.can_write_eof():
                    try:
                        writer.write_eof()
                    except OSError:         # the far end has already gone
                        pass
                return
            writer.write(chunk)
            await writer.drain()

    try:
        await asyncio.gather(pump(), deliver())
    except (OSError, asyncio.IncompleteReadError):
        pass


async def handle(client_r, client_w, target: int, delay_s: float,
                 handshake: bool) -> None:
    opened = time.monotonic()
    try:
        server_r, server_w = await asyncio.open_connection("127.0.0.1", target)
    except OSError:
        client_w.close()
        return
    # A TCP handshake: SYN out (d), SYN-ACK back (d), then the first data out (d).
    up, down = (opened + 3 * delay_s, opened + 4 * delay_s) if handshake else (0.0, 0.0)
    await asyncio.gather(pipe(client_r, server_w, delay_s, up),
                         pipe(server_r, client_w, delay_s, down))
    for w in (client_w, server_w):
        w.close()


async def main(listen: int, target: int, delay_ms: float, handshake: bool = False) -> None:
    live: set[asyncio.Task] = set()     # held here, so none is collected mid-connection

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.ensure_future(handle(reader, writer, target, delay_ms / 1000.0,
                                            handshake))
        live.add(task)
        task.add_done_callback(live.discard)

    server = await asyncio.start_server(accept, "127.0.0.1", listen)
    print(f"ready {listen}", flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3]),
                     "--handshake" in sys.argv[4:]))
