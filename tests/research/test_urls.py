from __future__ import annotations

import pytest

from poe2gp.research.urls import canonical_url, classify_kind


@pytest.mark.parametrize(
    "raw",
    [
        "https://old.reddit.com/r/PathOfExile2/comments/1abc23/party_farming/?utm_source=x",
        "https://www.reddit.com/r/PathOfExile2/comments/1abc23/party_farming/#c1",
        "https://m.reddit.com/r/PathOfExile2/comments/1abc23",
        "http://reddit.com/r/PathOfExile2/comments/1abc23/some_slug/",
    ],
)
def test_reddit_canonical(raw: str) -> None:
    assert canonical_url(raw) == "https://www.reddit.com/r/PathOfExile2/comments/1abc23/"


@pytest.mark.parametrize(
    "raw",
    [
        "https://youtu.be/PQ2w-4QObMU?t=30",
        "https://www.youtube.com/shorts/PQ2w-4QObMU",
        "https://m.youtube.com/watch?v=PQ2w-4QObMU&utm_campaign=a&feature=share",
        "https://www.youtube.com/watch?v=PQ2w-4QObMU#t=5",
    ],
)
def test_youtube_canonical(raw: str) -> None:
    got = canonical_url(raw)
    assert got.startswith("https://www.youtube.com/watch?v=PQ2w-4QObMU")
    assert got == "https://www.youtube.com/watch?v=PQ2w-4QObMU"


def test_tracking_and_fragment_stripped() -> None:
    got = canonical_url("HTTPS://Maxroll.GG/poe2/guide/?utm_source=a&fbclid=z&page=2#top")
    assert got == "https://maxroll.gg/poe2/guide?page=2"


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        ("https://www.reddit.com/r/PathOfExile2/comments/1/", "reddit"),
        ("https://youtu.be/abcdefghijk", "youtube"),
        ("https://www.pathofexile.com/forum/view-thread/3971798", "forum"),
        ("https://www.pathofexile.com/trade2/search/poe2/Standard", "other"),
        ("https://maxroll.gg/poe2/build-guides/x", "guide"),
        ("https://mobalytics.gg/poe-2/builds", "guide"),
        ("https://game8.co/games/Path-of-Exile-2", "guide"),
        ("https://poe2wiki.net/wiki/Party", "wiki"),
        ("https://poe2db.tw/us/Party", "wiki"),
        ("https://poe.ninja/poe2/builds", "ninja"),
        ("https://example.com/", "other"),
    ],
)
def test_classify_kind(url: str, kind: str) -> None:
    assert classify_kind(url) == kind
