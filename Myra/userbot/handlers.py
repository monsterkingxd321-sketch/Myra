import asyncio
import functools
import random
import re
import time
from pyrogram import Client, filters, enums
from pyrogram.handlers import MessageHandler
from pyrogram.types import Message

from collections import deque
from Myra.userbot.chatbot_engine import get_chatbot_response, clean_word
from Myra.ai import cleaner
from Myra.ai.humanizer import respond_like_human, should_reply
from Myra.ai.audience import is_real_user, own_account_ids
from Myra.database import training, settings, reactions as reaction_db
from Myra.database.scope import current_scope, reset_scope, set_scope
from Myra.userbot.storage import accounts as ub_accounts
from Myra import mongo, config, LOGGER

# ── Per-userbot sequential reaction queues ──────────────────────────────────
# Each userbot ID gets ONE asyncio.Queue + ONE long-running worker coroutine.
# Worker fires reactions one-by-one with a safe gap so Telegram never flood-waits.
_account_reaction_queues: dict[str, asyncio.Queue] = {}
_account_reaction_workers: dict[str, asyncio.Task] = {}
_reacted_keys: deque = deque(maxlen=5000)
_reacted_set: set[tuple[str, int, int]] = set()

# Reaction candidates (safe positive emojis only)
_POSITIVE_REACTIONS = ["❤️", "👍", "🔥", "🥰", "👏", "🤩", "🎉", "😁", "💯", "👌"]
_SAFE_REACTIONS = ("❤️", "👍", "🔥")
_NEGATIVE_REACTIONS = {
    "👎", "💔", "😡", "🤬", "💩", "🤮", "😢", "😭", "👿", "💀", "☠️", "🖕", "😤", "🤢", "🤡",
}

# Per-chat reaction cache: (account_id, chat_id) -> (timestamp, [allowed_emojis])
_chat_reaction_cache: dict[tuple[str, int], tuple[float, list]] = {}

# Per-account flood-wait: account_id -> unblock_timestamp
_flood_until: dict[str, float] = {}

# cooldown between reactions per account (seconds)
_REACT_INTERVAL = 1.2

# Chat/account cooldown for text replies (unchanged)
_chat_locks: dict[tuple[str, int], asyncio.Lock] = {}
_last_reply_at: dict[tuple[str, int], float] = {}
_last_account_reply_at: dict[str, float] = {}


# ── Helpers ─────────────────────────────────────────────────────────────────

async def _fetch_allowed_reactions(client: Client, chat_id: int, account_id: str) -> list:
    """Fetch and cache the emoji reactions allowed in a chat (5-minute cache)."""
    ckey = (account_id, chat_id)
    now = time.time()
    cached = _chat_reaction_cache.get(ckey)
    if cached and (now - cached[0]) < 300:
        return cached[1]

    allowed = list(_POSITIVE_REACTIONS)
    try:
        chat = await client.get_chat(chat_id)
        avail = getattr(chat, "available_reactions", None)
        if avail is not None:
            if getattr(avail, "all_are_enabled", False):
                allowed = list(_POSITIVE_REACTIONS)
            elif getattr(avail, "reactions", None) is not None:
                chat_emojis = [
                    getattr(r, "emoji", None)
                    for r in avail.reactions
                    if getattr(r, "emoji", None)
                ]
                if not chat_emojis:
                    allowed = []
                else:
                    pos = [e for e in chat_emojis if e in _POSITIVE_REACTIONS]
                    allowed = pos if pos else [e for e in chat_emojis if e not in _NEGATIVE_REACTIONS]
    except Exception as exc:
        LOGGER.debug(f"Could not fetch reactions for {chat_id}: {exc}")
    _chat_reaction_cache[ckey] = (now, allowed)
    return allowed


