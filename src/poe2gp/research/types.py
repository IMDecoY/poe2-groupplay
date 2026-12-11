from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Literal

FetchStatus = Literal["ok", "blocked", "error", "snippet"]


@dataclass
class SearchResult:
    url: str
    title: str
    snippet: str
    published_at: str | None
    kind: str
    engine: str
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class FetchedDoc:
    url: str
    final_url: str
    kind: str
    title: str | None
    author: str | None
    published_at: str | None
    text: str
    status: FetchStatus
    content_hash: str
    error: str | None = None
    # Outgoing links worth following (set only for pages the fetcher was asked to harvest, e.g. a
    # caimogu.cc board index); the pipeline decides which to enqueue.
    links: list[str] = field(default_factory=list)


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
