"""
Multi-Account Reaction Manager — Centralized Dashboard & Controls.

Features:
    - /reactions (or via /admin -> Reaction Manager / Userbots)
    - Group Discovery & Sync across all connected userbots
    - Group Manager with pagination, search, Select All / Deselect All, per-group approval
    - Scope toggle: Approved Groups Only (prevents random-group FloodWait) vs All Groups
    - Reaction Settings: Emoji pool, pace speed, duplicate protection, start/stop all
    - Mode A (Manual React): send a message link/ID + emoji to react from all connected userbots
    - Live Statistics Dashboard (global, per-account, per-group, recent history)
"""

import re
import time
from pyrogram import filters
from pyrogram.enums import ChatType
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from Myra import LOGGER, Myra
from Myra.database import reactions as reaction_db
from Myra.database.admins import is_admin, is_owner
from Myra.database.scope import global_scope
from Myra.userbot import userbot_manager
from Myra.userbot.handlers import manual_react_all
from Myra.userbot.storage import accounts as ub_accounts, get_all_served_accounts, update_account

# Pending interactive text inputs: user_id -> {"step": ..., "ts": float}
_pending_rm_input: dict[int, dict] = {}
_search_filters: dict[int, str] = {}

_PAGE_SIZE = 7
_EMOJI_OPTIONS = ["❤️", "👍", "🔥", "🥰", "👏", "🤩", "🎉", "😁", "💯", "👌"]


def _count_accounts(all_accs: list[dict]) -> tuple[int, int, int]:
    total = len(all_accs)
    connected = sum(
        1 for a in all_accs
        if a.get("account_id") in ub_accounts and ub_accounts[a["account_id"]].get("status") == "CONNECTED"
    )
    return total, connected, max(0, total - connected)


async def _build_rm_dashboard() -> tuple[str, InlineKeyboardMarkup]:
    await reaction_db.load_state()
    all_accs = await get_all_served_accounts()
    total, connected, disconnected = _count_accounts(all_accs)
    cfg = reaction_db.get_settings_sync()
    monitoring = cfg.get("monitoring", True)
    scope_mode = cfg.get("group_filter_mode", "all")
    approved_cnt = reaction_db.approved_count_sync()
    discovered_cnt = len(reaction_db.get_all_groups_sync())
    reacting_cnt = sum(
        1 for a in all_accs
        if (ub_accounts.get(a["account_id"], {}).get("action_mode") or a.get("action_mode")) in ("react", "both")
    )

    mon_label = "ACTIVE 🟢" if monitoring else "PAUSED 🔴"
    scope_label = "Approved Groups Only 🎯" if scope_mode == "approved" else "All Groups 🌐"

    text = (
        "⚡ **MULTI-ACCOUNT REACTION MANAGER**\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 **Total Accounts:** `{total}`\n"
        f"🟢 **Connected:** `{connected}`   │   🔴 **Disconnected:** `{disconnected}`\n"
        f"✨ **React Mode ON:** `{reacting_cnt}/{total}`\n\n"
        f"👥 **Approved Groups:** `{approved_cnt}` (Discovered: `{discovered_cnt}`)\n"
        f"⚡ **Monitoring:** `{mon_label}`\n"
        f"🎯 **Scope:** `{scope_label}`\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Tip: Use **Group Manager** → **Sync Groups** and approve your target groups, "
        "then switch Scope to **Approved Only** so random busy groups never trigger FloodWait."
    )

    scope_btn_txt = "Scope: Approved Only" if scope_mode == "approved" else "Scope: All Groups"
    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ Add Account", callback_data="ub_add"),
            InlineKeyboardButton("👤 My Accounts", callback_data="ub_main_refresh"),
        ],
        [
            InlineKeyboardButton("👥 Group Manager", callback_data="rm_groups:0"),
            InlineKeyboardButton("🔄 Sync Groups", callback_data="rm_sync"),
        ],
        [
            InlineKeyboardButton("⚙️ Reaction Settings", callback_data="rm_settings"),
            InlineKeyboardButton(scope_btn_txt, callback_data="rm_toggle_scope"),
        ],
        [
            InlineKeyboardButton("▶️ Start All", callback_data="rm_start_all"),
            InlineKeyboardButton("⏹ Stop All", callback_data="rm_stop_all"),
        ],
        [
            InlineKeyboardButton("⚡ Manual React", callback_data="rm_manual"),
            InlineKeyboardButton("📊 Statistics", callback_data="rm_stats"),
        ],
        [
            InlineKeyboardButton("🔄 Refresh", callback_data="rm_main"),
            InlineKeyboardButton("◀️ Admin Panel", callback_data="ad_main"),
        ],
    ])
    return text, markup


