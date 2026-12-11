"""One shared party-size label for lists, pages and chips."""

from __future__ import annotations

#: PoE2 group play is 1-6 players; anything else counts as unknown.
MIN_PARTY_SIZE = 1
MAX_PARTY_SIZE = 6


def _as_party_size(value: object) -> int | None:
    """``value`` as a usable party size, or None when missing/outside 1-6."""
    if value is None:
        return None
    try:
        size = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if size < MIN_PARTY_SIZE or size > MAX_PARTY_SIZE:
        return None
    return size


def _players(count: int) -> str:
    return f"{count} player" if count == 1 else f"{count} players"


def party_label(low: int | None, high: int | None, *, short: bool = False) -> str:
    """Render a party size as one label.

    Long form: "3-4 players", "6 players", "1 player", "2+ players",
    "up to 4 players", "any party size". Short form (table cells):
    "3-4", "6", "2+", "<=4", "-". Ranges use an en dash.

    Values outside 1-6 count as unknown; ``low > high`` are swapped.
    """
    lo, hi = _as_party_size(low), _as_party_size(high)
    if lo is not None and hi is not None and lo > hi:
        lo, hi = hi, lo
    if lo is not None and hi is not None:
        if lo == hi:
            return str(lo) if short else _players(lo)
        return f"{lo}–{hi}" if short else f"{lo}–{hi} players"
    if lo is not None:
        return f"{lo}+" if short else f"{lo}+ players"
    if hi is not None:
        return f"≤{hi}" if short else f"up to {hi} players"
    return "—" if short else "any party size"
