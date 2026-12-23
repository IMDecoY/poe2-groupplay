# poe2-groupplay

A self-hosted knowledge base for **Path of Exile 2 group play**: it tracks leagues,
researches builds / methods / mechanics from community sources (websites, videos,
patch notes) with an LLM-assisted pipeline, and serves a browsable, ranked web app
so your group knows what is worth playing *early* in a league.

## Quick start

```bash
uv sync                      # install dependencies
cp .env.example .env         # then fill in POE2GP_SECRET_KEY (and anything else you need)

uv run poe2gp leagues sync   # sync leagues from poe.ninja + trade2
uv run poe2gp seed           # load the bundled Forbidden Rites seed data (optional)
uv run poe2gp research --league forbiddenrites   # run the research pipeline
uv run poe2gp serve          # web app on http://127.0.0.1:8000
```

## CLI usage

```
poe2gp serve [--host HOST] [--port PORT]     Run the web server
poe2gp leagues sync                          Sync leagues from poe.ninja + trade2
poe2gp seed                                  Load the bundled Forbidden Rites seed data
poe2gp research --league SLUG                Run the research pipeline for a league
    [--mode normal|...] [--backend local|...] [--max-fetches N] [--max-queries N]
    [--reprocess] [--report PATH] [--html PATH]
poe2gp report --run ID [--out PATH] [--html PATH]
                                              Re-render the report of a stored run
poe2gp backtest --league SLUG [--out PATH]   How early could each method/build have been known?
```

Data lives in `POE2GP_DATA_DIR` (default `./data`): a SQLite database plus uploads.

## Path of Building

The build planner evaluates PoB codes with the real Path of Exile 2 calculator:
a headless Lua engine driven by [Path of Exile Building
(PoE2)](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2) from the
PathOfBuilding Community, MIT licensed. Its source is bundled (pinned commit,
images and old tree data stripped) and read via `POE2GP_POB_DIR` — see
[docs/deploy.md](docs/deploy.md#build-planner--pob-engine).

## Development

```bash
make test     # pytest
make lint     # ruff check
make fmt      # ruff format + fix
make run      # serve
make docker-test   # build the Docker image and smoke-test it
```

Deployment (Docker, Unraid, Cloudflare Tunnel, worker): see [docs/deploy.md](docs/deploy.md).