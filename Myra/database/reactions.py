"""
MongoDB persistence + fast in-memory cache for the Multi-Account Reaction Manager.

Collections (on ``bot_mongo["ReactionDB"]``):
    - ``groups``   : discovered & approved groups across connected userbots
    - ``settings`` : global reaction settings (monitoring, scope, emojis, pacing)
    - ``stats``    : global, per-account, and per-group reaction counters
    - ``history``  : recent reaction attempts (no secrets/sessions ever stored)
"""

import asyncio
import time
from collections import deque

from Myra import LOGGER, bot_mongo

REACTION_DB = bot_mongo["ReactionDB"] if bot_mongo is not None else None
GROUPS_COL = REACTION_DB["groups"] if REACTION_DB is not None else None
SETTINGS_COL = REACTION_DB["settings"] if REACTION_DB is not None else None
STATS_COL = REACTION_DB["stats"] if REACTION_DB is not None else None
HISTORY_COL = REACTION_DB["history"] if REACTION_DB is not None else None

DEFAULT_EMOJIS = ["❤️", "👍", "🔥", "🥰", "👏", "🤩", "🎉", "😁", "💯", "👌"]

DEFAULT_SETTINGS = {
    "_id": "global",
    "monitoring": True,
    "group_filter_mode": "all",  # "approved" | "all"
    "selected_emojis": list(DEFAULT_EMOJIS),
    "per_account_emojis": {},
    "per_group_emojis": {},
    "pace_seconds": 1.0,
    "max_queue_size": 500,
    "duplicate_protection": True,
}

# ── Fast in-memory state (zero-latency reads inside message handlers) ────────
_settings_cache: dict = dict(DEFAULT_SETTINGS)
_approved_chat_ids: set[int] = set()
_groups_cache: dict[int, dict] = {}
_loaded: bool = False
_indexes_ready: bool = False

_stats_cache: dict = {
    "processed": 0,
    "success": 0,
    "skipped": 0,
    "failed": 0,
    "accounts": {},
    "groups": {},
}
_recent_history: deque = deque(maxlen=100)
_stats_dirty: bool = False


async def ensure_indexes():
    """Create MongoDB indexes once."""
    global _indexes_ready
    if _indexes_ready or REACTION_DB is None:
        return
    try:
        await GROUPS_COL.create_index("chat_id", unique=True)
        await GROUPS_COL.create_index("approved")
        await HISTORY_COL.create_index([("ts", -1)])
        _indexes_ready = True
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug(f"ReactionDB index setup skipped: {exc}")


async def load_state(force: bool = False):
    """Load reaction settings, approved groups, and stats into memory."""
    global _loaded, _settings_cache, _approved_chat_ids, _groups_cache, _stats_cache
    if _loaded and not force:
        return
    await ensure_indexes()

    if SETTINGS_COL is not None:
        try:
            doc = await SETTINGS_COL.find_one({"_id": "global"})
            if doc:
                merged = dict(DEFAULT_SETTINGS)
                merged.update(doc)
                _settings_cache = merged
            else:
                await SETTINGS_COL.update_one(
                    {"_id": "global"},
                    {"$setOnInsert": dict(DEFAULT_SETTINGS)},
                    upsert=True,
                )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning(f"⚠️ Could not load ReactionDB settings: {exc}")

    if GROUPS_COL is not None:
        try:
            new_groups = {}
            new_approved = set()
            async for g in GROUPS_COL.find({}):
                cid = g.get("chat_id")
                if cid is not None:
                    cid = int(cid)
                    new_groups[cid] = g
                    if g.get("approved"):
                        new_approved.add(cid)
            _groups_cache = new_groups
            _approved_chat_ids = new_approved
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning(f"⚠️ Could not load ReactionDB groups: {exc}")

    if STATS_COL is not None:
        try:
            sdoc = await STATS_COL.find_one({"_id": "global"})
            if sdoc:
                _stats_cache = {
                    "processed": int(sdoc.get("processed", 0)),
                    "success": int(sdoc.get("success", 0)),
                    "skipped": int(sdoc.get("skipped", 0)),
                    "failed": int(sdoc.get("failed", 0)),
                    "accounts": dict(sdoc.get("accounts", {})),
                    "groups": dict(sdoc.get("groups", {})),
                }
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning(f"⚠️ Could not load ReactionDB stats: {exc}")

    _loaded = True


def get_settings_sync() -> dict:
    """Instant in-memory settings read for handlers."""
    return _settings_cache


def is_group_allowed_sync(chat_id: int) -> bool:
    """True if reactions are allowed in *chat_id* under current scope."""
    if not _settings_cache.get("monitoring", True):
        return False
    mode = _settings_cache.get("group_filter_mode", "all")
    if mode == "approved":
        return int(chat_id) in _approved_chat_ids
    return True


def get_emojis_for_target_sync(account_id: str, chat_id: int) -> list[str]:
    """Resolve emoji pool: per-group > per-account > global > default."""
    per_group = (_settings_cache.get("per_group_emojis") or {}).get(str(chat_id))
    if per_group:
        return list(per_group)
    per_acc = (_settings_cache.get("per_account_emojis") or {}).get(account_id)
    if per_acc:
        return list(per_acc)
    global_pool = _settings_cache.get("selected_emojis")
    if global_pool:
        return list(global_pool)
    return list(DEFAULT_EMOJIS)