async def _sync_groups_from_userbots() -> tuple[int, int]:
    """Discover groups across all connected userbots via get_dialogs()."""
    await reaction_db.load_state()
    discovered: dict[int, dict] = {}
    scanned_accounts = 0

    for aid, acc in list(ub_accounts.items()):
        client = acc.get("client")
        if client is None or acc.get("status") != "CONNECTED":
            continue
        scanned_accounts += 1
        try:
            async for dialog in client.get_dialogs(limit=100):
                chat = getattr(dialog, "chat", None)
                if chat is None:
                    continue
                ctype = getattr(chat, "type", None)
                if ctype not in (ChatType.GROUP, ChatType.SUPERGROUP):
                    continue
                cid = int(chat.id)
                entry = discovered.get(cid)
                if not entry:
                    avail = getattr(chat, "available_reactions", None)
                    react_ok = True
                    if avail is not None and not getattr(avail, "all_are_enabled", False):
                        if getattr(avail, "reactions", None) == []:
                            react_ok = False
                    entry = {
                        "chat_id": cid,
                        "title": getattr(chat, "title", None) or str(cid),
                        "chat_type": "supergroup" if ctype == ChatType.SUPERGROUP else "group",
                        "username": getattr(chat, "username", None) or "",
                        "members_count": getattr(chat, "members_count", None) or 0,
                        "reactions_allowed": react_ok,
                        "member_accounts": [],
                    }
                    discovered[cid] = entry
                if aid not in entry["member_accounts"]:
                    entry["member_accounts"].append(aid)
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning(f"⚠️ Group discovery failed for {aid}: {exc}")

    for g in discovered.values():
        await reaction_db.upsert_group(g)

    return len(discovered), scanned_accounts


async def _build_groups_panel(user_id: int, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    await reaction_db.load_state()
    all_groups = reaction_db.get_all_groups_sync()
    q = (_search_filters.get(user_id) or "").strip().lower()
    if q:
        filtered = [
            g for g in all_groups
            if q in (g.get("title") or "").lower() or q in str(g.get("chat_id", ""))
        ]
    else:
        filtered = all_groups

    total = len(filtered)
    max_page = max(0, (total - 1) // _PAGE_SIZE)
    page = max(0, min(page, max_page))
    chunk = filtered[page * _PAGE_SIZE : (page + 1) * _PAGE_SIZE]
    approved_cnt = reaction_db.approved_count_sync()

    search_line = f"\n🔍 Filter: `{q}`" if q else ""
    text = (
        "👥 **GROUP MANAGER**\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📋 **Discovered:** `{len(all_groups)}`  │  ✅ **Approved:** `{approved_cnt}`"
        f"{search_line}\n"
        "Tap a group below to toggle approval or inspect details:\n"
    )

    rows = []
    if not chunk:
        text += "\n*(No groups found. Tap **Sync Groups** to scan your userbots!)*"
    else:
        for g in chunk:
            cid = g["chat_id"]
            title = (g.get("title") or str(cid))[:26]
            mark = "✅" if g.get("approved") else "⬜"
            bots_cnt = len(g.get("member_accounts") or [])
            rows.append([
                InlineKeyboardButton(
                    f"{mark} {title} ({bots_cnt} bots)",
                    callback_data=f"rm_gview:{cid}:{page}",
                ),
                InlineKeyboardButton(
                    "Remove" if g.get("approved") else "Approve",
                    callback_data=f"rm_gtog:{cid}:{page}",
                ),
            ])

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"rm_groups:{page - 1}"))
    if max_page > 0:
        nav_row.append(InlineKeyboardButton(f"{page + 1}/{max_page + 1}", callback_data="rm_noop"))
    if page < max_page:
        nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"rm_groups:{page + 1}"))
    if nav_row:
        rows.append(nav_row)

    rows.append([
        InlineKeyboardButton("✅ Select All", callback_data=f"rm_g_all:1:{page}"),
        InlineKeyboardButton("❌ Deselect All", callback_data=f"rm_g_all:0:{page}"),
    ])
    rows.append([
        InlineKeyboardButton("🔍 Search" + (" (Clear)" if q else ""), callback_data="rm_gsearch_clear" if q else "rm_gsearch"),
        InlineKeyboardButton("🔄 Sync Groups", callback_data="rm_sync"),
    ])
    rows.append([
        InlineKeyboardButton("◀️ Back", callback_data="rm_main"),
    ])
    return text, InlineKeyboardMarkup(rows)


