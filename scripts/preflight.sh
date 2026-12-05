#!/bin/sh
# Run exactly what CI runs, before pushing.
#
# This exists because a push was once broken by a lint step the author had
# not run locally: the tests passed, pyflakes did not, and the failure was
# discovered on GitHub instead of here.
#
#   scripts/preflight.sh          lint, SKILL checks, unit tests, build
#   BIFROST_RIG=1 scripts/preflight.sh also the live-Xvnc integration tests

set -eu
cd "$(dirname "$0")/.."
fail=0
step() { printf '\n=== %s ===\n' "$1"; }

step "lint (CI: python -m pyflakes ...)"
python3 -m pyflakes server/src/bifrost_mcp/*.py tests/*.py tests/integration/*.py \
    && echo "pyflakes clean" || fail=1
python3 -m ruff check server/src tests 2>/dev/null || true

step "generated docs are current"
python3 docs/make_reference.py >/dev/null && python3 docs/make_architecture.py \
    && git diff --quiet -- docs/tools.md docs/configuration.md docs/architecture.svg \
    && echo "docs match the code" \
    || { echo "the generated docs changed. Review the diff and include them in"; \
         echo "the commit -- they are derived from the code you just edited."; \
         fail=1; }

step "shell syntax"
sh -n skill/ag_px.sh && sh -n tests/integration/rig.sh && sh -n scripts/preflight.sh \
    && echo "shell clean" || fail=1

step "SKILL static checks"
python3 - <<'PY' || fail=1
import sys
sys.path.insert(0, "server/src")
from bifrost_mcp.skillcheck import check
from bifrost_mcp import assets
report = check(open("skill/agent.il").read())
print(report.render())
stripped = check(assets.strip_skill_comments(open("skill/agent.il").read()))
print(f"  stripped form: {'ok' if stripped.ok else 'FAILED'}")
sys.exit(0 if report.ok and stripped.ok else 1)
PY

step "unit tests"
python3 -m pytest tests -q --ignore=tests/integration || fail=1

step "build (CI: python -m build server, sdist then wheel from it)"
rm -rf server/dist
python3 -m build server >/dev/null 2>&1 || { echo "build FAILED"; fail=1; }
python3 - <<'PY' || fail=1
import glob, sys, tarfile, zipfile
assets = ("agent.il", "ag_px.sh")
wheel = glob.glob("server/dist/*.whl")
sdist = glob.glob("server/dist/*.tar.gz")
if not wheel or not sdist:
    print("no artifacts built")
    sys.exit(1)
names = zipfile.ZipFile(wheel[0]).namelist()
for name in assets:
    if f"bifrost_mcp/skill/{name}" not in names:
        print(f"{name} missing from the wheel")
        sys.exit(1)
tnames = tarfile.open(sdist[0]).getnames()
for name in assets:
    if not any(n.endswith(f"skill/{name}") for n in tnames):
        print(f"{name} missing from the sdist")
        sys.exit(1)
print("wheel and sdist both carry the SKILL assets")
PY
rm -rf server/dist

if [ "${BIFROST_RIG:-}" = "1" ]; then
    step "integration (live Xvnc)"
    tests/integration/rig.sh stop >/dev/null 2>&1 || true
    tests/integration/rig.sh start >/dev/null
    python3 -m pytest tests/integration -q || fail=1
    tests/integration/rig.sh stop >/dev/null 2>&1 || true
else
    printf '\n(skipping integration: set BIFROST_RIG=1 to include it)\n'
fi

printf '\n'
if [ "$fail" -eq 0 ]; then
    echo "preflight passed"
else
    echo "PREFLIGHT FAILED - do not push"
fi
exit "$fail"
