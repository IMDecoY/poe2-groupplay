from __future__ import annotations

import pytest

from poe2gp.research.urls import canonical_url, classify_kind, is_search_page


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
        ("https://www.caimogu.cc/post/2379962.html", "forum"),
        ("https://www.caimogu.cc/game/poe2", "other"),
        ("https://www.iyingdi.com/tz/post/5585485", "forum"),
        ("https://mob.iyingdi.com/post/5593087", "forum"),
        ("https://www.iyingdi.com/web/shop/1", "other"),
        ("https://www.pathofexile.com/trade2/search/poe2/Standard", "other"),
        ("https://maxroll.gg/poe2/build-guides/x", "guide"),
        ("https://mobalytics.gg/poe-2/builds", "guide"),
        ("https://game8.co/games/Path-of-Exile-2", "guide"),
        ("https://poe2wiki.net/wiki/Party", "wiki"),
        ("https://poe2db.tw/us/Party", "wiki"),
        ("https://poe.ninja/poe2/builds", "ninja"),
        ("https://www.bilibili.com/video/BV1i4jCzrEg2", "bilibili"),
        ("https://www.bilibili.com/video/av170001", "bilibili"),
        ("https://www.bilibili.com/video/AV170001", "bilibili"),
        ("https://www.bilibili.com/bangumi/play/ep123", "other"),
        ("https://tieba.baidu.com/p/1234567890", "tieba"),
        ("https://tieba.baidu.com/f?kw=poe2", "other"),
        ("https://pobb.in/JRM_JzYr625Y", "pob"),
        ("https://example.com/", "other"),
    ],
)
def test_classify_kind(url: str, kind: str) -> None:
    assert classify_kind(url) == kind


@pytest.mark.parametrize(
    "raw",
    [
        "https://www.bilibili.com/video/BV1i4jCzrEg2/?spm_id_from=x",
        "https://bilibili.com/video/BV1i4jCzrEg2",
        "https://www.bilibili.com/ru/video/BV1i4jCzrEg2",
        "https://www.bilibili.com/tr/video/BV1i4jCzrEg2?spm=a",
    ],
)
def test_bilibili_canonical(raw: str) -> None:
    assert canonical_url(raw) == "https://www.bilibili.com/video/BV1i4jCzrEg2"


@pytest.mark.parametrize(
    "raw",
    [
        "https://tieba.baidu.com/p/1234567890?fid=1",
        "http://tieba.baidu.com/p/1234567890/",
    ],
)
def test_tieba_canonical(raw: str) -> None:
    assert canonical_url(raw) == "https://tieba.baidu.com/p/1234567890"


@pytest.mark.parametrize(
    "raw",
    [
        "https://www.bilibili.com/video/av170001?p=3",
        "https://www.bilibili.com/video/AV170001/?spm_id_from=x",
        "https://bilibili.com/video/av170001",
    ],
)
def test_bilibili_av_canonical(raw: str) -> None:
    # ?p= is dropped on purpose: multi-part videos share description/date
    assert canonical_url(raw) == "https://www.bilibili.com/video/av170001"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.douyin.com/search/poe2%20party", True),
        ("https://search.bilibili.com/all?keyword=poe2", True),
        ("https://www.baidu.com/s?wd=poe2+party", True),
        ("https://www.sogou.com/web?query=poe2", True),
        ("https://www.so.com/s?q=poe2", True),
        ("https://www.so.com/s/?q=poe2", True),
        ("https://www.bing.com/search?q=poe2", True),
        ("https://www.bing.com/search/x?q=poe2", True),
        ("https://www.bing.com/videos/search?q=poe2", True),
        ("https://www.douyin.com/root/search/poe2", True),
        ("https://tieba.baidu.com/f/search/res?kw=poe2", True),
        ("https://www.baidu.com/link?url=abc", True),
        ("https://www.so.com/sites/x", False),
        ("https://www.bing.com/searchx", False),
        ("https://www.douyin.com/video/123", False),
        ("https://www.bilibili.com/video/BV1i4jCzrEg2", False),
        ("https://tieba.baidu.com/p/123", False),
        ("https://www.bing.com/", False),
    ],
)
def test_is_search_page(url: str, expected: bool) -> None:
    assert is_search_page(url) is expected


def test_devilcat_build_pages_are_guides() -> None:
    assert classify_kind("https://devilcatpoe.com/builds/motang-curse-support") == "guide"
    assert classify_kind("https://devilcatpoe.com/gems") != "guide"