async def _build_group_detail(chat_id: int, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    await reaction_db.load_state()
    g = reaction_db.get_group_sync(chat_id) or {"chat_id": chat_id, "title": str(chat_id)}
    approved = bool(g.get("approved", False))
    bots = g.get("member_accounts") or []
    stats = (reaction_db.get_stats_sync().get("groups") or {}).get(str(chat_id), {})
    per_emoji = (reaction_db.get_settings_sync().get("per_group_emojis") or {}).get(str(chat_id))
    emoji_str = " ".join(per_emoji) if per_emoji else "Global Default"

    text = (
        "👥 **GROUP DETAILS**\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🏷 **Name:** {g.get('title', str(chat_id))}\n"
        f"🆔 **ID:** `{chat_id}`\n"
        f"📌 **Type:** `{g.get('chat_type', 'group')}`\n"
        f"🤖 **Assigned Userbots:** `{len(bots)}`\n"
        f"🎭 **Reactions Allowed:** `{'Yes' if g.get('reactions_allowed', True) else 'Restricted'}`\n"
        f"✅ **Approved:** `{'YES' if approved else 'NO'}`\n"
        f"✨ **Group Emoji:** {emoji_str}\n\n"
        f"📊 **Stats:** ✅ `{stats.get('success', 0)}`  │  "
        f"⏭ `{stats.get('skipped', 0)}`  │  ❌ `{stats.get('failed', 0)}`"
    )

    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "❌ Unapprove Group" if approved else "✅ Approve Group",
                callback_data=f"rm_gtog:{chat_id}:{page}",
            ),
        ],
        [
            InlineKeyboardButton("◀️ Back to Groups", callback_data=f"rm_groups:{page}"),
        ],
    ])
    return text, markup


