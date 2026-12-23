# syntax=docker/dockerfile:1
# Stage 1: Path of Exile 2 headless PoB source (MIT), pinned to POB_REF.
# Sparse clone of src + runtime/lua + LICENSE; images and old TreeData versions stripped.
FROM docker.io/alpine/git:2.47.2 AS pob

ARG POB_REF=4ca8cb203a5220c38c9be970bf7124c62391b790

RUN git clone -c core.symlinks=false --filter=blob:none --no-checkout \
        https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2 /pob \
 && cd /pob \
 && git sparse-checkout init --cone \
 && git sparse-checkout set src runtime/lua \
 && git checkout --detach "$POB_REF" \
 && find . -type l -delete \
 && find . -mindepth 1 -maxdepth 1 \
        ! -name src ! -name runtime ! -name manifest.xml ! -iname 'LICENSE*' \
        -exec rm -rf {} + \
 && find runtime -mindepth 1 -maxdepth 1 ! -name lua -exec rm -rf {} + \
 && find . \( -name '*.png' -o -name '*.jpg' -o -name '*.jpeg' \
              -o -name '*.dds' -o -name '*.dds.zst' -o -name '*.webp' \) -delete \
 && versions=$(ls src/TreeData | grep -E '^[0-9]+_[0-9]+$' | sort -t_ -k1,1n -k2,2n) \
 && keep=$(printf '%s\n' "$versions" | tail -n 2 | tr '\n' ' ') \
 && for v in $versions; do \
      case " $keep " in *" $v "*) ;; *) rm -rf "src/TreeData/$v";; esac; \
    done \
 && printf '%s\n' "$POB_REF" > POB_REF

FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

# PoB source: root-owned, world-readable; the engine reads it as user 99.
COPY --from=pob /pob /opt/pob

ENV UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    POE2GP_DATA_DIR=/data \
    POE2GP_POB_DIR=/opt/pob

WORKDIR /app

# Dependencies first for layer caching.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev

RUN mkdir -p /data && chown 99:100 /data

USER 99:100

VOLUME /data
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"

CMD ["/app/.venv/bin/poe2gp", "serve", "--host", "0.0.0.0", "--port", "8000"]