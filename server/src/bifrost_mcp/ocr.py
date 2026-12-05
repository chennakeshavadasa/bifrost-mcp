"""Optional OCR: a *convenience* channel, never a trusted one.

OCR exists here so an agent can glance at a window it has not calibrated -- a
modal dialog, the CIW's own log, ADE -- and so a human reading the transcript
sees text rather than a wall of base64.  Design data must come through the
pixel channel instead, because a tesseract run that reads ``l=150n`` as ``1=15Bn``
would be indistinguishable from the truth at the point of use.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass

from PIL import Image, ImageOps

from .config import OcrCfg

log = logging.getLogger(__name__)


@dataclass
class OcrResult:
    text: str
    available: bool
    engine: str = ""
    note: str = ""


def _engine() -> tuple[object | None, str]:
    try:
        import pytesseract  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return None, "pytesseract is not installed (pip install 'bifrost-mcp[ocr]')"
    if not shutil.which("tesseract"):
        return None, "the tesseract binary is not on PATH"
    return pytesseract, ""


def available() -> bool:
    return _engine()[0] is not None


def read(image: Image.Image, cfg: OcrCfg | None = None) -> OcrResult:
    cfg = cfg or OcrCfg()
    if not cfg.enabled:
        return OcrResult("", False, note="OCR is disabled in config (ocr.enabled)")
    engine, why = _engine()
    if engine is None:
        return OcrResult("", False, note=why)

    prepared = image.convert("L")
    # Terminals are light-on-dark; tesseract is trained on dark-on-light.
    if _mean(prepared) < 110:
        prepared = ImageOps.invert(prepared)
    if cfg.upscale and cfg.upscale != 1.0:
        prepared = prepared.resize(
            (int(prepared.width * cfg.upscale), int(prepared.height * cfg.upscale)),
            Image.LANCZOS,
        )
    prepared = ImageOps.autocontrast(prepared)

    options = f"--psm {int(cfg.psm)}"
    if cfg.whitelist:
        options += f" -c tessedit_char_whitelist={cfg.whitelist}"
    try:
        text = engine.image_to_string(prepared, config=options)  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001
        log.warning("OCR failed", exc_info=True)
        return OcrResult("", False, note=f"tesseract failed: {exc}")
    return OcrResult(text.rstrip(), True, engine="tesseract")


def _mean(image: Image.Image) -> float:
    histogram = image.histogram()
    total = sum(histogram) or 1
    return sum(i * n for i, n in enumerate(histogram)) / total