async def _build_settings_panel() -> tuple[str, InlineKeyboardMarkup]:
    await reaction_db.load_state()
    cfg = reaction_db.get_settings_sync()
    monitoring = cfg.get("monitoring", True)
    scope_mode = cfg.get("group_filter_mode", "all")
    emojis = cfg.get("selected_emojis") or _EMOJI_OPTIONS
    pace = float(cfg.get("pace_seconds", 1.0))
    dup = cfg.get("duplicate_protection", True)

    text = (
        "⚙️ **REACTION SETTINGS**\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"⚡ **Monitoring:** `{'ACTIVE 🟢' if monitoring else 'PAUSED 🔴'}`\n"
        f"🎯 **Target Scope:** `{'Approved Groups Only' if scope_mode == 'approved' else 'All Groups'}`\n"
        f"⏱ **Pacing Interval:** `{pace:.1f}s` per account\n"
        f"🛡 **Duplicate Protection:** `{'ON' if dup else 'OFF'}`\n"
        f"🎭 **Active Emoji Pool:** {' '.join(emojis)}\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Tap an option below to update live (no restart needed):"
    )

    emoji_row1 = [
        InlineKeyboardButton(
            f"{'✓ ' if e in emojis and len(emojis) == 1 else ''}{e}",
            callback_data=f"rm_emoji:{e}",
        )
        for e in _EMOJI_OPTIONS[:5]
    ]
    emoji_row2 = [
        InlineKeyboardButton(
            f"{'✓ ' if e in emojis and len(emojis) == 1 else ''}{e}",
            callback_data=f"rm_emoji:{e}",
        )
        for e in _EMOJI_OPTIONS[5:]
    ]

    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                f"Monitoring: {'ON' if monitoring else 'OFF'}",
                callback_data="rm_toggle_mon",
            ),
            InlineKeyboardButton(
                f"Scope: {'Approved' if scope_mode == 'approved' else 'All'}",
                callback_data="rm_toggle_scope",
            ),
        ],
        [
            InlineKeyboardButton("Fast (0.4s)", callback_data="rm_pace:0.4"),
            InlineKeyboardButton("Safe (1.0s)", callback_data="rm_pace:1.0"),
            InlineKeyboardButton("Slow (2.5s)", callback_data="rm_pace:2.5"),
        ],
        [
            InlineKeyboardButton(
                f"Duplicate Protection: {'ON' if dup else 'OFF'}",
                callback_data="rm_toggle_dup",
            ),
            InlineKeyboardButton("🎲 All Positive Emojis", callback_data="rm_emoji:ALL"),
        ],
        emoji_row1,
        emoji_row2,
        [InlineKeyboardButton("◀️ Back", callback_data="rm_main")],
    ])
    return text, markup


async def _build_stats_panel() -> tuple[str, InlineKeyboardMarkup]:
    await reaction_db.load_state()
    all_accs = await get_all_served_accounts()
    total, connected, disconnected = _count_accounts(all_accs)
    st = reaction_db.get_stats_sync()
    acc_stats = st.get("accounts") or {}
    history = reaction_db.get_history_sync(6)

    text = (
        "📊 **REACTION STATISTICS**\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 **Accounts:** `{connected}/{total}` connected ({disconnected} offline)\n"
        f"👥 **Approved Groups:** `{reaction_db.approved_count_sync()}`\n\n"
        f"📨 **Messages Processed:** `{st.get('processed', 0)}`\n"
        f"✅ **Successful Reactions:** `{st.get('success', 0)}`\n"
        f"⏭ **Skipped Messages:** `{st.get('skipped', 0)}`\n"
        f"❌ **Failed Operations:** `{st.get('failed', 0)}`\n"
    )

    if acc_stats:
        text += "\n**Top Account Activity:**\n"
        sorted_accs = sorted(
            acc_stats.items(),
            key=lambda kv: kv[1].get("success", 0),
            reverse=True,
        )[:5]
        for aid, ast in sorted_accs:
            name = (ub_accounts.get(aid, {}).get("name") or aid)[:14]
            text += f"• {name}: ✅ `{ast.get('success', 0)}` · ❌ `{ast.get('failed', 0)}`\n"

    if history:
        text += "\n**Recent Activity:**\n"
        for h in history[:4]:
            icon = "✅" if h.get("status") == "success" else "❌"
            em = h.get("emoji") or h.get("reason", "")[:14]
            text += f"• {icon} `{h.get('account_id')}` → `{h.get('chat_id')}` ({em})\n"

    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 Refresh", callback_data="rm_stats"),
            InlineKeyboardButton("🗑 Reset Stats", callback_data="rm_stats_reset"),
        ],
        [InlineKeyboardButton("◀️ Back", callback_data="rm_main")],
    ])
    return text, markup


@Myra.on_message(filters.command(["reactions", "react"]) & filters.private, group=-1)
@global_scope
async def reactions_dashboard_cmd(_, m: Message):
    if not await is_admin(m.from_user.id):
        return await m.reply("❌ Admins only.")
    text, markup = await _build_rm_dashboard()
    await m.reply(text, reply_markup=markup, disable_web_page_preview=True)