async def _send_one_reaction(client: Client, chat_id: int, msg_id: int, account_id: str, forced_emoji: str = None) -> bool:
    """Send a single reaction with full error handling and stats tracking."""
    ckey = (account_id, chat_id)
    now = time.time()
    cfg = reaction_db.get_settings_sync()

    # Duplicate protection
    dkey = (account_id, chat_id, msg_id)
    if not forced_emoji and cfg.get("duplicate_protection", True) and dkey in _reacted_set:
        reaction_db.record_stat("skipped", account_id, chat_id, reason="duplicate")
        return False

    cached = _chat_reaction_cache.get(ckey)
    if cached and (now - cached[0]) < 300:
        pool = cached[1]
        if not pool:
            reaction_db.record_stat("skipped", account_id, chat_id, reason="disabled")
            return False
    else:
        pool = reaction_db.get_emojis_for_target_sync(account_id, chat_id) or list(_SAFE_REACTIONS)

    if forced_emoji:
        candidates = [forced_emoji]
    else:
        preferred = reaction_db.get_emojis_for_target_sync(account_id, chat_id) or list(_SAFE_REACTIONS)
        valid_pool = [e for e in preferred if e in pool] if (cached and pool) else preferred
        if not valid_pool:
            valid_pool = pool
        emoji = random.choice(valid_pool)
        candidates = [emoji] + [e for e in _SAFE_REACTIONS if e != emoji]

    for candidate in candidates:
        try:
            await client.send_reaction(chat_id, msg_id, candidate)
            if len(_reacted_keys) == _reacted_keys.maxlen:
                old = _reacted_keys.popleft()
                _reacted_set.discard(old)
            _reacted_keys.append(dkey)
            _reacted_set.add(dkey)
            reaction_db.record_stat("success", account_id, chat_id, emoji=candidate)
            LOGGER.info(f"✨ ({account_id}) reacted {candidate} in {chat_id}:{msg_id}")
            return True
        except Exception as exc:
            name = type(exc).__name__.lower()
            err = str(exc).lower()
            if "flood" in name or "peerflood" in name:
                wait = float(getattr(exc, "value", 60) or 60)
                _flood_until[account_id] = time.time() + min(wait, 300)
                reaction_db.record_stat("failed", account_id, chat_id, reason=f"FloodWait {wait:.0f}s")
                LOGGER.warning(f"⏳ ({account_id}) FloodWait {wait:.0f}s in {chat_id}")
                return False
            if any(k in name or k in err for k in ("reactions_disabled", "chatwriteforbidden", "rightforbidden", "userbanned", "channelprivate")):
                _chat_reaction_cache[ckey] = (time.time(), [])
                reaction_db.record_stat("skipped", account_id, chat_id, reason="restricted")
                LOGGER.info(f"🚫 ({account_id}) reactions not allowed in {chat_id}")
                return False
            if any(k in name or k in err for k in ("reactioninvalid", "reaction_invalid")):
                allowed = await _fetch_allowed_reactions(client, chat_id, account_id)
                for alt in allowed:
                    if alt != candidate:
                        try:
                            await client.send_reaction(chat_id, msg_id, alt)
                            reaction_db.record_stat("success", account_id, chat_id, emoji=alt)
                            LOGGER.info(f"✨ ({account_id}) reacted {alt} (fallback) in {chat_id}:{msg_id}")
                            return True
                        except Exception:
                            continue
                reaction_db.record_stat("skipped", account_id, chat_id, reason="invalid_emoji")
                return False
            if any(k in name or k in err for k in ("peeridinvalid", "peer_id_invalid", "channelinvalid", "channel_invalid")):
                try:
                    async for _ in client.get_dialogs(limit=100):
                        pass
                    await client.send_reaction(chat_id, msg_id, candidate)
                    reaction_db.record_stat("success", account_id, chat_id, emoji=candidate)
                    LOGGER.info(f"✨ ({account_id}) reacted {candidate} in {chat_id}:{msg_id} (after peer sync)")
                    return True
                except Exception as e2:
                    reaction_db.record_stat("failed", account_id, chat_id, reason=str(e2)[:60])
                    LOGGER.warning(f"({account_id}) peer sync reaction failed in {chat_id}: {e2}")
                    return False
            reaction_db.record_stat("failed", account_id, chat_id, reason=str(exc)[:60])
            LOGGER.warning(f"⚠️ ({account_id}) reaction failed {candidate} in {chat_id}: {exc}")
            return False
    return False


async def manual_react_all(chat_id: int, msg_id: int, emoji: str = None) -> tuple[int, int]:
    """Mode A: Trigger all connected userbots to react to a specific message."""
    success = 0
    total = 0
    for aid, acc in list(ub_accounts.items()):
        client = acc.get("client")
        if client is None or acc.get("status") != "CONNECTED":
            continue
        total += 1
        try:
            if await _send_one_reaction(client, chat_id, msg_id, aid, forced_emoji=emoji):
                success += 1
        except Exception:
            pass
    return success, total


