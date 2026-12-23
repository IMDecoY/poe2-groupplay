from __future__ import annotations

from pathlib import Path

import pytest

from poe2gp.pob_engine.codec import code_to_xml, xml_to_code
from poe2gp.pob_engine.types import MAX_CODE_CHARS, EngineInputError

FIX = Path(__file__).parent / "fixtures" / "pob"


def test_round_trip() -> None:
    xml = (FIX / "planner_build.xml").read_text()
    code = xml_to_code(xml)
    assert code_to_xml(code) == xml
    # whitespace / line breaks from copy-paste are ignored
    assert code_to_xml(code[:50] + "\n  " + code[50:]) == xml


@pytest.mark.parametrize("bad", ["", "   ", "not base64 !!", "eJw", xml_to_code("<html>hi</html>")])
def test_bad_codes(bad: str) -> None:
    with pytest.raises(EngineInputError):
        code_to_xml(bad)


def test_too_long() -> None:
    with pytest.raises(EngineInputError, match="too long"):
        code_to_xml("A" * (MAX_CODE_CHARS + 1))


def test_dtd_rejected() -> None:
    evil = '<?xml version="1.0"?>\n<!DOCTYPE x [<!ENTITY a "b">]><PathOfBuilding2/>'
    with pytest.raises(EngineInputError):
        code_to_xml(xml_to_code(evil))


def test_decoded_xml_cap() -> None:
    # a small code that inflates to more than the 4 MB cap (but within research.pob's own 5 MB)
    big = "<PathOfBuilding2>" + " " * 4_300_000 + "</PathOfBuilding2>"
    code = xml_to_code(big)
    assert len(code) < MAX_CODE_CHARS
    with pytest.raises(EngineInputError, match="too large"):
        code_to_xml(code)
    ok = "<PathOfBuilding2>" + " " * 3_000_000 + "</PathOfBuilding2>"
    assert code_to_xml(xml_to_code(ok)) == ok
