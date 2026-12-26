"""Goal source resolver tests (spec T1): no network, a dict-backed fake fetcher."""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass

import pytest

from poe2gp.pob_engine.codec import xml_to_code
from poe2gp.web.goal_source import GoalCode, GoalNeedsChoice, GoalNeedsPaste, resolve_goal
from poe2gp.web.pob_import_routes import ImportProblem

XML = "<PathOfBuilding2><Character Name='Test'/></PathOfBuilding2>"
_NOISE = "".join(hashlib.sha256(str(i).encode()).hexdigest() for i in range(20))
# long enough (and incompressible) to be found as a code inside a fetched page
CODE = xml_to_code(XML.replace("</Path", "<Notes>" + _NOISE + "</Notes></Path"))
POBB = "https://pobb.in/AbC123xYz"
YOUTUBE = "https://www.youtube.com/watch?v=abc123def"
FORUM = "https://www.pathofexile.com/forum/view-thread/123456"


@dataclass
class Doc:
    status: str = "ok"
    text: str = ""
    title: str | None = None


class FakeFetcher:
    """Serves pages from a url -> doc dict; records every fetch and close() call."""

    def __init__(self, pages: dict[str, Doc]) -> None:
        self.pages = pages
        self.fetched: list[str] = []
        self.closes = 0

    def fetch(self, url: str) -> Doc:
        self.fetched.append(url)
        return self.pages[url]

    def close(self) -> None:
        self.closes += 1


class FakeFactory:
    def __init__(self, fetcher: FakeFetcher) -> None:
        self.fetcher = fetcher
        self.calls = 0

    def __call__(self) -> FakeFetcher:
        self.calls += 1
        return self.fetcher


def test_pobb_link_and_code() -> None:
    fetcher = FakeFetcher({POBB: Doc(text=f"see {CODE}")})
    factory = FakeFactory(fetcher)
    goal = resolve_goal(POBB, "", factory)
    assert goal == GoalCode(code=CODE, url=POBB, label="")
    # a scheme-less pobb link is completed, fetched and stored as the canonical URL
    goal = resolve_goal("pobb.in/AbC123xYz", "", factory)
    assert goal == GoalCode(code=CODE, url=POBB, label="")
    assert fetcher.fetched == [POBB, POBB]
    # a raw code resolves without any fetch
    fetcher.fetched.clear()
    goal = resolve_goal(CODE, "", factory)
    assert goal == GoalCode(code=CODE, url=None, label="")
    assert fetcher.fetched == []
    # empty source with no link raises the import message
    with pytest.raises(ImportProblem, match="Paste a pobb.in link"):
        resolve_goal("", "", factory)


def test_page_with_one_link() -> None:
    page = f"Check out my build {POBB} - it clears everything."
    fetcher = FakeFetcher({YOUTUBE: Doc(text=page, title="My Build"), POBB: Doc(text=CODE)})
    goal = resolve_goal(YOUTUBE, "", FakeFactory(fetcher))
    assert goal == GoalCode(code=CODE, url=POBB, label="My Build")
    # a scheme-less video URL is completed with https:// before fetching
    completed = "https://www.youtube.com/watch?v=abc123def"
    fetcher2 = FakeFetcher({completed: Doc(text=page, title="My Build"), POBB: Doc(text=CODE)})
    goal = resolve_goal("youtube.com/watch?v=abc123def", "", FakeFactory(fetcher2))
    assert goal.url == POBB
    # a PoB forum thread works the same way; a missing title leaves the label ""
    fetcher3 = FakeFetcher({FORUM: Doc(text=page), POBB: Doc(text=CODE)})
    goal = resolve_goal(FORUM, "", FakeFactory(fetcher3))
    assert goal == GoalCode(code=CODE, url=POBB, label="")


def test_page_with_several_links() -> None:
    page = (
        "Three builds here:\n"
        f"{POBB} first one\n"
        "https://pobb.in/Xyz789abc second one\n"
        "https://pobb.in/Nope000111 third\n"
    )
    fetcher = FakeFetcher({YOUTUBE: Doc(text=page, title="Builds")})
    factory = FakeFactory(fetcher)
    with pytest.raises(GoalNeedsChoice) as exc:
        resolve_goal(YOUTUBE, "", factory)
    assert exc.value.title == "Builds"
    assert [c.url for c in exc.value.choices] == [
        POBB,
        "https://pobb.in/Xyz789abc",
        "https://pobb.in/Nope000111",
    ]
    assert [c.text for c in exc.value.choices] == ["first one", "second one", "third"]
    assert factory.calls == 1  # only the page was fetched, not the builds
    # a bare link line falls back to "Build n"; no title uses "That page"
    bare = f"{POBB}\nhttps://pobb.in/Xyz789abc\n"
    fetcher2 = FakeFetcher({YOUTUBE: Doc(text=bare)})
    with pytest.raises(GoalNeedsChoice) as exc2:
        resolve_goal(YOUTUBE, "", FakeFactory(fetcher2))
    assert exc2.value.title == ""
    assert [c.text for c in exc2.value.choices] == ["Build 1", "Build 2"]