async def _reaction_worker(account_id: str):
    """Long-running worker: drain queue and send reactions with safe pacing."""
    q = _account_reaction_queues[account_id]
    LOGGER.info(f"🚀 Reaction worker started for {account_id}")
    while True:
        try:
            item = await q.get()
            if item is None:
                LOGGER.info(f"🛑 Reaction worker stopped for {account_id}")
                break
            client, chat_id, msg_id = item
            until = _flood_until.get(account_id, 0)
            if until > time.time():
                wait = until - time.time()
                LOGGER.info(f"⏳ ({account_id}) waiting {wait:.0f}s flood cooldown")
                await asyncio.sleep(wait)
            await _send_one_reaction(client, chat_id, msg_id, account_id)
            pace = float(reaction_db.get_settings_sync().get("pace_seconds", _REACT_INTERVAL) or _REACT_INTERVAL)
            await asyncio.sleep(max(0.2, pace))
        except asyncio.CancelledError:
            break
        except Exception as e:
            LOGGER.error(f"❌ Reaction worker error ({account_id}): {e}", exc_info=True)
            await asyncio.sleep(2.0)


def _get_or_create_worker(client: Client, account_id: str) -> asyncio.Queue:
    """Return the queue for account_id, starting worker if needed."""
    if account_id not in _account_reaction_queues:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        _account_reaction_queues[account_id] = q

    q = _account_reaction_queues[account_id]
    task = _account_reaction_workers.get(account_id)
    if task is None or task.done():
        t = asyncio.create_task(_reaction_worker(account_id))
        _account_reaction_workers[account_id] = t

    return q


def _enqueue_reaction(client: Client, account_id: str, chat_id: int, msg_id: int):
    """Non-blocking: push (chat_id, msg_id) onto this account's queue."""
    q = _get_or_create_worker(client, account_id)
    try:
        q.put_nowait((client, chat_id, msg_id))
    except asyncio.QueueFull:
        # Drop oldest item, then add new one
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            q.put_nowait((client, chat_id, msg_id))
        except Exception:
            pass


# ── Chat reply helpers (unchanged) ──────────────────────────────────────────

def _get_chat_lock(account_id: str, chat_id: int) -> asyncio.Lock:
    key = (account_id, chat_id)
    if key not in _chat_locks:
        _chat_locks[key] = asyncio.Lock()
    return _chat_locks[key]


async def _resolve_delay_ms(account: dict) -> int:
    delay_ms = account.get("reply_delay")
    if delay_ms is None:
        delay_ms = await settings.get_reply_delay()
    try:
        return max(0, int(delay_ms))
    except Exception:
        return 0


async def _resolve_chance(account: dict, group: bool, addressed: bool = False) -> float:
    per_account = account.get("reply_chance")
    if per_account is not None:
        try:
            val = max(0.0, min(100.0, float(per_account)))
            if addressed:
                return 100.0 if val >= 50.0 else max(val * 1.5, val)
            return val
        except Exception:
            pass
    if addressed:
        return 100.0
    if group:
        return await settings.get_group_chance()
    return await settings.get_private_chance()


async def _resolve_reply_scope(account: dict) -> str:
    scope = account.get("reply_scope")
    if scope in ("both", "groups", "private"):
        return scope
    return await settings.get_reply_scope()


def _group_mode(account: dict) -> str:
    mode = account.get("group_mode")
    if mode in ("all", "mention"):
        return mode
    return "all" if config.USERBOT_GROUP_REPLY_ALL else "mention"


async def _learn_from_message(message: Message, my_id: int):
    if mongo is None or not message.reply_to_message:
        return
    replied = message.reply_to_message
    if not replied.from_user or replied.from_user.id == my_id or replied.outgoing:
        return
    if replied.from_user.is_bot or replied.from_user.id in await own_account_ids():
        return
    if not replied.text:
        return
    trigger = clean_word(replied.text) or replied.text.strip().lower()
    if not trigger:
        return
    if message.sticker:
        await training.save_sticker_reply(trigger, message.sticker.file_id, message.sticker.file_unique_id)
    elif message.text:
        clean_reply = cleaner.clean_text(message.text)
        if clean_reply:
            await training.save_reply(trigger, clean_reply, source="learned")


