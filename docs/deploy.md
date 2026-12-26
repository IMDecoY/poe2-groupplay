# Deployment

## Build & push (container registry)

```bash
docker build -t registry.example.com/you/poe2-groupplay:latest .
docker push registry.example.com/you/poe2-groupplay:latest
```

Smoke-test locally: `make docker-test` (builds the image and runs `poe2gp --help`
inside a read-only container).

## Docker Compose

`deploy/docker-compose.yml` runs the app (read-only, `cap_drop ALL`,
`no-new-privileges`) with `./data:/data` and `../.env` for configuration,
bound to `127.0.0.1:8000`. It also defines an optional SearXNG service
(`deploy/searxng/settings.yml`, mounted read-only) under the `searxng` profile:

```bash
docker compose -f deploy/docker-compose.yml up -d              # app only
docker compose -f deploy/docker-compose.yml --profile searxng up -d
```

The second command also starts the SearXNG service on the `internal` network;
the app reaches it via `POE2GP_SEARXNG_URL` (defaults to `http://searxng:8080`).

Before the first start, create the bind-mounted data directory with the right
ownership (container runs as UID 99 / GID 100):

```bash
mkdir -p deploy/data && chown 99:100 deploy/data
```

`SEARXNG_SECRET` must be set in `.env` when using `--profile searxng`. Set
SEARXNG_SECRET (e.g. `openssl rand -hex 32`) before enabling the searxng
profile; SearXNG refuses to start without it.

## Unraid template

`deploy/unraid/poe2gp.xml` — add via *Docker → Add Container*:

- Repository: `registry.example.com/you/poe2-groupplay:latest`
- Network: `dockernet`
- Path `/mnt/user/appdata/poe2-groupplay` → `/data`
- Port: `8000`
- Extra params: `--read-only --tmpfs /tmp --cap-drop ALL --user 99:100`

Template env vars: `POE2GP_SECRET_KEY` (masked), `POE2GP_PUBLIC_URL`,
`POE2GP_ADMIN_USER`, `POE2GP_ADMIN_PASSWORD` (masked), `POE2GP_TRUST_PROXY=1`,
`POE2GP_SEARXNG_URL`, `POE2GP_QWEN_URL`, `POE2GP_FIRECRAWL_URL`,
`POE2GP_SCHEDULE=league-start`, `POE2GP_WORKER_TOKEN` (masked),
`POE2GP_NTFY_URL`, `POE2GP_DISCORD_WEBHOOK` (masked).

### SearXNG on Unraid (at go-live)

If research runs against a SearXNG you already host elsewhere, point
`POE2GP_SEARXNG_URL` at it. Otherwise, on Unraid the site gets its own instance,
`deploy/unraid/poe2gp-searxng.xml`, on the same `dockernet` network and without a
published port:

1. Copy `deploy/searxng/settings.yml` to
   `/mnt/user/appdata/poe2-groupplay/searxng/settings.yml` (readable by others,
   e.g. mode 0644). Its engine list turns on bing, yahoo and yandex and turns off
   duckduckgo, qwant and wikidata, which were blocked or rate-limited from a home
   connection in Dec 2026.
2. Add the template, set **Secret** (`openssl rand -hex 32`), start it.
3. Leave the site's `POE2GP_SEARXNG_URL` at its default `http://poe2gp-searxng:8080`.

The container runs as UID 977 with `--read-only`, tmpfs for `/tmp` and the cache,
all capabilities dropped and `no-new-privileges` (tested). Check it from the
Unraid shell:
`docker exec poe2-groupplay /app/.venv/bin/python -c "import httpx;print(len(httpx.get('http://poe2gp-searxng:8080/search',params={'q':'path of exile 2','format':'json'}).json()['results']))"`
(should print a number above 0). If an engine starts failing, the response's
`unresponsive_engines` names it; adjust the `engines:` list in `settings.yml` and
restart the container.

## Cloudflare Tunnel

Point a hostname (e.g. `poe2.example.com`) at `http://<unraid-ip>:8000`.
Then set:

- `POE2GP_TRUST_PROXY=1` — read the client IP from the `CF-Connecting-IP`
  header sent by Cloudflare Tunnel (not `X-Forwarded-*`)