def test_page_without_links() -> None:
    page = (
        "A guide with no build links.\n"
        "More gear info at https://www.poe.ninja/builds/monk\n"
        "https://maxroll.gg/poe2/builds/x and https://poe.ninja/a (dup)\n"
        "https://poe.ninja/a\n"
    )
    fetcher = FakeFetcher({FORUM: Doc(text=page)})
    with pytest.raises(GoalNeedsPaste) as exc:
        resolve_goal(FORUM, "", FakeFactory(fetcher))
    assert exc.value.site == ""
    assert exc.value.link == FORUM
    assert exc.value.message.startswith("No pobb.in link was found on that page.")
    assert "paste it below" in exc.value.message
    # the other build links are listed in order, deduped, labelled with the site name
    assert [(link.url, link.text) for link in exc.value.links] == [
        ("https://www.poe.ninja/builds/monk", "poe.ninja"),
        ("https://maxroll.gg/poe2/builds/x", "Maxroll"),
        ("https://poe.ninja/a", "poe.ninja"),
    ]


def test_manual_sites_are_never_fetched() -> None:
    fetcher = FakeFetcher({})  # any fetch would KeyError
    factory = FakeFactory(fetcher)
    cases = [
        ("https://www.poe.ninja/builds/monk", "poe.ninja"),
        ("https://maxroll.gg/poe2/builds/x", "Maxroll"),
        ("https://www.maxroll.gg/x", "Maxroll"),
        ("https://mobalytics.gg/poe-2/builds/x", "Mobalytics"),
        ("https://moba.lol/abc123", "Mobalytics"),
    ]
    for url, site in cases:
        with pytest.raises(GoalNeedsPaste) as exc:
            resolve_goal(url, "", factory)
        assert exc.value.site == site
        assert exc.value.link == url
        assert exc.value.links == []
        assert exc.value.message == (
            f"{site} does not allow other sites to read its pages. Open the link, copy the Path "
            "of Building code or pobb.in link there, and paste it below."
        )
    assert factory.calls == 0
    # a scheme-less known host is completed with https:// before being shown
    with pytest.raises(GoalNeedsPaste) as exc:
        resolve_goal("poe.ninja/builds/monk", "", factory)
    assert exc.value.site == "poe.ninja"
    assert exc.value.link == "https://poe.ninja/builds/monk"
    # lookalike hosts are not step 5 hosts: they are unsupported
    for url in ("https://poe.ninja.evil.com/x", "https://notmaxroll.gg/x", "https://example.com/x"):
        with pytest.raises(ImportProblem):
            resolve_goal(url, "", factory)
    assert factory.calls == 0


def test_unsupported_and_failed_links() -> None:
    factory = FakeFactory(FakeFetcher({}))
    with pytest.raises(ImportProblem, match="That site is not supported"):
        resolve_goal("https://example.com/guide", "", factory)

    class Broken(FakeFetcher):
        def fetch(self, url: str) -> Doc:
            self.fetched.append(url)
            raise RuntimeError("down")

    broken = Broken({})
    with pytest.raises(ImportProblem, match="Could not read that page"):
        resolve_goal(YOUTUBE, "", FakeFactory(broken))
    assert broken.closes == 1  # closed even when the fetch raised
    # a failed status or an empty page give the same message
    for doc in (Doc(status="error", text=""), Doc(text="   ")):
        with pytest.raises(ImportProblem, match="Could not read that page"):
            resolve_goal(YOUTUBE, "", FakeFactory(FakeFetcher({YOUTUBE: doc})))


def test_code_keeps_source_link() -> None:
    factory = FakeFactory(FakeFetcher({}))
    goal = resolve_goal(CODE, POBB, factory)
    assert goal == GoalCode(code=CODE, url=POBB, label="")
    # invalid links are dropped
    assert resolve_goal(CODE, "not a link", factory).url is None
    assert resolve_goal(CODE, "https://example.com/a b", factory).url is None
    # a poe.ninja link given with a code is kept as-is, not resolved further
    goal = resolve_goal(CODE, "https://www.poe.ninja/builds/monk", factory)
    assert goal.url == "https://www.poe.ninja/builds/monk"
    assert factory.calls == 0


