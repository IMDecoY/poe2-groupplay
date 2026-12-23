"""Pydantic schemas for LLM extraction output (spec 4.7 stages 2 and 4)."""

from __future__ import annotations

import copy
import logging
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    model_validator,
)

from poe2gp.research import taxonomy

logger = logging.getLogger(__name__)

GroupFocus = Literal["party", "mixed", "solo", "unknown"]
Role = Literal["carry", "aurabot", "culler", "curse", "banner", "support", "flex", "solo"]
ROLES: tuple[str, ...] = (
    "carry",
    "aurabot",
    "culler",
    "curse",
    "banner",
    "support",
    "flex",
    "solo",
)
Stance = Literal["recommends", "neutral", "nerfed", "outdated"]
STANCES: tuple[str, ...] = ("recommends", "neutral", "nerfed", "outdated")

MAX_LIST = 20
MAX_NAME = 120
MAX_QUOTE = 500
MAX_TEXT = 1000


def _trim(limit: int):
    def inner(value: str) -> str:
        value = value.strip()
        return value[:limit] if len(value) > limit else value

    return inner


def _truncate_list(value: Any) -> Any:
    if isinstance(value, list) and len(value) > MAX_LIST:
        return value[:MAX_LIST]
    return value


def _lenient_list(item_cls: type[BaseModel]):
    """Validate list items one by one and drop invalid ones (unless context strict=True).

    One malformed item (missing quote, wrong type...) must not discard the whole chunk.
    """

    def inner(value: Any, info: ValidationInfo) -> Any:
        value = _truncate_list(value)
        if not isinstance(value, list) or (info.context or {}).get("strict"):
            return value
        kept: list[Any] = []
        for raw in value:
            if isinstance(raw, item_cls):
                kept.append(raw)
                continue
            try:
                kept.append(item_cls.model_validate(raw, context=info.context))
            except ValidationError as exc:
                logger.info(
                    "dropping invalid %s item (%d errors)", item_cls.__name__, exc.error_count()
                )
        return kept

    return inner


def _text_or_number(value: Any) -> Any:
    """Models write patches as numbers (0.5); keep them as text."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return value


def _in_range(lo: int, hi: int, fallback: int | None):
    def inner(value: Any) -> Any:
        if isinstance(value, bool):
            return fallback
        if isinstance(value, str):
            try:
                value = int(value.strip())
            except ValueError:
                return fallback
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        if isinstance(value, int) and lo <= value <= hi:
            return value
        return fallback

    return inner


def _budget_or_none(value: Any) -> Any:
    if isinstance(value, str):
        lowered = value.strip().lower()
        aliases = {"medium": "mid", "middle": "mid", "cheap": "low", "budget": "low",
                   "expensive": "high", "endgame": "high", "mirror": "high"}  # fmt: skip
        lowered = aliases.get(lowered, lowered)
        return lowered if lowered in ("low", "mid", "high") else None
    return None


def _focus_or_unknown(value: Any) -> Any:
    if isinstance(value, str):
        lowered = value.strip().lower()
        return lowered if lowered in ("party", "mixed", "solo") else "unknown"
    return "unknown"


def _role_or_flex(value: Any) -> Any:
    if isinstance(value, str):
        lowered = value.strip().lower()
        return lowered if lowered in ROLES else "flex"
    return "flex"


def _stance_or_neutral(value: Any) -> Any:
    if isinstance(value, str):
        lowered = value.strip().lower()
        return lowered if lowered in STANCES else "neutral"
    return "neutral"


def _archetype_or_other(value: Any) -> Any:
    return taxonomy.valid_archetype(value)


Name = Annotated[str, AfterValidator(_trim(MAX_NAME))]
Quote = Annotated[str, AfterValidator(_trim(MAX_QUOTE))]
Text = Annotated[str, AfterValidator(_trim(MAX_TEXT))]
OptName = Annotated[
    str | None,
    BeforeValidator(_text_or_number),
    AfterValidator(lambda v: _trim(MAX_NAME)(v) if v else v),
]
PartySize = Annotated[int | None, BeforeValidator(_in_range(1, 6, None))]
OptText = Annotated[str | None, AfterValidator(lambda v: _trim(MAX_TEXT)(v) if v else v)]
RoleName = Annotated[Role, BeforeValidator(_role_or_flex)]
StanceName = Annotated[Stance, BeforeValidator(_stance_or_neutral)]
OptQuote = Annotated[str | None, AfterValidator(lambda v: _trim(MAX_QUOTE)(v) if v else v)]
FocusName = Annotated[GroupFocus, BeforeValidator(_focus_or_unknown)]
BudgetTier = Annotated[Literal["low", "mid", "high"] | None, BeforeValidator(_budget_or_none)]
ArchetypeId = Annotated[str, BeforeValidator(_archetype_or_other)]
NameList = Annotated[list[Name], BeforeValidator(_truncate_list)]
MAX_KEY_FACTS = 8
MAX_KEY_FACT = 200


def _key_facts(value: Any) -> Any:
    """Keep up to 8 non-empty strings, each cut to 200 characters; anything else is dropped."""
    if not isinstance(value, list):
        return []
    out = [v.strip()[:MAX_KEY_FACT] for v in value if isinstance(v, str) and v.strip()]
    return out[:MAX_KEY_FACTS]


KeyFacts = Annotated[list[str], BeforeValidator(_key_facts)]


class _Base(BaseModel):
    model_config = ConfigDict(extra="ignore")


MAX_TABLET_COUNT = 20
MAX_TABLET_MODS = 8
MAX_TABLET_MOD = 120
MAX_TABLET_NOTE = 200
MAX_CHARACTER_URLS = 3


def _character_urls(value: Any) -> Any:
    """Up to 3 non-empty strings; a non-list is []. Lenient like _tablet_mods."""
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str) and v.strip()][:MAX_CHARACTER_URLS]


def _tablet_mods(value: Any) -> Any:
    """Up to 8 non-empty strings, each cut to 120 characters; anything else is dropped."""
    if not isinstance(value, list):
        return []
    out = [v.strip()[:MAX_TABLET_MOD] for v in value if isinstance(v, str) and v.strip()]
    return out[:MAX_TABLET_MODS]


def _opt_note(value: Any) -> Any:
    """A usable note is a non-blank string; anything else is None."""
    return value if isinstance(value, str) and value.strip() else None


class TabletSpec(_Base):
    """One tablet of a method's setup: name, how many, and its modifiers (never guessed)."""

    name: Name
    count: Annotated[int | None, BeforeValidator(_in_range(1, MAX_TABLET_COUNT, None))] = None
    mods: Annotated[list[str], BeforeValidator(_tablet_mods)] = Field(default_factory=list)
    note: Annotated[
        str | None,
        BeforeValidator(_opt_note),
        AfterValidator(lambda v: _trim(MAX_TABLET_NOTE)(v) if v else None),
    ] = None

    @model_validator(mode="before")
    @classmethod
    def _from_string(cls, value: Any) -> Any:
        """The old extraction form was a plain tablet name."""
        return {"name": value} if isinstance(value, str) else value


