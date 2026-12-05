# Bifrost

Bifrost lets you work in Cadence Virtuoso on a design server that may be
reachable only through a VNC remote desktop. Its MCP server, `bifrost`, gives
you the tools; its skills say how to use them. Activate the `bifrost` skill
before the first Virtuoso task of a session.

- Start with `/bf-setup`: connect, calibrate, load agent.il, ping. Then
  `probe_transports` finds any faster channel the site allows.
- Type SKILL into the CIW through the tools; never drive the schematic editor
  by clicking.
- Every tool that changes design data needs `confirm=true`. Show the designer
  what will change first (`tx_diff`), and write only to the scratch library.
- Never act on a value read by OCR: re-read it exactly first. Every result
  names the channel that produced it.
- The PDK is attached by path and never read; do not try to read inside it.
- If anything looks wrong, call `stop` and tell the designer.