def test_link_in_text() -> None:
    page = f"Check out my build {POBB}."
    fetcher = FakeFetcher({YOUTUBE: Doc(text=page, title="My Build"), POBB: Doc(text=CODE)})
    factory = FakeFactory(fetcher)
    # a sentence with exactly one link uses that link; trailing punctuation is dropped
    goal = resolve_goal(f"Look at {YOUTUBE}. Nice build.", "", factory)
    assert goal == GoalCode(code=CODE, url=POBB, label="My Build")
    # only `link` filled: the link alone is the source
    goal = resolve_goal("", YOUTUBE, factory)
    assert goal == GoalCode(code=CODE, url=POBB, label="My Build")
    # each resolution fetches the page, then the pobb.in page holding the code
    assert fetcher.fetched == [YOUTUBE, POBB, YOUTUBE, POBB]


def test_choice_text_for_links_without_scheme() -> None:
    page = "Early maps: pobb.in/AbC123xYz\nEndgame\nwww.pobb.in/Zzz999yyy"
    fetcher = FakeFetcher({YOUTUBE: Doc(text=page)})
    with pytest.raises(GoalNeedsChoice) as exc:
        resolve_goal(YOUTUBE, "", FakeFactory(fetcher))
    assert [(c.url, c.text) for c in exc.value.choices] == [
        (POBB, "Early maps"),
        ("https://pobb.in/Zzz999yyy", "Endgame"),
    ]


def test_short_video_link_without_scheme() -> None:
    fetcher = FakeFetcher({YOUTUBE: Doc(text=POBB), POBB: Doc(text=CODE)})
    assert resolve_goal("youtu.be/abc123def", "", FakeFactory(fetcher)).url == POBB


def test_pasted_pobb_link_keeps_the_player_link() -> None:
    player = "https://poe.ninja/poe2/profile/x-1/league/character/Bob"
    fetcher = FakeFetcher({POBB: Doc(text=CODE)})
    goal = resolve_goal(POBB, player, FakeFactory(fetcher))
    assert goal == GoalCode(code=CODE, url=player, label="")


@pytest.mark.parametrize(
    ("pasted", "fetched"),
    [
        (FORUM + "/../../view-post/5", FORUM),  # robots.txt forbids view-post
        (FORUM + "/page/2?x=1", FORUM + "/page/2"),
        ("Https://www.YouTube.com/watch?v=abc123def&t=3", YOUTUBE),
    ],
)
def test_only_rebuilt_page_urls_are_fetched(pasted: str, fetched: str) -> None:
    fetcher = FakeFetcher({fetched: Doc(text=POBB), POBB: Doc(text=CODE)})
    assert resolve_goal(pasted, "", FakeFactory(fetcher)).url == POBB
    assert fetcher.fetched == [fetched, POBB]


@pytest.mark.parametrize(
    "pasted",
    [
        "https://www.pathofexile.com/forum/view-post/5",
        "https://www.pathofexile.com/forum/view-thread/\u0661\u0662",  # not ASCII digits
        "https://poe.ninja\\@www.youtube.com/watch?v=abc123def",
        "poe.ninja.evil.com/x",
        "poe.ninja:443/b",
    ],
)
def test_odd_links_are_refused_without_a_fetch(pasted: str) -> None:
    factory = FakeFactory(FakeFetcher({}))
    with pytest.raises(ImportProblem):
        resolve_goal(pasted, "", factory)
    assert factory.calls == 0


def test_choice_text_never_comes_from_another_build() -> None:
    page = "Levelling: pobb.in/abcdefXY\npobb.in/abcdef\nBossing\npobb.in/bbbbbb"
    fetcher = FakeFetcher({YOUTUBE: Doc(text=page)})
    with pytest.raises(GoalNeedsChoice) as exc:
        resolve_goal(YOUTUBE, "", FakeFactory(fetcher))
    assert [c.text for c in exc.value.choices] == ["Levelling", "Build 2", "Bossing"]


def test_pobb_link_without_scheme_in_a_sentence() -> None:
    fetcher = FakeFetcher({POBB: Doc(text=CODE)})
    text = "see pobb.in/AbC123xYz or https://poe.ninja/x"
    assert resolve_goal(text, "", FakeFactory(fetcher)).url == POBB


def test_page_that_redirects_to_a_manual_site_is_not_used() -> None:
    doc = Doc(text=POBB)
    doc.final_url = "https://maxroll.gg/poe2/build-guides/x"  # type: ignore[attr-defined]
    with pytest.raises(ImportProblem, match="Could not read"):
        resolve_goal(YOUTUBE, "", FakeFactory(FakeFetcher({YOUTUBE: doc})))


@pytest.mark.parametrize("junk", ["." * 150_000 + " x", "pobb.in/" * 18_000 + " x", "[(" * 75_000])
def test_huge_junk_is_handled_quickly(junk: str) -> None:
    started = time.monotonic()
    try:
        resolve_goal(junk, "", FakeFactory(FakeFetcher({})))
    except ImportProblem:
        pass
    assert time.monotonic() - started < 2
