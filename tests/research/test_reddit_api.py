"""Reddit Data API client (application-only OAuth) + its use by Fetcher / RedditSearch."""

from __future__ import annotations

import base64
import logging
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest

from poe2gp import __version__
from poe2gp.config import Settings, load_settings
from poe2gp.research._http import Throttle
from poe2gp.research.deps import make_reddit_api
from poe2gp.research.errors import RedditApiError, RedditRateLimited, RedditServerError
from poe2gp.research.fetch import Fetcher
from poe2gp.research.reddit_api import RedditApi
from poe2gp.research.search import RedditSearch, SearxngSearch

from .conftest import FakeClock

CLIENT_ID = "dummy-client-id"
SECRET = "dummy-secret-do-not-log"  # noqa: S105
URL = "https://www.reddit.com/r/PathOfExile2/comments/abc123/"
CREATED = 1780000000.0  # 2026-05-28T20:26:40Z


def _listing(posts: list[dict[str, Any]]) -> dict[str, Any]:
    return {"data": {"children": [{"kind": "t3", "data": p} for p in posts]}}


POST = {
    "id": "abc123",
    "subreddit": "PathOfExile2",
    "title": "Duo aurabot guide",
    "selftext": "x" * 400,
    "created_utc": CREATED,
    "author": "op_user",
    "score": 10,
    "num_comments": 2,
}
THREAD = [
    _listing([POST]),
    {
        "data": {
            "children": [
                {"kind": "t1", "data": {"author": "low", "score": 1, "body": "meh", "replies": ""}},
                {
                    "kind": "t1",
                    "data": {
                        "author": "high",
                        "score": 99,
                        "body": "use a culler",
                        "replies": {
                            "data": {
                                "children": [
                                    {
                                        "kind": "t1",
                                        "data": {"author": "kid", "score": 5, "body": "agreed"},
                                    }
                                ]
                            }
                        },
                    },
                },
                {"kind": "more", "data": {}},
            ]
        }
    },
]


class Api:
    """Mock Reddit: counts calls, can inject per-call API responses."""

    def __init__(self) -> None:
        self.token_calls = 0
        self.api_calls: list[httpx.Request] = []
        self.token_requests: list[httpx.Request] = []
        self.expires_in = 3600
        self.api_responses: list[httpx.Response] = []
        self.hosts: list[str] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.hosts.append(req.url.host)
        if req.url.host == "www.reddit.com" and req.url.path == "/api/v1/access_token":
            self.token_calls += 1
            self.token_requests.append(req)
            return httpx.Response(
                200,
                json={
                    "access_token": f"tok{self.token_calls}",
                    "expires_in": self.expires_in,
                    "token_type": "bearer",
                },
            )
        assert req.url.host == "oauth.reddit.com", req.url
        self.api_calls.append(req)
        if self.api_responses:
            return self.api_responses.pop(0)
        if "/search" in req.url.path:
            return httpx.Response(200, json=_listing([POST]))
        return httpx.Response(200, json=THREAD)


def _api(mock: Api, clock: FakeClock, username: str = "me") -> RedditApi:
    return RedditApi(
        httpx.Client(transport=httpx.MockTransport(mock)),
        CLIENT_ID,
        SECRET,
        username,
        throttle=Throttle(1.0, clock=clock, sleep=clock.sleep),
        clock=clock,
        sleep=clock.sleep,
    )


def test_token_fetched_once_and_reused(clock: FakeClock) -> None:
    mock = Api()
    api = _api(mock, clock)
    api.search("PathOfExile2", "party")
    api.search("PathOfExile2", "duo")
    assert mock.token_calls == 1
    tok = mock.token_requests[0]
    expected = base64.b64encode(f"{CLIENT_ID}:{SECRET}".encode()).decode()
    assert tok.headers["authorization"] == f"Basic {expected}"
    assert tok.content == b"grant_type=client_credentials"
    assert tok.headers["user-agent"] == f"linux:poe2-groupplay:{__version__} (by /u/me)"
    assert all(r.headers["authorization"] == "bearer tok1" for r in mock.api_calls)
    assert all(r.url.host == "oauth.reddit.com" for r in mock.api_calls)


def test_user_agent_without_username(clock: FakeClock) -> None:
    mock = Api()
    _api(mock, clock, username="").search("PathOfExile2", "x")
    assert mock.token_requests[0].headers["user-agent"] == (
        f"linux:poe2-groupplay:{__version__} (by poe2-groupplay)"
    )