async def update_settings(patch: dict) -> dict:
    """Update settings in memory and persist to MongoDB."""
    await load_state()
    _settings_cache.update(patch)
    if SETTINGS_COL is not None:
        try:
            await SETTINGS_COL.update_one(
                {"_id": "global"},
                {"$set": patch},
                upsert=True,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning(f"⚠️ Failed to persist ReactionDB settings: {exc}")
    return _settings_cache


async def upsert_group(group_doc: dict):
    """Save or update a discovered group without overwriting its `approved` flag."""
    await load_state()
    chat_id = int(group_doc["chat_id"])
    existing = _groups_cache.get(chat_id, {})
    approved = existing.get("approved", group_doc.get("approved", False))
    merged = {
        **existing,
        **group_doc,
        "chat_id": chat_id,
        "approved": approved,
        "updated_at": time.time(),
    }
    _groups_cache[chat_id] = merged
    if approved:
        _approved_chat_ids.add(chat_id)

    if GROUPS_COL is not None:
        try:
            to_set = {k: v for k, v in merged.items() if k != "_id"}
            await GROUPS_COL.update_one(
                {"chat_id": chat_id},
                {"$set": to_set},
                upsert=True,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug(f"Group upsert failed for {chat_id}: {exc}")


async def set_group_approved(chat_id: int, approved: bool) -> bool:
    """Approve or unapprove a group for reactions."""
    await load_state()
    chat_id = int(chat_id)
    if approved:
        _approved_chat_ids.add(chat_id)
    else:
        _approved_chat_ids.discard(chat_id)

    if chat_id in _groups_cache:
        _groups_cache[chat_id]["approved"] = approved
    else:
        _groups_cache[chat_id] = {
            "chat_id": chat_id,
            "title": str(chat_id),
            "chat_type": "group",
            "approved": approved,
            "member_accounts": [],
            "updated_at": time.time(),
        }

    if GROUPS_COL is not None:
        try:
            await GROUPS_COL.update_one(
                {"chat_id": chat_id},
                {"$set": {"approved": approved, "updated_at": time.time()}},
                upsert=True,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning(f"⚠️ Failed to set group approval for {chat_id}: {exc}")
    return approved


async def set_all_groups_approved(approved: bool) -> int:
    """Approve or unapprove all discovered groups."""
    await load_state()
    count = 0
    for cid, g in _groups_cache.items():
        g["approved"] = approved
        if approved:
            _approved_chat_ids.add(cid)
        else:
            _approved_chat_ids.discard(cid)
        count += 1
    if GROUPS_COL is not None and count:
        try:
            await GROUPS_COL.update_many({}, {"$set": {"approved": approved, "updated_at": time.time()}})
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning(f"⚠️ Bulk group approval failed: {exc}")
    return count


def get_all_groups_sync() -> list[dict]:
    """Return all cached groups sorted with approved first, then by title."""
    groups = list(_groups_cache.values())
    groups.sort(key=lambda g: (not g.get("approved", False), (g.get("title") or "").lower()))
    return groups


def get_group_sync(chat_id: int) -> dict | None:
    return _groups_cache.get(int(chat_id))


def approved_count_sync() -> int:
    return len(_approved_chat_ids)


def record_stat(kind: str, account_id: str = None, chat_id: int = None, emoji: str = None, reason: str = None):
    """Increment reaction stats in memory (kind: processed | success | skipped | failed)."""
    global _stats_dirty
    if kind in ("processed", "success", "skipped", "failed"):
        _stats_cache[kind] = _stats_cache.get(kind, 0) + 1

    if account_id:
        acc_map = _stats_cache.setdefault("accounts", {})
        acc_entry = acc_map.setdefault(account_id, {"processed": 0, "success": 0, "skipped": 0, "failed": 0})
        if kind in acc_entry:
            acc_entry[kind] += 1

    if chat_id is not None:
        grp_map = _stats_cache.setdefault("groups", {})
        gkey = str(chat_id)
        grp_entry = grp_map.setdefault(gkey, {"processed": 0, "success": 0, "skipped": 0, "failed": 0})
        if kind in grp_entry:
            grp_entry[kind] += 1

    if kind in ("success", "failed") and account_id and chat_id is not None:
        _recent_history.appendleft({
            "account_id": account_id,
            "chat_id": int(chat_id),
            "emoji": emoji or "",
            "status": kind,
            "reason": reason or "",
            "ts": time.time(),
        })

    _stats_dirty = True


async def flush_stats():
    """Persist dirty stats to MongoDB."""
    global _stats_dirty
    if not _stats_dirty or STATS_COL is None:
        return
    _stats_dirty = False
    try:
        snapshot = {
            "processed": _stats_cache.get("processed", 0),
            "success": _stats_cache.get("success", 0),
            "skipped": _stats_cache.get("skipped", 0),
            "failed": _stats_cache.get("failed", 0),
            "accounts": dict(_stats_cache.get("accounts", {})),
            "groups": dict(_stats_cache.get("groups", {})),
            "updated_at": time.time(),
        }
        await STATS_COL.update_one({"_id": "global"}, {"$set": snapshot}, upsert=True)
    except Exception as exc:  # noqa: BLE001
        LOGGER.debug(f"Reaction stats flush failed: {exc}")


async def reset_stats():
    """Clear all reaction statistics."""
    global _stats_dirty
    _stats_cache.clear()
    _stats_cache.update({
        "processed": 0,
        "success": 0,
        "skipped": 0,
        "failed": 0,
        "accounts": {},
        "groups": {},
    })
    _recent_history.clear()
    _stats_dirty = False
    if STATS_COL is not None:
        try:
            await STATS_COL.delete_one({"_id": "global"})
        except Exception:
            pass


def get_stats_sync() -> dict:
    return _stats_cache


def get_history_sync(limit: int = 15) -> list[dict]:
    return list(_recent_history)[:limit]


async def _periodic_stats_flusher():
    while True:
        await asyncio.sleep(30)
        await flush_stats()
