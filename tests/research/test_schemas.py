from __future__ import annotations

import json

from poe2gp.research.schemas import (
    DocExtraction,
    ExtractionList,
    MethodItem,
    inline_json_schema,
)


def _method(**kw: object) -> dict:
    return {"name": "Breach party", "evidence_quote": "q", **kw}


def test_truncation() -> None:
    item = MethodItem.model_validate(
        _method(
            name="n" * 300,
            evidence_quote="e" * 900,
            aliases=[f"a{i}" for i in range(50)],
            roles=[{"role": "carry"}] * 30,
        )
    )
    assert len(item.name) == 120
    assert len(item.evidence_quote) == 500
    assert len(item.aliases) == 20
    assert len(item.roles) == 20
    doc = DocExtraction.model_validate({"relevant": True, "methods": [_method()] * 25})
    assert len(doc.methods) == 20


def test_role_mapping() -> None:
    item = MethodItem.model_validate(
        _method(roles=[{"role": "Aurabot"}, {"role": "tank"}, {"role": 5}])
    )
    assert [r.role for r in item.roles] == ["aurabot", "flex", "flex"]
    assert item.roles[0].count == 1


def test_inline_schema_no_refs() -> None:
    schema = inline_json_schema(ExtractionList)
    text = json.dumps(schema)
    assert "$ref" not in text
    assert "$defs" not in text
    assert schema["additionalProperties"] is False
    method = schema["properties"]["items"]["items"]["properties"]["methods"]["items"]
    assert method["additionalProperties"] is False
    assert "evidence_quote" in method["required"]
