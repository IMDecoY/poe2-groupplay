"""``GET /icons/<path>``: catalog item icons served from the server-side cache (see icons.py)."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse

from poe2gp import icons
from poe2gp.auth import User, require_user

logger = logging.getLogger(__name__)

router = APIRouter()

CACHE_CONTROL = "public, max-age=2592000, immutable"


def _cache(request: Request) -> icons.IconCache:
    cache = getattr(request.app.state, "icon_cache", None)
    if cache is None:
        cache = icons.make_cache(request.app.state.settings)
        request.app.state.icon_cache = cache
    return cache  # type: ignore[no-any-return]


@router.get("/icons/{path:path}")
def get_icon(path: str, request: Request, user: User = Depends(require_user)) -> FileResponse:
    path = icons.canonical(path)
    if request.url.query or not icons.is_allowed(path, icons.known_icon_paths()):
        raise HTTPException(status_code=404, detail="Not found")
    file = _cache(request).get(path)
    if file is None:
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(file, media_type="image/webp", headers={"Cache-Control": CACHE_CONTROL})
