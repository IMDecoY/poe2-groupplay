"""PoB engine: one long-lived child process holding a warm Lua runtime.

The parent validates and edits the build XML (``xmlswap``, pure Python) and sends the result to
the child over a pipe; the child (``_lua``) calculates it. Calls are serialised with a lock and
have a timeout; on timeout, crash or EOF the child is killed and the next call starts a fresh
one. The child starts lazily and stops after ``idle_timeout`` seconds without a call.
"""

from __future__ import annotations

import json
import logging
import math
import multiprocessing
import os
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any

from . import xmlswap
from .types import (
    EngineBusy,
    EngineError,
    EngineInputError,
    EngineUnavailable,
    EquippedItem,
    EvalResult,
    Swap,
)

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 15.0  # seconds per evaluation (a normal one takes < 1 s)
DEFAULT_START_TIMEOUT = 120.0  # seconds for the child to load PoB (~3 s normally)
DEFAULT_IDLE_TIMEOUT = 600.0  # seconds until the idle child (~0.5 GB) is stopped
DEFAULT_MAX_EVALUATIONS = 200  # a child is replaced after this many calculations (memory)
TRADE_WEIGHTS_TIMEOUT_FACTOR = 4  # weighting a slot tests hundreds of mods (a few seconds)
MAX_TRADE_ITEMS = 10  # listings per item_texts_from_trade call (one fetch page)
MAX_TRADE_JSON = 400_000
_STAT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")
_CONFIG_NUMBER_TYPES = frozenset({"count", "countAllowZero", "integer", "float"})
MAX_CONFIG_OVERRIDES = 40

ChildTarget = Callable[[Connection, str], None]


def child_main(conn: Connection, pob_dir: str) -> None:
    """Child process entry: load PoB, then answer ``("call", op, kwargs)`` requests.

    Protocol: the child first sends ``("ready", None)`` (or ``("error", message)`` when PoB
    cannot start); every request is answered with ``("ok", result)`` (``result`` is plain
    picklable data, an ``EvalResult`` for ``evaluate``), ``("input_error", text)`` for a request
    PoB refused as invalid (the child stays usable) or ``("error", text)``. ``op`` must be one of
    ``_lua.OPS``. A ``("quit",)`` request or a closed pipe ends the process.
    """
    # Nothing PoB (or a library it loads) prints may reach the server's stdout.
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    os.environ.pop("CI", None)  # HeadlessWrapper skips PoB's ModCache when CI is set
    try:
        from ._lua import PobRuntime

        runtime = PobRuntime(Path(pob_dir))  # also chdir()s to <pob_dir>/src: child only
    except Exception as exc:
        conn.send(("error", f"PoB failed to start: {exc}"))
        return
    conn.send(("ready", None))
    while True:
        try:
            request = conn.recv()
        except (EOFError, OSError):
            return
        if not isinstance(request, tuple) or request[0] == "quit":
            return
        try:
            _, op, kwargs = request
            conn.send(("ok", runtime.call(op, **kwargs)))
        except EngineInputError as exc:
            conn.send(("input_error", str(exc)))
        except EngineError as exc:
            conn.send(("error", str(exc)))
        except Exception as exc:  # keep the child alive for the next request
            logger.exception("PoB evaluation crashed")
            conn.send(("error", f"PoB evaluation failed: {exc}"))