- `POE2GP_PUBLIC_URL=https://poe2.example.com` — absolute links/redirects; set it to the
  external URL, otherwise invite and reset links are built from the request's own
  (possibly internal) address

## First login & invites

On first start the admin account is created from `POE2GP_ADMIN_USER` /
`POE2GP_ADMIN_PASSWORD`. Log in, then generate invite links from the
admin page to add members. Members change their own password under
**Account** (this signs out their other sessions). If someone is locked out,
an admin uses **Reset password** on the users page to create a single-use link
(valid 24 hours, shown once); the user sets a new password there and then logs
in. Reset links, like invite codes, are redacted from the access log.

## Worker (research loop) on the worker host

The container runs the web app only; the research worker runs on the
worker host (the machine with Claude Code, Qwen, SearXNG and Firecrawl) as a systemd **user** unit (`deploy/systemd/poe2gp-worker.service`):

```bash
mkdir -p ~/.config/poe2gp
# write ~/.config/poe2gp/worker.env with POE2GP_SITE_URL, POE2GP_WORKER_TOKEN, etc.
cp deploy/systemd/poe2gp-worker.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now poe2gp-worker
```

## Schedule presets

`POE2GP_SCHEDULE` selects the worker's cadence:

| Preset         | Behaviour                                              |
| -------------- | ------------------------------------------------------ |
| `league-start` | Research aggressively at league start, then back off  |
| `steady`       | Constant low-rate polling                              |
| `off`          | No automatic research (run `poe2gp research` manually) |

## Reddit API (optional)

> **Status (2026-12-09):** Reddit no longer lets new accounts create "script" apps ("The reddit API is closed"). Without credentials, research uses Reddit only through search-engine snippets (titles and excerpts, low weight). The settings below stay supported in case access reopens.

`www.reddit.com/robots.txt` disallows crawlers, so without credentials Reddit content is
limited to search-engine snippets. With a Reddit "script" app the site uses Reddit's official
Data API instead:

1. Create an app at <https://www.reddit.com/prefs/apps>, type "script" (the redirect URI
   `http://localhost:8080` is unused but required).
2. Set `POE2GP_REDDIT_CLIENT_ID` (under the app name), `POE2GP_REDDIT_CLIENT_SECRET` and
   `POE2GP_REDDIT_USERNAME` (your Reddit username, sent in the User-Agent) on the site container.

It is used read-only through application-only OAuth under Reddit's Data API terms, for
non-commercial use. Rate limits are honoured (about 1 request/s). Without all of id and
secret the old snippet behaviour is unchanged.

With an agent research backend the site also runs a small local supplement run before queueing
each scheduled agent run (YouTube always, Reddit when the API is configured; budget
`POE2GP_RESEARCH_SUPPLEMENT_FETCHES`, default 20, `0` disables it), because the agent worker
cannot read dated YouTube or Reddit content itself.

At the end of every local run (and of that supplement run) a gear stage looks for public
Path of Building codes (`pobb.in/<id>` pages, allowed by robots.txt) and Maxroll build guides
for the best-scored builds, decodes the PoBs offline, and fills build gear, skills and PoB links
from the ones that match the build's ascendancy, main skill and the league's patch. Budgets:
`POE2GP_RESEARCH_GEAR_BUILDS` and `POE2GP_RESEARCH_GEAR_FETCHES`. Run it by hand with
`poe2gp gear --league <slug> [--build ID ...]`.

## Backups

Everything lives under `/data` (SQLite DB + uploads). The DB is safe to copy
while running thanks to SQLite's online backup API:

```bash
sqlite3 /data/poe2gp.db ".backup '/data/backups/poe2gp-$(date +%F).db'"
```

Back up the `data/` directory (or its share) and you can restore fully.

## Build planner / PoB engine

The build planner evaluates PoB codes by running the real Path of Exile 2
calculator headlessly, in a Lua child process (lupa). The PoB source it needs
ships inside the image at `/opt/pob`: a sparse, stripped clone of
[PathOfBuilding-PoE2](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2)
(MIT) containing only `src/` and `runtime/lua/` — no images, only the two
newest passive-tree data versions — plus a `POB_REF` file recording the pinned
commit. The engine reads it from `POE2GP_POB_DIR` (default `/opt/pob` in the
image, `<data_dir>/pob` locally); point it elsewhere to override.

