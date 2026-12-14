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


def _build(**kw: object) -> dict:
    return {"name": "B", "evidence_quote": "q", **kw}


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


def test_stance_mapping() -> None:
    from poe2gp.research.schemas import BuildItem

    assert BuildItem.model_validate({"name": "B", "evidence_quote": "q"}).stance == "neutral"
    assert BuildItem.model_validate(_build(stance="dead")).stance == "neutral"
    assert BuildItem.model_validate(_build(stance=" Nerfed ")).stance == "nerfed"
    assert BuildItem.model_validate(_build(stance="Recommends")).stance == "recommends"
    assert BuildItem.model_validate(_build(stance=5)).stance == "neutral"
    assert MethodItem.model_validate(_method()).stance == "neutral"
    assert MethodItem.model_validate(_method(stance="OUTDATED")).stance == "outdated"
    assert MethodItem.model_validate(_method(stance="gone")).stance == "neutral"


def test_inline_schema_no_refs() -> None:
    schema = inline_json_schema(ExtractionList)
    text = json.dumps(schema)
    assert "$ref" not in text
    assert "$defs" not in text
    assert schema["additionalProperties"] is False
    method = schema["properties"]["items"]["items"]["properties"]["methods"]["items"]
    assert method["additionalProperties"] is False
    assert "evidence_quote" in method["required"]


def test_setup_fields_are_lenient() -> None:
    from poe2gp.research.schemas import BuildItem

    b = BuildItem.model_validate(
        {
            "name": "B", "evidence_quote": "q", "playstyle": " Fast spins ",
            "budget_tier": "Medium", "party_size_min": "2", "party_size_max": 9,
            "pob_url": "https://pobb.in/abcdef",
        }
    )  # fmt: skip
    assert (b.playstyle, b.budget_tier, b.party_size_min, b.party_size_max) == (
        "Fast spins", "mid", 2, None,
    )  # fmt: skip
    assert BuildItem.model_validate({"name": "B", "evidence_quote": "q"}).budget_tier is None
    assert (
        BuildItem.model_validate(
            {"name": "B", "evidence_quote": "q", "budget_tier": "lots"}
        ).budget_tier
        is None
    )
    m = MethodItem.model_validate(
        _method(tablets=["T"] * 30, map_types=["Vaal"], waystone_mods=["R"])
    )
    assert len(m.tablets) == 20 and m.map_types == ["Vaal"] and m.waystone_mods == ["R"]
    props = inline_json_schema(DocExtraction)["properties"]["builds"]["items"]["properties"]
    assert {"playstyle", "budget_tier", "pob_url", "party_size_min"} <= set(props)