class PobEngine:
    """The real engine (implements ``types.Engine``).

    ``child_target`` is injectable so tests can use a fake child (see ``child_main`` for the
    protocol).
    """

    def __init__(
        self,
        pob_dir: Path | str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        start_timeout: float = DEFAULT_START_TIMEOUT,
        idle_timeout: float = DEFAULT_IDLE_TIMEOUT,
        max_evaluations: int = DEFAULT_MAX_EVALUATIONS,
        child_target: ChildTarget = child_main,
    ) -> None:
        self.pob_dir = Path(pob_dir).resolve()  # the child chdir()s; keep the path absolute
        self.max_evaluations = max_evaluations
        self._evaluations = 0
        self._rune_names: frozenset[str] | None = None
        self._config_options: list[dict] | None = None
        self.timeout = timeout
        self.start_timeout = start_timeout
        self.idle_timeout = idle_timeout
        self._child_target = child_target
        self._lock = threading.Lock()
        self._proc: Any = None
        self._conn: Connection | None = None
        self._timer: threading.Timer | None = None
        self._closed = False

    # -- public API ---------------------------------------------------------------------------

    def available(self) -> bool:
        return (self.pob_dir / "src" / "HeadlessWrapper.lua").is_file()

    def list_slots(self, pob_xml: str) -> list[str]:
        return xmlswap.list_slots(pob_xml)

    def apply_swaps(self, pob_xml: str, swaps: Sequence[Swap]) -> str:
        return xmlswap.apply_swaps(pob_xml, swaps)

    def evaluate(
        self,
        pob_xml: str,
        swaps: Sequence[Swap] = (),
        custom_mods: Sequence[str] = (),
        *,
        tree: dict | None = None,
        imported_buffs: str | None = None,
        config_overrides: Mapping[str, bool | float] | None = None,
    ) -> EvalResult:
        """Calculate the build with the swaps, custom modifiers, passive tree edit and party
        buffs applied.

        ``tree`` = {"alloc": [node ids], "dealloc": [node ids]} (``info["tree_delta"]`` reports
        the change). ``imported_buffs`` = an ``export_buffs`` document: the build then plays the
        carry that receives those buffs. ``config_overrides`` = Configuration-tab inputs to set
        before calculating, {var: bool | number} (names from ``config_options``; unknown or
        mistyped ones raise ``EngineInputError``).
        """
        # input errors come first: nothing is started for a request that cannot be valid
        overrides = self._config_overrides(config_overrides)
        xml, new_ids, notes = xmlswap.prepare_with_warnings(
            pob_xml, swaps, custom_mods, imported_buffs, overrides
        )
        tree = xmlswap.validate_tree(tree)
        result = self._call(
            "evaluate",
            {
                "xml": xml,
                "new_item_ids": new_ids,
                "tree": tree,
                "curse_shim": imported_buffs is not None,
            },
            self.timeout,
        )
        if notes:
            result = replace(result, warnings=[*notes, *result.warnings])
        return result

    def item_texts(self, pob_xml: str) -> dict[str, EquippedItem]:
        """Every equipped item (and socketed jewel) with its text; pure Python."""
        return xmlswap.item_texts(pob_xml)

    def export_buffs(
        self,
        pob_xml: str,
        swaps: Sequence[Swap] = (),
        custom_mods: Sequence[str] = (),
        *,
        tree: dict | None = None,
        config_overrides: Mapping[str, bool | float] | None = None,
    ) -> str:
        """The buffs this build exports to a party member, as the document PoB's Party import
        reads (``<PathOfBuilding2><Party><ExportedBuffs name=...>``). Feed it to ``evaluate(...,
        imported_buffs=...)`` of the carry. ``config_overrides`` as for ``evaluate``."""
        overrides = self._config_overrides(config_overrides)
        xml, _, _ = xmlswap.prepare_with_warnings(pob_xml, swaps, custom_mods, None, overrides)
        tree = xmlswap.validate_tree(tree)
        out = self._call("export_buffs", {"xml": xml, "tree": tree}, self.timeout)
        xmlswap.parse_buffs(out)  # sanity: what PoB gave us must be valid for the import
        return out

    # -- configuration options and conditions ----------------------------------------------

    def config_options(self) -> list[dict]:
        """PoB's Configuration-tab options (cached): [{var, type, label, default, conditions}].
        ``default`` is the checkbox default; ``conditions`` the ``Condition:`` flags it sets
        (``enemy:`` prefix for enemy conditions)."""
        if self._config_options is None:
            self._config_options = self._call("config_options", {}, self.timeout)
        return self._config_options

    def default_on_config(self, pob_xml: str) -> list[dict]:
        """The check-box options PoB switches ON for every new build (``defaultState = true``),
        and whether this build's export sets them: [{var, label, explicit, value}].

        PoB's export only writes an input when it differs from the default, so ``explicit`` is
        True for an option the export names (``value`` is then what it says); otherwise the
        option is on only because PoB assumes so (``value`` True). Such an assumption can inflate
        a recommendation (e.g. "while your Companion is in your Presence").
        """
        set_inputs = xmlswap.config_inputs(pob_xml)
        out: list[dict] = []
        for opt in self.config_options():
            if opt["type"] != "check" or not opt["default"]:
                continue
            explicit = opt["var"] in set_inputs
            value = bool(set_inputs[opt["var"]]) if explicit else True
            out.append(
                {"var": opt["var"], "label": opt["label"], "explicit": explicit, "value": value}
            )
        return out

    def conditional_lines(
        self,
        pob_xml: str,
        swaps: Sequence[Swap] = (),
        slots: Sequence[str] | None = None,
    ) -> dict[str, list[dict]]:
        """Item lines that only work under a condition, per slot, after the swaps.

        ``slots`` defaults to the slots the swaps touch (every slot when there are no swaps).
        Each row: {line, kind (the item list: "runeModLines", "explicitModLines", ...),
        range, conditions: [{type: Condition | ActorCondition, var, actor?, neg?, any?,
        config_var?}], config_var?}. ``config_var`` names the Configuration-tab option that
        sets the (first positive) condition, when one exists. Only lines with a condition
        tag are listed; disabled variant lines and unparsed lines are skipped.
        """
        xml = xmlswap.prepare(pob_xml, swaps)[0]
        if slots is None:
            known = xmlswap.list_slots(pob_xml)
            slots = [sw.slot for sw in swaps] if swaps else known
        wanted = list(dict.fromkeys(str(x) for x in slots))
        return self._call("conditional_lines", {"xml": xml, "slots": wanted}, self.timeout)

    def condition_sources(self, pob_xml: str) -> dict[str, list[dict]]:
        """What grants a conditional option in this build: {config var: [{skill, item?, slot?}]}.
        Only ``companionInPresence`` (skills that create a companion, e.g. Werewolf Pack from
        Alpha's Howl) is known; other options have no entry."""
        xml = xmlswap.prepare(pob_xml)[0]
        return self._call("condition_sources", {"xml": xml}, self.timeout)

    def _config_overrides(
        self, overrides: Mapping[str, bool | float] | None
    ) -> dict[str, bool | float] | None:
        """Validated copy of ``overrides`` (names against PoB's option list, value types)."""
        if not overrides:
            return None
        if not isinstance(overrides, Mapping) or len(overrides) > MAX_CONFIG_OVERRIDES:
            raise EngineInputError("config_overrides must be a small mapping")
        for name, value in overrides.items():
            if not isinstance(name, str) or not _STAT_NAME.match(name):
                raise EngineInputError(f"invalid config option name {name!r}")
            if not isinstance(value, (bool, int, float)) or (
                not isinstance(value, bool) and not math.isfinite(value)
            ):
                raise EngineInputError(f"config option {name} needs a boolean or a number")
        catalog = {o["var"]: o for o in self.config_options()}
        out: dict[str, bool | float] = {}
        for name, value in overrides.items():
            opt = catalog.get(name)
            if opt is None:
                raise EngineInputError(f"unknown config option {name!r}")
            if opt["type"] == "check" and isinstance(value, bool):
                out[name] = value
            elif opt["type"] in _CONFIG_NUMBER_TYPES and not isinstance(value, bool):
                out[name] = float(value)
            else:
                raise EngineInputError(
                    f"config option {name} ({opt['type']}) cannot take {value!r}"
                )
        return out

    def tree_info(self, pob_xml: str, max_points: int = 6) -> dict:
        """Passive tree facts: points used / budget, allocated nodes, and the notables, keystones
        and jewel sockets reachable within ``max_points`` extra points (with their paths).

        Keys: points_used, points_budget, ascendancy_used, ascendancy_budget, allocated,
        candidates (each: id, name, type, stats, ascendancy, [depends | path, path_length]).
        """
        if isinstance(max_points, bool) or not isinstance(max_points, int):
            raise EngineInputError("max_points must be an integer")
        max_points = max(1, min(max_points, 15))
        xml = xmlswap.prepare(pob_xml)[0]
        info = self._call("tree_info", {"xml": xml, "max_points": max_points}, self.timeout)
        info["allocated"].sort(key=lambda n: n["id"])
        info["candidates"].sort(key=lambda n: (n["path_length"], n["id"]))
        return info

    def rune_names(self) -> frozenset[str]:
        """Every rune / soul core / idol name PoB knows (cached; pass it to ``variants.with_rune``
        as ``known``)."""
        if self._rune_names is None:
            self._rune_names = frozenset(self._call("rune_names", {}, self.timeout))
        return self._rune_names

    def rune_catalog(self, pob_xml: str, slot: str) -> list[dict]:
        """Runes, soul cores and idols that fit the item in ``slot`` (name, type, level_req, stats,
        bonded, limit, ...), sorted by name. See ``variants.best_by_family`` to keep the highest
        tier a character level allows."""
        if slot not in xmlswap.list_slots(pob_xml) or slot.startswith("Jewel "):
            raise EngineInputError(f"slot {slot!r} cannot hold runes")
        xml = xmlswap.prepare(pob_xml)[0]
        data = self._call("rune_catalog", {"xml": xml, "slot": slot}, self.timeout)
        return data["runes"]

    def trade_weights(
        self, pob_xml: str, slot: str, stat_weights: Sequence[dict], max_mods: int = 30
    ) -> dict:
        """PoB's weighted trade query for ``slot`` (no HTTP).

        Takes the engine lock for up to ``timeout * TRADE_WEIGHTS_TIMEOUT_FACTOR`` seconds (it is
        a long calculation) while other callers give up after ``timeout`` with ``EngineBusy``:
        run it on an engine instance of its own when other requests must not be blocked.

        ``stat_weights``: [{"stat": <PoB output key, or "DamageDPS">, "weight": number}, ...].
        Returns {"query_stats": [...the weight group, ready to send...], "weights": [{id, weight,
        mean_stat_diff, invert}, ...] (best first), "base_filters": {...}, "status": "securable"}.
        """
        if slot not in xmlswap.list_slots(pob_xml):
            raise EngineInputError(f"unknown slot {slot!r}")
        weights = _validate_stat_weights(stat_weights)
        # PoB would try to download these (and cannot: there is no HTTP in the child)
        for name in ("QueryMods.lua", "TradeSiteStats.lua"):
            if not (self.pob_dir / "src" / "Data" / name).is_file():
                raise EngineUnavailable(f"PoB install lacks src/Data/{name} (trade weights)")
        if isinstance(max_mods, bool) or not isinstance(max_mods, int) or not 1 <= max_mods <= 60:
            raise EngineInputError("max_mods must be an integer from 1 to 60")
        xml = xmlswap.prepare(pob_xml)[0]
        out = self._call(
            "trade_weights",
            {"xml": xml, "slot": slot, "stat_weights": weights},
            self.timeout * TRADE_WEIGHTS_TIMEOUT_FACTOR,
        )
        out["weights"] = out["weights"][:max_mods]
        for group in out["query_stats"]:
            if group.get("type") == "weight":
                group["filters"] = group["filters"][:max_mods]
        return out

    def item_text_from_trade(self, json_item: dict) -> str:
        """PoB item text for one trade listing (``{"item": {...}, "listing": {...}}`` as in the
        fetch API's ``result`` list, or the bare ``item`` object), via PoB's own conversion."""
        return self.item_texts_from_trade([json_item])[0]

    def item_texts_from_trade(self, listings: Sequence[dict]) -> list[str]:
        """``item_text_from_trade`` for several listings in one round trip (order kept)."""
        if not isinstance(listings, (list, tuple)) or not 1 <= len(listings) <= MAX_TRADE_ITEMS:
            raise EngineInputError(f"give 1 to {MAX_TRADE_ITEMS} trade listings")
        entries = [_trade_entry(item) for item in listings]
        for index, entry in enumerate(entries):
            entry["id"] = str(index)  # PoB iterates with pairs(): rows come back keyed by this
        try:
            # ensure_ascii: lone surrogates would otherwise crash lupa's UTF-8 encoding
            document = json.dumps({"result": entries}, ensure_ascii=True, allow_nan=False)
        except (RecursionError, TypeError, ValueError) as exc:
            raise EngineInputError(f"trade listing cannot be encoded as JSON: {exc}") from exc
        if len(document) > MAX_TRADE_JSON:
            raise EngineInputError("trade listing JSON too large")
        rows = self._call("item_texts_from_trade", {"fetch_json": document}, self.timeout)
        by_id = {str(row.get("id")): row for row in rows if isinstance(row, dict)}
        if len(rows) != len(entries) or len(by_id) != len(entries):
            raise EngineError("PoB converted a different number of listings")
        texts: list[str] = []
        for index in range(len(entries)):
            text = (by_id.get(str(index)) or {}).get("text")
            if not isinstance(text, str) or not text:
                raise EngineError(f"PoB could not convert trade listing {index}")
            texts.append(text)
        return texts

    # -- one request/response round trip ------------------------------------------------------

    def _call(self, op: str, kwargs: dict, timeout: float) -> Any:
        if not self.available():
            raise EngineUnavailable(f"PoB engine not installed (no source in {self.pob_dir})")
        if not self._lock.acquire(timeout=self.timeout):
            raise EngineBusy("PoB engine busy")
        try:
            self._cancel_idle()
            try:
                conn = self._ensure_child()
                try:
                    conn.send(("call", op, kwargs))
                except (OSError, ValueError) as exc:
                    self._kill()
                    raise EngineError(f"PoB engine process is gone: {exc}") from exc
                kind, payload = self._receive(conn, timeout, "calculation")
                self._evaluations += 1
                if kind == "error":
                    # PoB can stay wedged after an error on a bad build (every later load fails
                    # too), so a fresh child serves the next call.
                    self._stop_child()
                elif self.max_evaluations > 0 and self._evaluations >= self.max_evaluations:
                    logger.info("recycling the PoB engine process after %d runs", self._evaluations)
                    self._stop_child()
            finally:
                self._arm_idle()
        finally:
            self._lock.release()
        if kind == "input_error":
            raise EngineInputError(str(payload))  # the child is fine; the request was not
        if kind != "ok":
            raise EngineError(str(payload))
        return payload

    def close(self) -> None:
        """Stop the child (if any). The engine can be used again afterwards."""
        with self._lock:
            self._cancel_idle()
            self._stop_child()

    stop = close

    @property
    def running(self) -> bool:
        proc = self._proc
        return proc is not None and proc.is_alive()

    # -- child management (call with the lock held) ----------------------------------------

    def _ensure_child(self) -> Connection:
        if self._proc is not None and self._conn is not None and self._proc.is_alive():
            return self._conn
        self._kill()
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe()
        proc = ctx.Process(
            target=self._child_target, args=(child, str(self.pob_dir)), daemon=True, name="pob"
        )
        proc.start()
        child.close()
        self._proc, self._conn = proc, parent
        self._evaluations = 0
        logger.info("started PoB engine process %s", proc.pid)
        kind, payload = self._receive(parent, self.start_timeout, "start")
        if kind != "ready":
            self._kill()
            raise EngineError(str(payload))
        return parent

    def _receive(self, conn: Connection, timeout: float, what: str) -> tuple[str, Any]:
        try:
            if not conn.poll(timeout):
                self._kill()
                raise EngineError(f"PoB {what} timed out after {timeout:g} s")
            message = conn.recv()
        except (EOFError, OSError) as exc:
            self._kill()
            raise EngineError("PoB engine process died") from exc
        if not isinstance(message, tuple) or len(message) != 2:
            self._kill()
            raise EngineError("PoB engine sent an unexpected reply")
        return message

    def _kill(self) -> None:
        proc, conn = self._proc, self._conn
        self._proc = self._conn = None
        if proc is not None:
            try:
                if proc.is_alive():
                    proc.kill()
                proc.join(5)
                if not proc.is_alive():
                    proc.close()
            except (OSError, ValueError):
                logger.debug("could not reap PoB child", exc_info=True)
        if conn is not None:
            conn.close()

    def _stop_child(self) -> None:
        proc, conn = self._proc, self._conn
        if proc is not None and conn is not None and proc.is_alive():
            try:
                conn.send(("quit",))
                proc.join(2)
            except (OSError, ValueError):
                pass
        self._kill()

    # -- idle stop ----------------------------------------------------------------------------

    def _arm_idle(self) -> None:
        if self.idle_timeout <= 0 or self._proc is None:
            return
        timer = threading.Timer(self.idle_timeout, self._idle_stop)
        timer.args = (timer,)  # lets the callback tell whether it is still the current timer
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _cancel_idle(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _idle_stop(self, timer: threading.Timer) -> None:
        if not self._lock.acquire(blocking=False):  # a call is running: it re-arms afterwards
            return
        try:
            if self._timer is not timer:  # cancelled / replaced while we waited: stale
                return
            logger.info("stopping idle PoB engine process")
            self._timer = None
            self._stop_child()
        finally:
            self._lock.release()


def _validate_stat_weights(stat_weights: Sequence[dict]) -> list[dict]:
    if not isinstance(stat_weights, (list, tuple)) or not 1 <= len(stat_weights) <= 12:
        raise EngineInputError("stat_weights must be a list of 1 to 12 entries")
    out: list[dict] = []
    for entry in stat_weights:
        stat = entry.get("stat") if isinstance(entry, dict) else None
        weight = entry.get("weight") if isinstance(entry, dict) else None
        if not isinstance(stat, str) or not _STAT_NAME.match(stat):
            raise EngineInputError(f"invalid stat name {stat!r}")
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            raise EngineInputError(f"invalid weight for {stat}")
        if not math.isfinite(weight) or weight == 0:
            raise EngineInputError(f"invalid weight for {stat}")
        out.append({"stat": stat, "weight": float(weight)})
    return out


def _trade_entry(item: object) -> dict:
    """A listing entry in the shape PoB's FetchResultBlock reads (fills what it dereferences)."""
    if not isinstance(item, dict):
        raise EngineInputError("a trade listing must be an object")
    entry = item if "item" in item else {"item": item}
    if not isinstance(entry.get("item"), dict):
        raise EngineInputError("a trade listing needs an 'item' object")
    listing = entry.get("listing") if isinstance(entry.get("listing"), dict) else {}
    price = listing.get("price") if isinstance(listing.get("price"), dict) else {}
    account = listing.get("account") if isinstance(listing.get("account"), dict) else {}
    return {
        **entry,
        "item": {"name": "", **entry["item"]},
        "listing": {
            **listing,
            "price": {"amount": 0, "currency": "", "type": "", **price},
            "account": {"name": "", **account},
        },
    }


# -- module-level default engine --------------------------------------------------------------

_default_lock = threading.Lock()
_default: PobEngine | None = None


def get_engine(pob_dir: Path | str | None = None) -> PobEngine:
    """The process-wide engine for ``settings.pob_dir`` (created on first use)."""
    global _default
    with _default_lock:
        if _default is None or (pob_dir is not None and Path(pob_dir) != _default.pob_dir):
            if _default is not None:
                _default.close()
            if pob_dir is None:
                from ..config import load_settings

                pob_dir = load_settings().pob_dir
            _default = PobEngine(pob_dir)
        return _default


def close_default() -> None:
    """Stop the default engine's child (shutdown hook / tests)."""
    global _default
    with _default_lock:
        engine, _default = _default, None
    if engine is not None:
        engine.close()


def available() -> bool:
    return get_engine().available()


def evaluate(
    pob_xml: str,
    swaps: Sequence[Swap] = (),
    custom_mods: Sequence[str] = (),
    *,
    tree: dict | None = None,
    imported_buffs: str | None = None,
    config_overrides: Mapping[str, bool | float] | None = None,
) -> EvalResult:
    return get_engine().evaluate(
        pob_xml,
        swaps,
        custom_mods,
        tree=tree,
        imported_buffs=imported_buffs,
        config_overrides=config_overrides,
    )


def list_slots(pob_xml: str) -> list[str]:
    return xmlswap.list_slots(pob_xml)


def apply_swaps(pob_xml: str, swaps: Sequence[Swap]) -> str:
    return xmlswap.apply_swaps(pob_xml, swaps)


def item_texts(pob_xml: str) -> dict[str, EquippedItem]:
    return xmlswap.item_texts(pob_xml)


def export_buffs(
    pob_xml: str,
    swaps: Sequence[Swap] = (),
    custom_mods: Sequence[str] = (),
    *,
    tree: dict | None = None,
    config_overrides: Mapping[str, bool | float] | None = None,
) -> str:
    return get_engine().export_buffs(
        pob_xml, swaps, custom_mods, tree=tree, config_overrides=config_overrides
    )


def config_options() -> list[dict]:
    return get_engine().config_options()


def default_on_config(pob_xml: str) -> list[dict]:
    return get_engine().default_on_config(pob_xml)


def conditional_lines(
    pob_xml: str, swaps: Sequence[Swap] = (), slots: Sequence[str] | None = None
) -> dict[str, list[dict]]:
    return get_engine().conditional_lines(pob_xml, swaps, slots)


def condition_sources(pob_xml: str) -> dict[str, list[dict]]:
    return get_engine().condition_sources(pob_xml)


def tree_info(pob_xml: str, max_points: int = 6) -> dict:
    return get_engine().tree_info(pob_xml, max_points)


def rune_catalog(pob_xml: str, slot: str) -> list[dict]:
    return get_engine().rune_catalog(pob_xml, slot)


def rune_names() -> frozenset[str]:
    return get_engine().rune_names()


def trade_weights(
    pob_xml: str, slot: str, stat_weights: Sequence[dict], max_mods: int = 30
) -> dict:
    return get_engine().trade_weights(pob_xml, slot, stat_weights, max_mods)


def item_text_from_trade(json_item: dict) -> str:
    return get_engine().item_text_from_trade(json_item)