def test_expiry_triggers_refresh(clock: FakeClock) -> None:
    mock = Api()
    mock.expires_in = 3600
    api = _api(mock, clock)
    api.search("PathOfExile2", "a")
    clock.now += 3600 - 59  # inside the 60 s refresh margin
    api.search("PathOfExile2", "b")
    assert mock.token_calls == 2
    assert mock.api_calls[-1].headers["authorization"] == "bearer tok2"


def test_401_refreshes_once_and_retries(clock: FakeClock) -> None:
    mock = Api()
    mock.api_responses = [httpx.Response(401, json={"message": "Unauthorized"})]
    api = _api(mock, clock)
    res = api.search("PathOfExile2", "party")
    assert res and mock.token_calls == 2 and len(mock.api_calls) == 2
    assert mock.api_calls[1].headers["authorization"] == "bearer tok2"


def test_repeated_401_raises(clock: FakeClock) -> None:
    mock = Api()
    mock.api_responses = [httpx.Response(401), httpx.Response(401)]
    with pytest.raises(RedditApiError) as exc:
        _api(mock, clock).search("PathOfExile2", "party")
    assert exc.value.status == 401 and len(mock.api_calls) == 2


def test_search_maps_fields(clock: FakeClock) -> None:
    mock = Api()
    res = _api(mock, clock).search("PathOfExile2", "party farming", sort="new", t="week", limit=20)
    r = res[0]
    assert r.url == URL
    assert r.title == "Duo aurabot guide" and r.kind == "reddit"
    assert r.snippet == "x" * 300
    assert r.published_at == datetime.fromtimestamp(CREATED, tz=UTC).isoformat()
    q = mock.api_calls[0].url
    assert q.path == "/r/PathOfExile2/search"
    assert dict(q.params) == {
        "q": "party farming",
        "restrict_sr": "1",
        "sort": "new",
        "t": "week",
        "limit": "20",
        "raw_json": "1",
    }
    # the canonical URL is exactly what the Fetcher routes to the reddit path
    from poe2gp.research.fetch import _REDDIT_THREAD

    assert _REDDIT_THREAD.match(r.url)


def test_thread_text_has_post_and_comments(clock: FakeClock) -> None:
    mock = Api()
    doc = _api(mock, clock).thread(URL)
    assert doc.status == "ok" and doc.kind == "reddit" and doc.url == URL
    assert doc.published_at == datetime.fromtimestamp(CREATED, tz=UTC).isoformat()
    assert "# Duo aurabot guide" in doc.text and "x" * 400 in doc.text
    assert "[comment by u/high, 99 points] use a culler" in doc.text
    assert "[comment by u/kid, 5 points] agreed" in doc.text
    assert doc.text.index("u/high") < doc.text.index("u/low")  # sorted by score
    req = mock.api_calls[0].url
    assert req.path == "/r/PathOfExile2/comments/abc123"
    assert dict(req.params) == {"sort": "top", "limit": "50", "depth": "2", "raw_json": "1"}
    import hashlib

    assert doc.content_hash == hashlib.sha256(doc.text.encode()).hexdigest()


def test_thread_text_is_capped(clock: FakeClock) -> None:
    big = [
        {**POST, "selftext": "s" * 20000},
        {
            "data": {
                "children": [
                    {"kind": "t1", "data": {"author": "w", "score": 3, "body": "c" * 5000}}
                ]
            }
        },
    ]
    big[0] = _listing([big[0]])
    mock = Api()
    mock.api_responses = [httpx.Response(200, json=big)]
    doc = _api(mock, clock).thread(URL)
    assert "s" * 8000 in doc.text and "s" * 8001 not in doc.text
    assert "c" * 2000 in doc.text and "c" * 2001 not in doc.text