@Myra.on_callback_query(filters.regex(r"^rm_"), group=-1)
@global_scope
async def reaction_manager_callbacks(_, query: CallbackQuery):
    user_id = query.from_user.id
    if not await is_admin(user_id):
        return await query.answer("❌ Unauthorized.", show_alert=True)

    data = query.data
    if data == "rm_noop":
        return await query.answer()

    if data == "rm_main":
        _pending_rm_input.pop(user_id, None)
        text, markup = await _build_rm_dashboard()
        try:
            await query.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass
        return await query.answer()

    if data == "rm_sync":
        await query.answer("🔄 Scanning groups across connected userbots...", show_alert=False)
        found, scanned = await _sync_groups_from_userbots()
        text, markup = await _build_groups_panel(user_id, page=0)
        try:
            await query.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass
        try:
            await query.message.reply_text(f"✅ Synced `{found}` group(s) across `{scanned}` connected userbot(s).")
        except Exception:
            pass
        return

    if data.startswith("rm_groups:"):
        page = int(data.split(":", 1)[1])
        text, markup = await _build_groups_panel(user_id, page=page)
        try:
            await query.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass
        return await query.answer()

    if data.startswith("rm_gview:"):
        _, cid_s, page_s = data.split(":")
        text, markup = await _build_group_detail(int(cid_s), int(page_s))
        try:
            await query.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass
        return await query.answer()

    if data.startswith("rm_gtog:"):
        _, cid_s, page_s = data.split(":")
        cid = int(cid_s)
        g = reaction_db.get_group_sync(cid) or {}
        new_val = not bool(g.get("approved", False))
        await reaction_db.set_group_approved(cid, new_val)
        cur_txt = query.message.text or ""
        if "GROUP DETAILS" in cur_txt:
            text, markup = await _build_group_detail(cid, int(page_s))
        else:
            text, markup = await _build_groups_panel(user_id, page=int(page_s))
        try:
            await query.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass
        return await query.answer("✅ Group Approved!" if new_val else "❌ Group Unapproved!", show_alert=False)

    if data.startswith("rm_g_all:"):
        _, flag_s, page_s = data.split(":")
        approved = flag_s == "1"
        cnt = await reaction_db.set_all_groups_approved(approved)
        text, markup = await _build_groups_panel(user_id, page=int(page_s))
        try:
            await query.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass
        return await query.answer(
            f"{'Approved' if approved else 'Deselected'} {cnt} group(s)!",
            show_alert=True,
        )

    if data == "rm_gsearch":
        _pending_rm_input[user_id] = {"step": "search_group", "ts": time.time()}
        await query.message.edit_text(
            "🔍 **Search Groups**\n\nSend part of the group name or group ID to filter.\nSend /cancel to cancel.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="rm_groups:0")]]),
        )
        return await query.answer()

    if data == "rm_gsearch_clear":
        _search_filters.pop(user_id, None)
        text, markup = await _build_groups_panel(user_id, page=0)
        try:
            await query.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass
        return await query.answer("Filter cleared")

    if data == "rm_settings":
        text, markup = await _build_settings_panel()
        try:
            await query.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass
        return await query.answer()

    if data == "rm_toggle_mon":
        cur = reaction_db.get_settings_sync().get("monitoring", True)
        await reaction_db.update_settings({"monitoring": not cur})
        text, markup = await _build_settings_panel()
        try:
            await query.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass
        return await query.answer(f"Monitoring {'ACTIVE' if not cur else 'PAUSED'}")

    if data == "rm_toggle_scope":
        cur = reaction_db.get_settings_sync().get("group_filter_mode", "all")
        nxt = "approved" if cur == "all" else "all"
        await reaction_db.update_settings({"group_filter_mode": nxt})
        cur_txt = query.message.text or ""
        if "REACTION SETTINGS" in cur_txt:
            text, markup = await _build_settings_panel()
        else:
            text, markup = await _build_rm_dashboard()
        try:
            await query.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass
        return await query.answer(
            "Scope: Approved Groups Only" if nxt == "approved" else "Scope: All Groups",
            show_alert=True,
        )

    if data == "rm_toggle_dup":
        cur = reaction_db.get_settings_sync().get("duplicate_protection", True)
        await reaction_db.update_settings({"duplicate_protection": not cur})
        text, markup = await _build_settings_panel()
        try:
            await query.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass
        return await query.answer(f"Duplicate protection {'ON' if not cur else 'OFF'}")

    if data.startswith("rm_pace:"):
        pace = float(data.split(":", 1)[1])
        await reaction_db.update_settings({"pace_seconds": pace})
        text, markup = await _build_settings_panel()
        try:
            await query.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass
        return await query.answer(f"Pace set to {pace}s")

    if data.startswith("rm_emoji:"):
        val = data.split(":", 1)[1]
        pool = list(_EMOJI_OPTIONS) if val == "ALL" else [val]
        await reaction_db.update_settings({"selected_emojis": pool})
        text, markup = await _build_settings_panel()
        try:
            await query.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass
        return await query.answer("Emoji pool updated!")

    if data in ("rm_start_all", "rm_stop_all"):
        start = data == "rm_start_all"
        await reaction_db.update_settings({"monitoring": start})
        all_accs = await get_all_served_accounts()
        mode = "react" if start else "chat"
        cnt = 0
        for a in all_accs:
            aid = a["account_id"]
            if aid in ub_accounts:
                ub_accounts[aid]["action_mode"] = mode
            await update_account(aid, {"action_mode": mode}, scope=a.get("scope"))
            cnt += 1
        text, markup = await _build_rm_dashboard()
        try:
            await query.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass
        return await query.answer(
            f"{'▶️ Started' if start else '⏹ Stopped'} reactions for {cnt} userbot(s)!",
            show_alert=True,
        )

    if data == "rm_manual":
        _pending_rm_input[user_id] = {"step": "manual_react", "ts": time.time()}
        await query.message.edit_text(
            "⚡ **Manual Reaction (Mode A)**\n\n"
            "Send a Telegram message link (e.g. `https://t.me/c/123456789/42`) "
            "optionally followed by an emoji (e.g. `https://t.me/c/123456789/42 🔥`).\n\n"
            "All connected userbots in that group will react to that message!\n"
            "Send /cancel to cancel.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="rm_main")]]),
        )
        return await query.answer()

    if data == "rm_stats":
        text, markup = await _build_stats_panel()
        try:
            await query.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass
        return await query.answer()

    if data == "rm_stats_reset":
        await reaction_db.reset_stats()
        text, markup = await _build_stats_panel()
        try:
            await query.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            pass
        return await query.answer("Stats reset!", show_alert=True)