def _check_group_mention_or_reply(
    message: Message, my_telegram_id: int, my_username: str, client: Client = None
) -> tuple[bool, str]:
    text = message.text or message.caption or ""
    has_mention = False

    if message.reply_to_message:
        replied = message.reply_to_message
        if replied.from_user and replied.from_user.id == my_telegram_id:
            has_mention = True
        elif replied.outgoing:
            has_mention = True

    entities = message.entities or message.caption_entities or []
    mention_spans = []

    for entity in entities:
        if entity.type == enums.MessageEntityType.MENTION:
            start = entity.offset
            end = entity.offset + entity.length
            mention_word = text[start:end]
            if my_username and mention_word.lower() == f"@{my_username.lower()}":
                has_mention = True
                mention_spans.append((start, end))
        elif entity.type == enums.MessageEntityType.TEXT_MENTION:
            if entity.user and entity.user.id == my_telegram_id:
                has_mention = True
                mention_spans.append((entity.offset, entity.offset + entity.length))

    if not has_mention and my_username and f"@{my_username.lower()}" in text.lower():
        has_mention = True
        pattern = re.compile(rf"@{re.escape(my_username)}\b", re.IGNORECASE)
        for match in pattern.finditer(text):
            mention_spans.append(match.span())

    if not has_mention and client:
        try:
            from Myra.modules.chatbot import _extract_name_triggers, normalize_fancy_font
            text_plain = normalize_fancy_font(text)
            for trigger in _extract_name_triggers(client, include_default_myra=False):
                pattern = re.compile(rf"(?<!\w){re.escape(trigger)}(?!\w)", re.IGNORECASE)
                matches = list(pattern.finditer(text))
                if matches:
                    has_mention = True
                    for m in matches:
                        mention_spans.append(m.span())
                    break
                if text_plain != text:
                    matches = list(pattern.finditer(text_plain))
                    if matches:
                        has_mention = True
                        for m in matches:
                            mention_spans.append(m.span())
                        break
        except Exception as exc:
            LOGGER.debug(f"Userbot name trigger check failed: {exc}")

    if not has_mention:
        return False, ""

    if mention_spans:
        char_list = list(text)
        for start, end in sorted(mention_spans, key=lambda x: x[0], reverse=True):
            char_list[start:end] = []
        cleaned_text = "".join(char_list).strip()
    else:
        cleaned_text = text.strip()

    return True, cleaned_text


async def _reply_like_human(client: Client, message: Message, account: dict, response: dict, chance: float = 100.0) -> bool:
    delay_ms = await _resolve_delay_ms(account)
    return await respond_like_human(
        client,
        message,
        response,
        chance=chance,
        base_delay_ms=delay_ms,
        wpm=config.HUMAN_TYPING_WPM,
        allow_split=False,
        logger=LOGGER,
    )


# ── Handler Registration ─────────────────────────────────────────────────────

