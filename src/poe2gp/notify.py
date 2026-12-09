"""Outbound alerts via ntfy and Discord webhooks."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Mapping
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit

import httpx

from poe2gp.config import Settings
from poe2gp.trends import _iso_z, emerging_entities

logger = logging.getLogger(__name__)
# httpx logs every request URL at INFO, which would expose the webhook token / ntfy topic.
logging.getLogger("httpx").setLevel(logging.WARNING)

_DISCORD_LIMIT = 1900


def _ntfy_payload(ntfy_url: str, title: str, message: str, url: str | None) -> tuple[str, dict]:
    """Split ``https://host/topic`` into the JSON-publish endpoint and body.

    JSON publishing keeps non-ASCII titles out of HTTP headers.
    """
    parts = urlsplit(ntfy_url)
    topic = parts.path.strip("/")
    endpoint = urlunsplit((parts.scheme, parts.netloc, "/", "", ""))
    body: dict = {"topic": topic, "title": title, "message": message, "tags": ["crossed_swords"]}
    if url:
        body["click"] = url
    return endpoint, body


def _log_failure(channel: str, exc: Exception) -> None:
    """Log without the exception text: httpx errors embed the webhook/topic URL."""
    if isinstance(exc, httpx.HTTPStatusError):
        logger.warning("%s alert failed: HTTP %d", channel, exc.response.status_code)
    else:
        logger.warning("%s alert failed: %s", channel, type(exc).__name__)


def send_alert(
    settings: Settings, client: httpx.Client, *, title: str, message: str, url: str | None = None
) -> list[str]:
    """Send an alert to configured channels; return the names of channels sent."""
    sent: list[str] = []
    if settings.ntfy_url:
        try:
            endpoint, body = _ntfy_payload(settings.ntfy_url, title, message, url)
            resp = client.post(endpoint, json=body)
            resp.raise_for_status()
            sent.append("ntfy")
        except (httpx.HTTPError, ValueError) as exc:
            _log_failure("ntfy", exc)
    if settings.discord_webhook:
        content = f"**{title}**\n{message}"
        if url:
            content += f"\n{url}"
        payload = {"content": content[:_DISCORD_LIMIT], "allowed_mentions": {"parse": []}}
        try:
            resp = client.post(settings.discord_webhook, json=payload)
            resp.raise_for_status()
            sent.append("discord")
        except (httpx.HTTPError, ValueError) as exc:
            _log_failure("discord", exc)
    return sent


def alert_emerging(
    conn: sqlite3.Connection,
    settings: Settings,
    client: httpx.Client,
    league: Mapping,
    now: datetime,
    *,
    base_url: str,
) -> int:
    """Alert about emerging entities not yet announced; return how many were alerted."""
    alerted = 0
    now_iso = _iso_z(now)
    if not (settings.ntfy_url or settings.discord_webhook):
        return 0
    for entity in emerging_entities(conn, league["id"], now):
        key = f"alert.{league['id']}.{entity['entity_type']}.{entity['id']}"
        already = conn.execute("SELECT 1 FROM settings WHERE key = ?", (key,)).fetchone()
        if already is not None:
            continue
        section = "methods" if entity["entity_type"] == "method" else "builds"
        url = f"{base_url}/l/{league['slug']}/{section}/{entity['id']}"
        title = f"Emerging in {league['name']}: {entity['name']}"
        message = f"trend {entity['trend_score']:.1f}, {entity['sources_72h']} sources in 72h"
        sent = send_alert(settings, client, title=title, message=message, url=url)
        if sent:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, now_iso),
            )
            alerted += 1
    return alerted