While an evaluation runs, the Lua child holds ~0.5 GB RSS. It starts lazily on
first use and is stopped after 10 minutes of idleness, so the memory comes back
when the planner is not in use.

To update PoB, rebuild the image with a new commit:

```bash
docker build --build-arg POB_REF=<new-commit-sha> -t poe2-groupplay:latest .
```

The default `POB_REF` is the pin recorded in the Dockerfile; the exact ref the
running image uses is in `/opt/pob/POB_REF`.

## Environment variables

| Variable | Purpose |
| --- | --- |
| `POE2GP_DATA_DIR` | Data directory (default `./data`; `/data` in Docker) |
| `POE2GP_POB_DIR` | Path of Building source for the build planner (default `/opt/pob` in Docker, `<data_dir>/pob` locally) |
| `POE2GP_SECRET_KEY` | Session signing secret (required by the web app) |
| `POE2GP_ADMIN_USER` / `POE2GP_ADMIN_PASSWORD` | First-run admin account |
| `POE2GP_CONTACT` | Shown in the footer |
| `POE2GP_TRUST_PROXY` | `1` behind a reverse proxy / tunnel |
| `POE2GP_PUBLIC_URL` | Public base URL |
| `POE2GP_QWEN_URL` / `POE2GP_QWEN_MODEL` | Local LLM backend |
| `POE2GP_SEARXNG_URL` | Web search backend |
| `POE2GP_SEARXNG_FALLBACK_ENGINES` | Engines retried when SearXNG reports its default engines as failed (default `bing,yahoo,yandex`; empty disables the retry) |
| `POE2GP_RESEARCH_CHINESE` | Also search Chinese sources: Bilibili, Tieba and Chinese guide sites via yandex/quark/bing/360search (default `true`) |
| `POE2GP_FIRECRAWL_URL` | Page extraction backend |
| `POE2GP_HERMES_BIN` / `POE2GP_CLAUDE_BIN` | CLI agent backends |
| `POE2GP_RESEARCH_BACKEND` | Default research backend (`local` / others) |
| `POE2GP_RESEARCH_MAX_*` | Research pipeline budget knobs |
| `POE2GP_SCHEDULE` | Worker schedule preset (`league-start` / `steady` / `off`) |
| `POE2GP_WORKER_TOKEN` | Token the worker uses to reach the app |
| `POE2GP_NTFY_URL` / `POE2GP_DISCORD_WEBHOOK` | Notifications |
| `POE2GP_REDDIT_CLIENT_ID` / `POE2GP_REDDIT_CLIENT_SECRET` / `POE2GP_REDDIT_USERNAME` | Reddit Data API (optional) |
| `POE2GP_RESEARCH_SUPPLEMENT_FETCHES` | Fetch budget of the dated-sources supplement run before agent runs (default 20, 0 = off) |
| `POE2GP_RESEARCH_GEAR_BUILDS` | Builds the gear stage checks per pass, best-confidence first (default 12, 0 = off) |
| `POE2GP_RESEARCH_GEAR_FETCHES` | Fetch budget per gear pass for pobb.in PoB pages and Maxroll guides (default 40) |
| `POE2GP_RESEARCH_CAIMOGU_POSTS` | `/post/` links followed per fetched caimogu.cc board/circle page; they are fetched in the same run (robots.txt respected, counted against the fetch budget; default 8, 0 = off) |
| `POE2GP_MOBALYTICS_PERMITTED` | Default `false`: mobalytics.gg refuses automated access, so it is searched for snippets only. **Only with written permission from Mobalytics** set this to `true`: the host is then fetched like any other (robots.txt and any block are still respected) |
| `POE2GP_GGG_CLIENT_ID` / `POE2GP_GGG_CLIENT_SECRET` | Path of Exile API |

## Going back to a version before migration 025

Restore the database backup from before the update together with the old image. The old app on the
new database would list the "You decide" options as ranked ones and calculate plan steps with gem,
attribute or tree edits (or kept runes) without them.