async def register_userbot_handlers(client: Client, account_id: str):
    """Register incoming message handlers for a connected userbot client."""

    def _within_scope(func):
        @functools.wraps(func)
        async def wrapper(c, message, *args, **kwargs):
            account = ub_accounts.get(account_id) or {}
            token = set_scope(account.get("scope") or current_scope())
            try:
                return await func(c, message, *args, **kwargs)
            finally:
                reset_scope(token)
        return wrapper

    async def group_autochat_handler(c: Client, message: Message):
        account = ub_accounts.get(account_id)
        if not account:
            return

        action_mode = account.get("action_mode") or "chat"
        my_id = account["telegram_id"]
        my_username = account.get("username", "")

        # Determine if the sender is ourselves
        sender = getattr(message, "from_user", None)
        sender_id = getattr(sender, "id", None)
        is_self = bool(getattr(message, "outgoing", False) or (sender_id is not None and sender_id == my_id))

        # ── REACT MODE ────────────────────────────────────────────────────
        if action_mode in ("react", "both") and not is_self:
            reaction_db.record_stat("processed", account_id, message.chat.id)
            if not reaction_db.is_group_allowed_sync(message.chat.id):
                reaction_db.record_stat("skipped", account_id, message.chat.id, reason="unapproved_or_paused")
            else:
                # Only react to messages sent within the last 2 minutes (skip backlog on restart)
                msg_date = getattr(message, "date", None)
                age = 0.0
                if msg_date is not None:
                    try:
                        ts = msg_date.timestamp() if hasattr(msg_date, "timestamp") else float(msg_date)
                        age = time.time() - ts
                    except Exception:
                        pass
                if age <= 120.0:
                    _enqueue_reaction(c, account_id, message.chat.id, message.id)
                else:
                    reaction_db.record_stat("skipped", account_id, message.chat.id, reason="stale")
                    LOGGER.debug(f"({account_id}) skipping stale msg age={age:.0f}s in {message.chat.id}")

        # ── CHAT MODE ────────────────────────────────────────────────────
        if action_mode == "react":
            return  # only reacting, no chat

        if not account.get("autochat", True):
            return

        reply_scope = await _resolve_reply_scope(account)
        if reply_scope == "private":
            return

        if not await is_real_user(message, my_id=my_id):
            return

        raw_text = message.text or message.caption or ""
        if raw_text.startswith(("/", "!", "?", ".")):
            return

        asyncio.create_task(_learn_from_message(message, my_id))

        if not message.text and not message.sticker:
            return

        addressed, cleaned_text = _check_group_mention_or_reply(message, my_id, my_username, client=client)

        if not addressed and _group_mode(account) != "all":
            return

        query_text = cleaned_text if addressed else raw_text
        sticker_id = message.sticker.file_unique_id if message.sticker else None
        if not query_text and not sticker_id:
            return

        chat_id = message.chat.id
        key = (account_id, chat_id)
        lock = _get_chat_lock(account_id, chat_id)

        if lock.locked():
            return

        delay_ms = await _resolve_delay_ms(account)
        cooldown_sec = max(5.0, delay_ms / 1000.0)
        now = time.time()
        if (now - _last_reply_at.get(key, 0.0)) < cooldown_sec:
            return
        if (now - _last_account_reply_at.get(account_id, 0.0)) < 3.0:
            return

        chance = await _resolve_chance(account, group=True, addressed=addressed)
        if not should_reply(chance):
            return

        async with lock:
            now = time.time()
            if (now - _last_reply_at.get(key, 0.0)) < cooldown_sec:
                return

            allow_ai = config.AI_GROUP_FALLBACK if addressed else config.AI_GROUP_FALLBACK_PLAIN
            response = await get_chatbot_response(
                query_text,
                sticker_id=sticker_id,
                allow_ai=allow_ai,
            )
            if not response:
                return

            try:
                sent = await _reply_like_human(c, message, account, response, chance=100.0)
                if sent:
                    now_ts = time.time()
                    _last_reply_at[key] = now_ts
                    _last_account_reply_at[account_id] = now_ts
                    LOGGER.info(f"💬 ({account_id}) replied in group {chat_id}")
            except Exception as e:
                LOGGER.error(f"⚠️ ({account_id}) group reply error: {e}")

    async def private_autochat_handler(c: Client, message: Message):
        account = ub_accounts.get(account_id)
        if not account:
            return

        if not account.get("autochat", True):
            return

        reply_scope = await _resolve_reply_scope(account)
        if reply_scope == "groups":
            return

        my_id = account["telegram_id"]

        if not await is_real_user(message, my_id=my_id):
            return

        raw_text = message.text or message.caption or ""
        if raw_text.startswith(("/", "!", "?", ".")):
            return

        sticker_id = message.sticker.file_unique_id if message.sticker else None
        if not raw_text and not sticker_id:
            return

        chat_id = message.chat.id
        key = (account_id, chat_id)
        lock = _get_chat_lock(account_id, chat_id)

        if lock.locked():
            return

        delay_ms = await _resolve_delay_ms(account)
        cooldown_sec = max(2.0, delay_ms / 1000.0)
        now = time.time()
        if (now - _last_reply_at.get(key, 0.0)) < cooldown_sec:
            return

        chance = await _resolve_chance(account, group=False, addressed=True)
        if not should_reply(chance):
            return

        async with lock:
            now = time.time()
            if (now - _last_reply_at.get(key, 0.0)) < cooldown_sec:
                return

            response = await get_chatbot_response(
                raw_text,
                sticker_id=sticker_id,
                allow_ai=config.AI_PRIVATE_FALLBACK,
            )
            if not response:
                return

            try:
                sent = await _reply_like_human(c, message, account, response, chance=100.0)
                if sent:
                    _last_reply_at[key] = time.time()
                    LOGGER.info(f"💬 ({account_id}) replied in DM {chat_id}")
            except Exception as e:
                LOGGER.error(f"⚠️ ({account_id}) private reply error: {e}")

    async def group_join_sync_handler(c: Client, message: Message):
        """Auto-refresh dialog cache when userbot joins a new group."""
        account = ub_accounts.get(account_id)
        if not account:
            return
        my_id = account.get("telegram_id")
        joined = getattr(message, "new_chat_members", None) or []
        if any(getattr(u, "id", None) == my_id for u in joined):
            # Clear reaction cache so this group gets fresh allowed-reactions check
            _chat_reaction_cache.pop((account_id, message.chat.id), None)
            try:
                from Myra.services.broadcast import invalidate_dialog_cache
                invalidate_dialog_cache(account_id)
                LOGGER.info(f"🆕 ({account_id}) joined group {message.chat.id} — cache cleared")
            except Exception:
                pass

    # Register handlers
    group_filter = filters.group & ~filters.service
    join_filter = filters.group & filters.new_chat_members
    private_filter = filters.private & (filters.text | filters.sticker)

    client.add_handler(MessageHandler(_within_scope(group_autochat_handler), group_filter), group=1)
    client.add_handler(MessageHandler(_within_scope(private_autochat_handler), private_filter), group=2)
    client.add_handler(MessageHandler(_within_scope(group_join_sync_handler), join_filter), group=3)
    LOGGER.info(f"✅ Handlers registered for {account_id}")
