# Contributing

## Ground rules

1. **No NDA material, ever.** No PDK content, no real library or cell names, no
   screenshots of a real session. See [SECURITY.md](SECURITY.md).
2. **Nothing destructive in `agent.il`.** A test enforces this. If you think you
   need a delete, open an issue first and explain the case.
3. **ASCII only in `skill/`.** Those files are typed over RFB one character at a
   time; anything else cannot be sent. A test enforces this too.

## Before you push

```bash
scripts/preflight.sh              # exactly what CI runs
BIFROST_RIG=1 scripts/preflight.sh     # and the live-Xvnc tests too
```

This exists because a push was once broken by a lint step that had not been
run locally: the tests passed, pyflakes did not, and it was found on GitHub
instead of here. The build step matters too — `python -m build` produces an
sdist and then builds the wheel *from the extracted sdist*, which catches
packaging mistakes that a direct wheel build does not.

## Running the tests

```bash
pip install ./server[dev]
python -m pytest tests -q

tests/integration/rig.sh start
BIFROST_RIG=1 python -m pytest tests/integration -v
tests/integration/rig.sh stop
```

The unit suite needs no display: frames are rendered in pure Python and the
remote shell is faked faithfully enough to exercise chunking, rollback and
retry, including injected keystroke loss.

## Touching the SKILL

`skill/agent.il` cannot be executed in CI, so changes to it need more care than
usual:

- `python -c "from bifrost_mcp.skillcheck import check; ..."` must pass:
  balanced delimiters, no multi-line string literals, no `name (` with a space
  (SKILL reads that as a variable, not a call), ASCII only, nothing destructive.
- If you touch `ag_adler` or `ag_ascii`, `test_skill_adler_matches_zlib`
  transliterates them and checks against `zlib`. If those two ever disagree,
  every command is rejected as corrupted.
- If you change the `fprintf` format in `ag_writePage`, the CIW parser must
  change with it. `tests/fake_ciw.py` lifts the format string out of
  `agent.il` at import time, so a drift fails the test rather than a session.
- Work through [docs/manual-test-checklist.md](docs/manual-test-checklist.md)
  against a real Virtuoso and say in the PR which version you used.

## Touching the pixel channel

`skill/ag_px.sh` and `server/src/bifrost_mcp/colorchan.py` are two halves
of one wire format. `tests/conftest.py` has a Python renderer that mirrors the
shell one; keep all three in step, and add a case to `test_colorchan.py` for
any new failure mode you fix.

Shell code stays POSIX: no bashisms, no bit operations in awk (there are no
portable ones), and nothing that needs installing on a locked-down RHEL box.

## Style

- Comments explain *why*, especially where the code looks odd. Most of the odd
  parts here are defending against a specific failure that has actually
  happened; say which.
- Errors should tell the reader what to do next. `VVError.hint` exists for that.