@Myra.on_message(filters.private & filters.text, group=-2)
@global_scope
async def reaction_manager_text_input(_, m: Message):
    user_id = m.from_user.id if m.from_user else 0
    state = _pending_rm_input.get(user_id)
    if not state:
        return
    if (time.time() - state.get("ts", 0)) > 300:
        _pending_rm_input.pop(user_id, None)
        return

    txt = (m.text or "").strip()
    if txt.lower() == "/cancel":
        _pending_rm_input.pop(user_id, None)
        await m.reply("❌ Cancelled.")
        return

    step = state.get("step")
    if step == "search_group":
        _pending_rm_input.pop(user_id, None)
        _search_filters[user_id] = txt
        text, markup = await _build_groups_panel(user_id, page=0)
        await m.reply(text, reply_markup=markup, disable_web_page_preview=True)
        return

    if step == "manual_react":
        _pending_rm_input.pop(user_id, None)
        match = re.search(r"t\.me/c/(\d+)/(\d+)", txt)
        if not match:
            await m.reply("❌ Invalid link. Send a private group link like `https://t.me/c/123456789/42`.")
            return
        chat_id = int(f"-100{match.group(1)}")
        msg_id = int(match.group(2))
        parts = txt.split()
        emoji = parts[1] if len(parts) > 1 and not parts[1].startswith("http") else None
        ok, total = await manual_react_all(chat_id, msg_id, emoji=emoji)
        await m.reply(f"⚡ Manual React complete: **{ok}/{total}** connected userbot(s) reacted!")