class RoleSpec(_Base):
    role: RoleName
    count: Annotated[int, BeforeValidator(_in_range(1, 6, 1))] = Field(default=1, ge=1, le=6)
    build_hint: OptName = None


class MethodItem(_Base):
    name: Name
    archetype: ArchetypeId = Field(
        default=taxonomy.OTHER,
        json_schema_extra={"enum": [*taxonomy.archetype_ids(), taxonomy.OTHER]},
    )
    aliases: NameList = Field(default_factory=list)
    mechanics: NameList = Field(default_factory=list)
    key_facts: KeyFacts = Field(default_factory=list)
    party_size_min: PartySize = Field(default=None, ge=1, le=6)
    party_size_max: PartySize = Field(default=None, ge=1, le=6)
    roles: Annotated[list[RoleSpec], BeforeValidator(_lenient_list(RoleSpec))] = Field(
        default_factory=list
    )
    atlas_setup: OptText = None
    profit_claim: OptText = None
    tablets: Annotated[list[TabletSpec], BeforeValidator(_lenient_list(TabletSpec))] = Field(
        default_factory=list
    )
    map_types: NameList = Field(default_factory=list)
    waystone_mods: NameList = Field(default_factory=list)
    league_or_patch: OptName = None
    group_focus: FocusName = "unknown"
    stance: StanceName = "neutral"
    participation: Literal["party", "service"] = "party"
    party_evidence_quote: OptQuote = None
    evidence_quote: Quote


class BuildItem(_Base):
    name: Name
    class_name: OptName = None
    ascendancy: OptName = None
    main_skill: OptName = None
    role: RoleName = "flex"
    key_skills: NameList = Field(default_factory=list)
    key_items: NameList = Field(default_factory=list)
    party_notes: OptText = None
    playstyle: OptText = None
    budget_tier: BudgetTier = None
    party_size_min: PartySize = Field(default=None, ge=1, le=6)
    party_size_max: PartySize = Field(default=None, ge=1, le=6)
    pob_url: OptText = None  # kept only when the URL appears verbatim in the page (extract.py)
    character_urls: Annotated[list[str], BeforeValidator(_character_urls)] = Field(
        default_factory=list
    )  # poe.ninja example characters, verbatim (extract.py checks them the same way)
    group_focus: FocusName = "unknown"
    stance: StanceName = "neutral"
    party_evidence_quote: OptQuote = None
    evidence_quote: Quote


class MechanicItem(_Base):
    topic: Name
    statement: Text
    evidence_quote: Quote


class DocExtraction(_Base):
    relevant: bool
    league_or_patch: OptName = None
    methods: Annotated[list[MethodItem], BeforeValidator(_lenient_list(MethodItem))] = Field(
        default_factory=list
    )
    builds: Annotated[list[BuildItem], BeforeValidator(_lenient_list(BuildItem))] = Field(
        default_factory=list
    )
    mechanics: Annotated[list[MechanicItem], BeforeValidator(_lenient_list(MechanicItem))] = Field(
        default_factory=list
    )


class SourcedExtraction(DocExtraction):
    source_url: str
    source_title: OptName = None
    published_at: OptName = None


class ExtractionList(_Base):
    items: Annotated[list[SourcedExtraction], BeforeValidator(_lenient_list(SourcedExtraction))] = (
        Field(default_factory=list)
    )


def _inline(node: Any, defs: dict[str, Any]) -> Any:
    if isinstance(node, list):
        return [_inline(n, defs) for n in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        name = node["$ref"].rsplit("/", 1)[-1]
        merged = {**copy.deepcopy(defs[name]), **{k: v for k, v in node.items() if k != "$ref"}}
        return _inline(merged, defs)
    out = {k: _inline(v, defs) for k, v in node.items() if k != "$defs"}
    if out.get("type") == "object" and "properties" in out:
        out["additionalProperties"] = False
    return out


def inline_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Self-contained JSON schema (no $ref/$defs, additionalProperties false)."""
    raw = model.model_json_schema()
    defs = raw.get("$defs", {})
    schema = _inline(raw, defs)
    return schema  # type: ignore[no-any-return]
