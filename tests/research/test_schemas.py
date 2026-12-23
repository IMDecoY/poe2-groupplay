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


def test_method_tablets_normalised_to_specs() -> None:
    m = MethodItem.model_validate(
        _method(
            tablets=[
                " Breach Tablet ",
                {
                    "name": "Precursor Tablet",
                    "count": 4,
                    "mods": [" Map has 2 additional Breaches ", "", 5, "x" * 200] + ["m"] * 10,
                    "note": "per map",
                },
                {"name": "Delirium Tablet", "count": 99, "mods": "nope", "note": "n" * 300},
                {"count": 2},  # no name -> dropped
                42,  # junk -> dropped
            ]
        )
    )
    first, second, third = m.tablets
    assert (first.name, first.count, first.mods, first.note) == ("Breach Tablet", None, [], None)
    assert second.count == 4 and second.note == "per map"
    assert second.mods[0] == "Map has 2 additional Breaches"
    assert len(second.mods) == 8 and len(second.mods[1]) == 120
    assert third.count is None and third.mods == [] and len(third.note or "") == 200
    assert len(m.tablets) == 3


def test_method_tablets_dump_roundtrip() -> None:
    m = MethodItem.model_validate(_method(tablets=["A", {"name": "B", "count": 2}]))
    again = MethodItem.model_validate(m.model_dump())
    assert [(t.name, t.count) for t in again.tablets] == [("A", None), ("B", 2)]


def test_tablet_note_non_string_or_blank_is_none() -> None:
    m = MethodItem.model_validate(
        _method(
            tablets=[
                {"name": "A", "note": 5},
                {"name": "B", "note": "   "},
                {"name": "C", "note": " per map "},
            ]
        )
    )
    assert [(t.name, t.note) for t in m.tablets] == [("A", None), ("B", None), ("C", "per map")]


def test_build_character_urls_lenient_and_capped() -> None:
    from poe2gp.research.schemas import BuildItem

    assert BuildItem.model_validate(_build()).character_urls == []
    assert BuildItem.model_validate(_build(character_urls="nope")).character_urls == []
    assert BuildItem.model_validate(_build(character_urls=None)).character_urls == []
    b = BuildItem.model_validate(
        _build(character_urls=["https://poe.ninja/poe2/characters/A", 5, None, "  "])
    )
    assert b.character_urls == ["https://poe.ninja/poe2/characters/A"]
    cap = BuildItem.model_validate(
        _build(character_urls=[f"https://poe.ninja/poe2/character/{i}" for i in range(6)])
    )
    assert len(cap.character_urls) == 3
