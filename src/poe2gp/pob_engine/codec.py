"""PoB code <-> XML (urlsafe base64 of zlib-compressed XML).

Decoding reuses the hardened reader of ``poe2gp.research.pob`` (size caps, no DTD/entities).
"""

from __future__ import annotations

import base64
import re
import zlib

from ..research import pob
from .types import MAX_CODE_CHARS, EngineInputError

MAX_XML_BYTES = 4_000_000  # decoded XML (spec 4.1); MAX_ITEM_TEXT in types.py counts characters

# PoB-PoE2 exports start with <PathOfBuilding2> (older PoE1-style exports: <PathOfBuilding>)
_ROOT_RE = re.compile(r"^\s*(<\?xml[^>]*\?>\s*)?<PathOfBuilding2?[\s>]")


def code_to_xml(code: str) -> str:
    """Decode a PoB code into its XML text; raises EngineInputError on bad input."""
    if not isinstance(code, str):
        raise EngineInputError("PoB code must be text")
    code = "".join(code.split())
    if not code:
        raise EngineInputError("empty PoB code")
    if len(code) > MAX_CODE_CHARS:
        raise EngineInputError(f"PoB code too long: {len(code)} chars (max {MAX_CODE_CHARS})")
    try:
        data = pob.unzip_xml(code)
    except pob.PobError as exc:
        raise EngineInputError(str(exc)) from exc
    if len(data) > MAX_XML_BYTES:
        raise EngineInputError(
            f"decoded PoB XML too large: {len(data)} bytes (max {MAX_XML_BYTES})"
        )
    try:
        xml = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise EngineInputError("PoB export is not UTF-8 XML") from exc
    if not _ROOT_RE.search(xml[:500]):
        raise EngineInputError("not a Path of Building export (cut off or wrong code?)")
    return xml


def xml_to_code(xml: str) -> str:
    """Encode build XML as a PoB code (the format PoB's import box accepts)."""
    raw = zlib.compress(xml.encode("utf-8"), 9)
    return base64.urlsafe_b64encode(raw).decode("ascii")
