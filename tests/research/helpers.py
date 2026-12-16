"""Shared fakes/fixtures for the research pipeline tests (no network, no processes)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from poe2gp import db
from poe2gp.config import Settings
from poe2gp.research.extract import ExtractedItem
from poe2gp.research.pipeline import Deps
from poe2gp.research.types import FetchedDoc, SearchResult, content_hash

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
LEAGUE = "forbiddenrites"
LEGACY = "runesofaldur"


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = db.connect(tmp_path / "research-test.db")
    db.migrate(c)
    c.execute(
        "INSERT INTO leagues (slug, name, patch, start_at, status) "
        "VALUES ('forbiddenrites', 'Forbidden Rites', '0.5.0', '2026-05-01T00:00:00Z', 'current')"
    )
    c.execute(
        "INSERT INTO leagues (slug, name, patch, start_at, end_at, status) VALUES "
        "('runesofaldur', 'Runes of Aldur', '0.4.0', '2026-01-10T00:00:00Z', "
        "'2026-04-20T00:00:00Z', 'legacy')"
    )
    c.execute("INSERT INTO leagues (slug, name, status) VALUES ('standard', 'Standard', 'current')")
    return c


def league_id(conn: sqlite3.Connection, slug: str = LEAGUE) -> int:
    return int(conn.execute("SELECT id FROM leagues WHERE slug = ?", (slug,)).fetchone()["id"])


def settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "research_max_queries": 8,
        "research_max_fetches": 10,
        "research_max_videos": 5,
        "research_max_claude_sessions": 2,
    }
    base.update(overrides)
    return Settings(**base)


class FakeLlm:
    """chat_json(system, user, model_cls) -> handler(model_cls, user); counts calls."""

    def __init__(self, handler: Callable[[type[BaseModel], str], Any]) -> None:
        self.handler = handler
        self.calls: list[tuple[str, str]] = []

    def chat_json(self, system: str, user: str, model_cls: type[BaseModel], **kwargs: Any) -> Any:
        self.calls.append((model_cls.__name__, user))
        out = self.handler(model_cls, user)
        if isinstance(out, BaseException):
            raise out
        return out

    def count(self, name: str) -> int:
        return sum(1 for n, _ in self.calls if n == name)


class FakeSearch:
    def __init__(self, results: list[SearchResult] | None = None) -> None:
        self.results = results or []
        self.queries: list[str] = []

    def search(
        self, query: str, *, limit: int = 10, time_range: str | None = None
    ) -> list[SearchResult]:
        self.queries.append(query)
        return list(self.results[:limit])


class FakeFetcher:
    def __init__(self, docs: dict[str, FetchedDoc] | None = None) -> None:
        self.docs = docs or {}
        self.fetched: list[str] = []
        self.on_fetch: Callable[[str], None] | None = None

    def fetch(self, url: str, snippet: str | None = None) -> FetchedDoc:
        self.fetched.append(url)
        if self.on_fetch is not None:
            self.on_fetch(url)
        if url in self.docs:
            return self.docs[url]
        return make_doc(url, "", status="blocked", error="HTTP 403")


def make_doc(
    url: str,
    text: str,
    *,
    kind: str = "other",
    title: str | None = None,
    published_at: str | None = None,
    status: str = "ok",
    error: str | None = None,
) -> FetchedDoc:
    return FetchedDoc(
        url=url,
        final_url=url,
        kind=kind,
        title=title,
        author=None,
        published_at=published_at,
        text=text,
        status=status,  # type: ignore[arg-type]
        content_hash=content_hash(text),
        error=error,
    )


def make_result(
    url: str, title: str, snippet: str = "", *, kind: str = "other", published: str | None = None
) -> SearchResult:
    return SearchResult(
        url=url, title=title, snippet=snippet, published_at=published, kind=kind, engine="fake"
    )


def make_deps(
    search: dict[str, FakeSearch],
    fetcher: FakeFetcher,
    llm: FakeLlm | None = None,
    runner: Any = None,
    **kw: Any,
) -> Deps:
    kw.setdefault("site_watch", ())  # no live sitemap fetches unless a test opts in
    return Deps(
        search=search,  # type: ignore[arg-type]
        fetcher=fetcher,
        llm=llm,
        runner=runner,
        clock=lambda: NOW,
        **kw,
    )


def item(
    entity_type: str,
    name: str,
    quote: str,
    verified: float = 1.0,
    league: str | None = None,
    **data: Any,
) -> ExtractedItem:
    """ExtractedItem as the extractor would build it (data keys depend on type)."""
    payload = dict(data)
    if entity_type == "mechanic":
        payload.setdefault("topic", name)
    else:
        payload.setdefault("name", name)
    payload["evidence_quote"] = quote
    return ExtractedItem(
        entity_type=entity_type,  # type: ignore[arg-type]
        name=name,
        data=payload,
        quote=quote,
        quote_verified=verified,
        league_or_patch=league,
    )


def add_source(
    conn: sqlite3.Connection, url: str, kind: str = "reddit", published: str | None = None
) -> int:
    from poe2gp import kb

    return kb.upsert_source(conn, url=url, kind=kind, title=url, published_at=published)
