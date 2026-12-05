# Integration tests

These drive a real VNC server, so they need a throwaway desktop:

```bash
sudo apt-get install -y tigervnc-standalone-server xterm tesseract-ocr
./rig.sh start
BIFROST_RIG=1 python -m pytest tests/integration -v
./rig.sh stop
```

The rig stands in for the EDA box: an xterm for file transfer, a small-font
window for the exact pixel channel, and a viewer window. What it cannot stand
in for is Virtuoso itself — `agent.il` needs a real CIW. The SKILL is covered
instead by static checks (`tests/test_skill_assets.py`), by a Python mirror of
its checksum arithmetic, and by `docs/manual-test-checklist.md`, which is the
list to work through the first time you point this at a real machine.