def test_wrong_credentials_disable_api_after_one_token_post(
    clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    token_posts = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal token_posts
        assert req.url.host == "www.reddit.com", "no API call without a token"
        token_posts += 1
        return httpx.Response(401, json={"error": "invalid_grant"})

    api = RedditApi(
        httpx.Client(transport=httpx.MockTransport(handler)),
        CLIENT_ID,
        SECRET,
        throttle=Throttle(0),
        clock=clock,
        sleep=clock.sleep,
    )
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            with pytest.raises(RedditApiError):
                api.search("PathOfExile2", "x")
        with pytest.raises(RedditApiError):
            api.thread(URL)
    assert token_posts == 1
    assert caplog.text.count("credentials rejected; disabled for this run") == 1
    # RedditSearch falling back does not re-enable it
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    RedditSearch(client, subs=("PathOfExile2",), throttle=Throttle(0), api=api).search("x")
    assert token_posts == 1


@pytest.mark.parametrize("bad", ["abc\n", "PathOfExile2\n"])
def test_trailing_newline_rejected(clock: FakeClock, bad: str) -> None:
    api = _api(Api(), clock)
    with pytest.raises(ValueError):
        api.search(bad, "x")
    with pytest.raises(ValueError):
        api.thread(f"https://www.reddit.com/r/PathOfExile2/comments/{bad}/")
    with pytest.raises(ValueError):
        api.thread(f"https://www.reddit.com/r/PathOfExile2/comments/abc123/{chr(10)}")


def test_search_skips_post_with_newline_id(clock: FakeClock) -> None:
    mock = Api()
    mock.api_responses = [httpx.Response(200, json=_listing([{**POST, "id": "abc\n"}]))]
    assert _api(mock, clock).search("PathOfExile2", "x") == []


def test_thread_rejects_non_canonical_url(clock: FakeClock) -> None:
    with pytest.raises(ValueError):
        _api(Api(), clock).thread("https://evil.example/r/x/comments/abc/")


def test_rate_limit_header_waits_through_injected_sleep(clock: FakeClock) -> None:
    mock = Api()
    mock.api_responses = [
        httpx.Response(
            200,
            json=_listing([POST]),
            headers={"X-Ratelimit-Remaining": "0.0", "X-Ratelimit-Reset": "30"},
        )
    ]
    api = _api(mock, clock)
    api.search("PathOfExile2", "a")
    start = clock.now
    api.search("PathOfExile2", "b")
    assert clock.now - start >= 29.9
    assert any(s >= 29 for s in clock.sleeps)


def test_plenty_remaining_does_not_wait(clock: FakeClock) -> None:
    mock = Api()
    mock.api_responses = [
        httpx.Response(
            200,
            json=_listing([POST]),
            headers={"X-Ratelimit-Remaining": "90", "X-Ratelimit-Reset": "300"},
        )
    ]
    api = _api(mock, clock)
    api.search("PathOfExile2", "a")
    api.search("PathOfExile2", "b")
    assert all(s < 5 for s in clock.sleeps)  # only the 1 s throttle


def test_calls_are_throttled(clock: FakeClock) -> None:
    mock = Api()
    api = _api(mock, clock)
    api.search("PathOfExile2", "a")
    api.search("PathOfExile2", "b")
    assert clock.sleeps == [pytest.approx(1.0)]  # second call waited out the 1 s interval


@pytest.mark.parametrize(("status", "exc"), [(429, RedditRateLimited), (503, RedditServerError)])
def test_429_and_5xx_raise_typed_error_without_retry(
    clock: FakeClock, status: int, exc: type[RedditApiError]
) -> None:
    mock = Api()
    mock.api_responses = [httpx.Response(status)]
    api = _api(mock, clock)
    with pytest.raises(exc):
        api.search("PathOfExile2", "a")
    assert len(mock.api_calls) == 1
    with pytest.raises(exc):  # cooldown: fails fast, no new network call
        api.search("PathOfExile2", "b")
    assert len(mock.api_calls) == 1
    clock.now += 61
    assert api.search("PathOfExile2", "c")  # recovered after the cooldown


def test_secret_and_token_never_logged(clock: FakeClock, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    mock = Api()
    mock.api_responses = [httpx.Response(401), httpx.Response(429)]
    api = _api(mock, clock)
    with pytest.raises(RedditApiError):
        api.search("PathOfExile2", "a")
    api2 = _api(Api(), clock)
    api2.search("PathOfExile2", "b")
    api2.thread(URL)
    text = caplog.text
    assert SECRET not in text and "tok1" not in text and "bearer" not in text.lower()
    assert base64.b64encode(f"{CLIENT_ID}:{SECRET}".encode()).decode() not in text


# ----------------------------------------------------------------- Fetcher / RedditSearch


def test_fetcher_uses_api_without_robots(clock: FakeClock) -> None:
    mock = Api()
    api = _api(mock, clock)
    other_hosts: list[str] = []

    def web(req: httpx.Request) -> httpx.Response:
        other_hosts.append(f"{req.url.host}{req.url.path}")
        return httpx.Response(404)

    fetcher = Fetcher(
        httpx.Client(transport=httpx.MockTransport(web)),
        throttle=Throttle(0),
        reddit_api=api,
    )
    doc = fetcher.fetch(URL)
    assert doc.status == "ok" and "use a culler" in doc.text
    assert other_hosts == []  # no robots.txt, no old.reddit.com
    assert "oauth.reddit.com" in mock.hosts


def test_fetcher_falls_back_when_api_fails(clock: FakeClock) -> None:
    mock = Api()
    mock.api_responses = [httpx.Response(500)]
    seen: list[str] = []

    def web(req: httpx.Request) -> httpx.Response:
        seen.append(f"{req.url.host}{req.url.path}")
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        return httpx.Response(404)

    fetcher = Fetcher(
        httpx.Client(transport=httpx.MockTransport(web)),
        throttle=Throttle(0),
        reddit_api=_api(mock, clock),
    )
    doc = fetcher.fetch(URL, snippet="a snippet")
    assert doc.status == "snippet" and doc.text == "a snippet"
    assert "old.reddit.com/robots.txt" in seen  # old path still honours robots


def test_reddit_search_api_primary_and_fallback(
    clock: FakeClock, load_json: Callable[[str], Any]
) -> None:
    mock = Api()
    other: list[str] = []

    def web(req: httpx.Request) -> httpx.Response:
        other.append(req.url.host)
        return httpx.Response(200, json=load_json("searxng_general.json"))

    client = httpx.Client(transport=httpx.MockTransport(web))
    search = RedditSearch(
        client,
        SearxngSearch(client, "http://searx.test"),
        subs=("PathOfExile2",),
        throttle=Throttle(0),
        api=_api(mock, clock),
    )
    res = search.search("party")
    assert [r.url for r in res] == [URL] and other == []
    assert dict(mock.api_calls[0].url.params)["sort"] == "new"


def test_reddit_search_windowed_uses_wide_t_and_top(clock: FakeClock) -> None:
    mock = Api()
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    search = RedditSearch(
        client,
        subs=("PathOfExile2",),
        throttle=Throttle(0),
        api=_api(mock, clock),
        today=lambda: date(2026, 6, 1),
    )
    search.search("party", after="2026-05-01", before="2026-05-15")  # 31 days old
    got = [(r.url.params["sort"], r.url.params["t"]) for r in mock.api_calls]
    assert got == [("new", "month"), ("top", "year")]
    assert {r.url.params["limit"] for r in mock.api_calls} == {"100"}  # windowed: full page
    mock.api_calls.clear()
    search.search("party", after="2025-01-01", before="2025-02-01")
    got = [(r.url.params["sort"], r.url.params["t"]) for r in mock.api_calls]
    assert got == [("new", "all"), ("top", "all")]


def test_reddit_search_falls_back_when_api_raises(
    clock: FakeClock, load_json: Callable[[str], Any], caplog: pytest.LogCaptureFixture
) -> None:
    mock = Api()
    mock.api_responses = [httpx.Response(429)]
    queries: list[str] = []

    def web(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "old.reddit.com":
            return httpx.Response(403)
        queries.append(req.url.params["q"])
        return httpx.Response(200, json=load_json("searxng_general.json"))

    client = httpx.Client(transport=httpx.MockTransport(web))
    search = RedditSearch(
        client,
        SearxngSearch(client, "http://searx.test"),
        subs=("PathOfExile2", "pathofexile"),
        throttle=Throttle(0),
        api=_api(mock, clock),
    )
    with caplog.at_level(logging.WARNING):
        res = search.search("party")
    assert len(mock.api_calls) == 1  # not retried for the second sub
    assert queries == [
        "site:reddit.com/r/PathOfExile2 party",
        "site:reddit.com/r/pathofexile party",
    ]
    assert res and all(r.extra.get("fallback") == "searxng" for r in res)
    assert "Reddit API search failed" in caplog.text


# ------------------------------------------------------------------------ settings / deps


def test_settings_and_make_reddit_api() -> None:
    base = {"POE2GP_SECRET_KEY": "k"}
    s = load_settings(base)
    assert not s.reddit_configured and make_reddit_api(s, httpx.Client()) is None
    s = load_settings({**base, "POE2GP_REDDIT_CLIENT_ID": "i"})
    assert not s.reddit_configured
    s = load_settings(
        {
            **base,
            "POE2GP_REDDIT_CLIENT_ID": "i",
            "POE2GP_REDDIT_CLIENT_SECRET": SECRET,
            "POE2GP_REDDIT_USERNAME": "bob",
        }
    )
    assert s.reddit_configured and s.reddit_username == "bob"
    assert SECRET not in repr(s)
    assert isinstance(make_reddit_api(s, httpx.Client()), RedditApi)
    assert Settings().research_supplement_fetches == 20
