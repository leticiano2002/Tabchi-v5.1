from telegram.ext import Application, CommandHandler, MessageHandler, ConversationHandler, CallbackQueryHandler, ContextTypes, filters
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity
from telegram.error import BadRequest
from telethon.sessions import StringSession
from telethon import TelegramClient
from telethon.tl import types
from telethon import errors

import config
from db import DataBase, BANNER_MAX_TEXT_LENGTH, TIMER_MIN_SECONDS, TIMER_MAX_SECONDS
from typing import List, Dict, Optional, Tuple
import asyncio
import html
import logging
import random
import math
import os
import time
import re

LOG_LEVEL = os.getenv("TABCHI_LOG_LEVEL", "INFO").upper()
logging.basicConfig(level=LOG_LEVEL, format="%(asctime)s - %(levelname)s - %(name)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("Tabchi > Bot")
logging.getLogger("Telethon").setLevel(logging.WARNING)
logging.getLogger("HTTPX").setLevel(logging.WARNING)

db = DataBase(config.DB_PATH, config.DB_KEY)
owner = config.OWNER_ID
admins: Dict[str, Dict] = {}  # admin_id -> AdminView handle (rebuilt after DB connect)
ADD_ADMIN_TIMEOUT = 600
ADD_TABCHI_BANNER_TIMEOUT = 120
ITEMS_PER_PAGE = 10
GROUP_TITLE_MAX_LENGTH = 40
GROUP_REFRESH_COOLDOWN_SECONDS = 30
OWNER_REPORT_REPEAT_WINDOW_SECONDS = 60
TELEGRAM_MESSAGE_MAX_LENGTH = 4096
GET_NEW_ADMIN_PHONE_NUMBER, GET_NEW_ADMIN_CODE, GET_NEW_ADMIN_PASSWORD = range(3)
GET_NEW_TABCHI_BANNER = range(1)
MIN_DELAY_BETWEEN_EACH_MESSAGE = 1
MAX_DELAY_BETWEEN_EACH_MESSAGE = 3
FLOOD_WAIT_MAX_SLEEP_SECONDS = 900

SORTED_BY_LABELS = {"random": "Random 🔀", "ordered": "Ordered ➡️", "reverse": "Reverse ⬅️"}


def is_owner(uid: str) -> bool:
    """Check whether a user ID belongs to the bot owner (single permission helper)."""
    return uid == owner


def is_admin(uid: str) -> bool:
    """Check whether a user ID belongs to a registered admin (single permission helper)."""
    return uid in admins


async def edit_message_safe(query, text: str, **kwargs) -> None:
    """Edit a message while tolerating the normal 'unchanged/gone' Telegram outcomes.

    'Message is not modified' (double tap on refresh) and 'message to edit not
    found' (stale message) are expected, not failures (Rule 5 / F9); anything
    else re-raises so the handler's error reporting sees real problems.
    """
    try:
        await query.edit_message_text(text, **kwargs)
    except BadRequest as edit_error:
        lowered = str(edit_error).lower()
        if "message is not modified" in lowered or "message to edit not found" in lowered or "there is no text" in lowered:
            return
        raise


async def answer_query(query, text: Optional[str] = None, show_alert: bool = False) -> None:
    """Answer a callback query so the client's loading indicator stops.

    Failures (e.g. query already answered or expired) are logged, not raised:
    an unanswered query must never break the handler flow (Rule 5).
    """
    try:
        await query.answer(text=text, show_alert=show_alert)
    except Exception as answer_error:
        log.debug("answer_query: could not answer callback query: %s", answer_error)


# --- owner error reporting (Rule 9) ----------------------------------------

_owner_report_history: Dict[str, float] = {}  # report key -> last sent timestamp


def _report_key(handler: str, error) -> str:
    """Build a deduplication key from handler name and error type + short text."""
    return f"{handler}:{type(error).__name__}:{str(error)[:80]}"


async def send_errors_to_owner(context, handler: str, error) -> bool:
    """Log an error with context and notify the owner (rate-limited, escaped).

    Repeated identical reports within one window are suppressed so a failing
    loop cannot flood the owner. Dynamic error text is HTML-escaped and the
    report is truncated to the Telegram message limit (Rule 3/9).
    """
    log.error("[%s] %s", handler, error, exc_info=error if isinstance(error, BaseException) else None)
    now = time.monotonic()
    key = _report_key(handler, error)
    last = _owner_report_history.get(key)
    if last is not None and now - last < OWNER_REPORT_REPEAT_WINDOW_SECONDS:
        return False  # identical report already sent recently; skip
    _owner_report_history[key] = now

    error_summary = html.escape(str(error))[:800]
    report_text = (
        f"⚠️ <b>Error in {html.escape(handler)}</b>\n"
        f"📍 Area: {html.escape(handler)}\n"
        f"❌ Error: <code>{error_summary}</code>\n"
        f"📝 Details: see the server log for the full traceback."
    )[:TELEGRAM_MESSAGE_MAX_LENGTH]
    try:
        await context.bot.send_message(owner, report_text, parse_mode="HTML")
        return True
    except Exception as notify_error:
        log.error("send_errors_to_owner: could not notify owner: %s", notify_error)
        return False


async def send_errors_to_admin(context, handler: str, error, admin_id: Optional[str] = None) -> bool:
    """Same reporting as :func:`send_errors_to_owner` but targeted at one admin."""
    log.error("[%s] (admin=%s) %s", handler, admin_id, error, exc_info=error if isinstance(error, BaseException) else None)
    target = admin_id if admin_id else owner
    error_summary = html.escape(str(error))[:800]
    report_text = (
        f"⚠️ <b>Error in {html.escape(handler)}</b>\n"
        f"📍 Area: {html.escape(handler)}\n"
        f"❌ Error: <code>{error_summary}</code>\n"
        f"📝 Details: see the server log for the full traceback."
    )[:TELEGRAM_MESSAGE_MAX_LENGTH]
    try:
        await context.bot.send_message(target, report_text, parse_mode="HTML")
        return True
    except Exception as notify_error:
        log.error("send_errors_to_admin: could not notify %s: %s", target, notify_error)
        return False


async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Catch exceptions that escape all handlers and report them to the owner (Rule 9)."""
    error = context.error
    handler_name = "unknown"
    if isinstance(update, Update) and update.callback_query and update.callback_query.data:
        handler_name = f"callback:{update.callback_query.data[:40]}"
    elif isinstance(update, Update) and update.effective_message:
        handler_name = f"message:{update.effective_message.text[:40] if update.effective_message.text else 'non-text'}"
    await send_errors_to_owner(context, handler_name, error)


async def build_tabchi_panel(uid: str) -> Tuple[str, InlineKeyboardMarkup]:
    """Build the Tabchi panel text and keyboard for one admin from current DB state."""
    admin_view = admins[uid]
    admin_data = await admin_view.tabchi_data()
    is_on = admin_data["status"]
    status_label = "ON 🟢" if is_on else "OFF 🔴"
    sorted_by = admin_data["sorted_by"]
    sorted_by_label = SORTED_BY_LABELS.get(sorted_by, "Not Found ❓")
    timer = admin_data["timer"]
    minutes, seconds = divmod(timer, 60)
    group_count = len(await admin_view.group_data())

    toggle_text = "⏹ Stop Tabchi" if is_on else "▶️ Start Tabchi"
    toggle_callback = "stop_tabchi" if is_on else "start_tabchi"

    text = (
        f"📊 <b>Tabchi Panel</b>\n\n"
        f"• Status: <b>{status_label}</b>\n"
        f"• Send order: <code>{sorted_by_label}</code>\n"
        f"• Delay between rounds: <b><code>{minutes}m {seconds:02d}s</code></b>\n"
        f"• Active groups: <b><code>{group_count}</code></b>\n\n"
        f"👇 Select what you want to do:"
    )
    buttons = [
        [InlineKeyboardButton(text=toggle_text, callback_data=toggle_callback,
                              style="success" if not is_on else "danger")],
        [InlineKeyboardButton(text="🔀 Change Send Order", callback_data="change_tabchi_sorted_by")],
        [
            InlineKeyboardButton(text="➖", callback_data="tabchi_minus_timer"),
            InlineKeyboardButton(text=f"⏱ {minutes}:{seconds:02d}", callback_data="show_timer"),
            InlineKeyboardButton(text="➕", callback_data="tabchi_plus_timer"),
        ],
        [InlineKeyboardButton(text="🗒 Banners", callback_data="show_tabchi_banners")],
        [InlineKeyboardButton(text="🔙 Back", callback_data="back_from_tabchi_management", style="primary")],
    ]
    return text, InlineKeyboardMarkup(buttons)


async def build_banner_list_view(uid: str) -> Tuple[str, list]:
    """Build the banner-list message text and shifted Bot API entities.

    The returned text is plain (no parse mode) because banner text is stored raw
    and user banners may contain characters that would break HTML; formatting is
    carried entirely by the stored entities (F5). Offsets are computed in UTF-16
    code units, matching Telegram's entity offsets.
    """
    banners_dict = (await admins[uid].tabchi_data())["banner"]
    banner_msg = "🗒 Banner List\n\n"
    final_entities: list = []

    if not banners_dict:
        banner_msg += "📭 Banner list is empty."
        return banner_msg, final_entities

    sorted_keys = sorted(banners_dict.keys(), key=int)
    for key in sorted_keys:
        banner_data = banners_dict[key]
        banner_text = banner_data.get("text", "NotBannerText")
        banner_entities_raw = banner_data.get("entities")

        base_offset_utf16 = len(banner_msg.encode("utf-16-le")) // 2
        prefix = f"#{key}:\n"
        banner_msg += prefix + banner_text + "\n\n"

        if isinstance(banner_entities_raw, list):
            prefix_length_utf16 = len(prefix.encode("utf-16-le")) // 2
            for entity_dict in banner_entities_raw:
                new_offset = base_offset_utf16 + prefix_length_utf16 + entity_dict["offset"]
                shifted_dict = entity_dict.copy()
                shifted_dict["offset"] = new_offset
                final_entities.append(MessageEntity.de_json(shifted_dict, None))

    return banner_msg, final_entities


async def build_banner_list_text(uid: str) -> Tuple[str, list]:
    """Backward-compatible wrapper for :func:`build_banner_list_view`."""
    return await build_banner_list_view(uid)


def main_menu_markup(uid: str) -> InlineKeyboardMarkup:
    """Build the main menu: owner sees only Admin Management (by design)."""
    if uid == owner:
        return InlineKeyboardMarkup([[InlineKeyboardButton(text="👑 Admin Management", callback_data="manage_admins", style="primary")]])
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(text="📊 Tabchi Management", callback_data="tabchi_management")],
        [InlineKeyboardButton(text="📤 Forwarder Management", callback_data="forwarder_management")],
        [InlineKeyboardButton(text="👥 Groups Management", callback_data="groups_management")],
    ])


def admins_menu_reply(uid: str) -> InlineKeyboardMarkup:
    """Keyboard shown to the owner after an admin flow ends or is abandoned."""
    return main_menu_markup(uid)


async def show_timer_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Answer the timer display button with the current round delay (F8)."""
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    try:
        if not is_admin(uid):
            await answer_query(query, "⛔ You're not allowed to do this.", show_alert=True)
            return
        timer = (await admins[uid].tabchi_data())["timer"]
        minutes, seconds = divmod(timer, 60)
        await answer_query(query, f"⏱ Current delay between rounds: {minutes}m {seconds:02d}s", show_alert=True)
    except Exception as E:
        await send_errors_to_owner(context, "show_timer_handler", E)

async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Greet the user and show the menu matching their role (owner / admin / stranger)."""
    user = update.effective_user
    uid = str(user.id)
    log.info("/start called by %s (%s)", uid, user.username)
    who_am_i = InlineKeyboardMarkup([[InlineKeyboardButton(text="Who am I?", url="https://t.me/Pv100RA")]])
    try:
        if is_owner(uid):
            await update.message.reply_text(
                "👋 Hey Creator <blockquote>@Pv100Ra</blockquote>\nWhat do you want to do?",
                reply_markup=main_menu_markup(uid), parse_mode="HTML",
            )
        elif is_admin(uid):
            await update.message.reply_text(
                "<blockquote>Welcome to the <b>best Tabchi</b> 🔥</blockquote>\n<b>Select an option below:</b>",
                reply_markup=main_menu_markup(uid), parse_mode="HTML",
            )
        else:
            msg = f"<b><tg-spoiler>Who is <a href='tg://user?id={user.id}'>{user.id}</a>?</tg-spoiler></b>"
            await update.message.reply_text(text=msg, reply_markup=who_am_i, parse_mode="HTML")
    except Exception as E:
        await send_errors_to_owner(context, "start_handler", E)

async def manage_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.callback_query.from_user
    uid = str(user.id)
    query = update.callback_query
    data = query.data
    owner_manage_reply = InlineKeyboardMarkup([
        [InlineKeyboardButton(text="➕ Add Admin", callback_data="add_admin", style="success")],
        [InlineKeyboardButton(text="➖ Remove Admin", callback_data="remove_admin", style="danger")],
        [InlineKeyboardButton(text="🔙 Back", callback_data="back_from_manage", style="primary")],
    ])
    try:
        if data == "manage_admins":
            if not is_owner(uid):
                await answer_query(query, "⛔ You're not allowed to do this.", show_alert=True)
                return
            await answer_query(query)
            log.info("Owner %s opened Admin Management panel", uid)
            await edit_message_safe(query, "👑 Admin Management Panel:\n\n👇 Choose an action:", reply_markup=owner_manage_reply)
    except Exception as E:
        await send_errors_to_owner(context, "manage_handler", E)

async def back_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.callback_query.from_user
    uid = str(user.id)
    query = update.callback_query
    data = query.data
    owner_manage_reply = InlineKeyboardMarkup([
        [InlineKeyboardButton(text="➕ Add Admin", callback_data="add_admin", style="success")],
        [InlineKeyboardButton(text="➖ Remove Admin", callback_data="remove_admin", style="danger")],
        [InlineKeyboardButton(text="🔙 Back", callback_data="back_from_manage", style="primary")],
    ])
    try:
        await answer_query(query)
        if data == "back_from_manage":
            if not is_owner(uid):
                return
            await edit_message_safe(query, "🏠 Returned to main menu:", reply_markup=main_menu_markup(uid))

        elif data == "back_from_remove_admin":
            if not is_owner(uid):
                return
            await edit_message_safe(query, "ℹ️ Remove Admin canceled.\n\n👑 Returned to Admin Management:", reply_markup=owner_manage_reply)

        elif data == "back_from_tabchi_management":
            if not is_admin(uid):
                return
            await edit_message_safe(query, "🏠 Returned to main menu:", reply_markup=main_menu_markup(uid))

        elif data == "back_from_groups_management":
            if not is_admin(uid):
                return
            await edit_message_safe(query, "🏠 Returned to main menu:", reply_markup=main_menu_markup(uid))

        elif data == "back_from_change_tabchi_sorted_by":
            if not is_admin(uid):
                return
            text, markup = await build_tabchi_panel(uid)
            await edit_message_safe(query, f"ℹ️ Change Send Order canceled.\n\n{text}", reply_markup=markup, parse_mode="HTML")

        elif data == "back_from_change_tabchi_banner":
            if not is_admin(uid):
                return
            text, markup = await build_tabchi_panel(uid)
            await edit_message_safe(query, f"ℹ️ Change Banner canceled.\n\n{text}", reply_markup=markup, parse_mode="HTML")

        elif data == "back_from_remove_tabchi_banner":
            if not is_admin(uid):
                return
            admin_tabchi_banner_reply = InlineKeyboardMarkup([
                [InlineKeyboardButton(text="➕ Add Banner", callback_data="add_tabchi_banner", style="success"),
                 InlineKeyboardButton(text="➖ Remove Banner", callback_data="remove_tabchi_banner", style="danger")],
                [InlineKeyboardButton(text="🔙 Back", callback_data="back_from_change_tabchi_banner", style="primary")],
            ])
            banner_msg, final_entities = await build_banner_list_view(uid)
            await edit_message_safe(
                query, text=banner_msg, entities=final_entities, reply_markup=admin_tabchi_banner_reply,
                disable_web_page_preview=True,
            )
    except Exception as E:
        await send_errors_to_owner(context, "back_handler", E)

async def get_new_admin_phone_number(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Entry point of the add-admin conversation: ask for the new admin's phone number."""
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    data = query.data
    cancel_reply = InlineKeyboardMarkup([[InlineKeyboardButton(text="🔙 Back", callback_data="cancel_add_new_admin", style="primary")]])

    try:
        if data == "add_admin":
            if not is_owner(uid):
                await answer_query(query, "⛔ You're not allowed to do this.", show_alert=True)
                return ConversationHandler.END
            await answer_query(query)
            await edit_message_safe(
                query,
                "📱 Send the phone number of the admin you want to add.\n"
                "💡 Example: +10000000000",
                reply_markup=cancel_reply,
            )
            return GET_NEW_ADMIN_PHONE_NUMBER
    except Exception as E:
        await send_errors_to_owner(context, "get_new_admin_phone_number", E)
    return ConversationHandler.END

async def get_new_admin_code(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive the new admin's phone number and send a Telegram login code to it."""
    uid = str(update.effective_user.id)
    message = update.effective_message
    if message is None or not message.text:
        return GET_NEW_ADMIN_PHONE_NUMBER  # edited/non-text update: ignore (F13)
    phone = message.text.strip().replace(" ", "")
    cleaned = re.sub(r"[^\d+]", "", phone)
    cancel_reply = InlineKeyboardMarkup([[InlineKeyboardButton(text="🔙 Back", callback_data="cancel_add_new_admin", style="primary")]])

    try:
        if not is_owner(uid):
            return ConversationHandler.END

        if not re.fullmatch(r"\+\d{6,15}", cleaned):
            await message.reply_text(
                "❌ Invalid phone number format.\n"
                "💡 Example: +10000000000\n"
                "📌 Send a phone number starting with + and country code (6-15 digits).\n"
                "Try again:",
                reply_markup=cancel_reply,
            )
            return GET_NEW_ADMIN_PHONE_NUMBER

        client = TelegramClient(
            session=StringSession(), api_id=config.API_ID, api_hash=config.API_HASH,
            device_model="Samsung Galaxy S24 Ultra",
        )
        await client.connect()
        await client.send_code_request(cleaned)
        context.user_data["client"] = client
        context.user_data["phone"] = cleaned
        log.info("Owner %s requested login code for %s", uid, cleaned)
        await message.reply_text(
            "🔐 A 5-digit login code was sent to the account.\n"
            "📩 Send the code here (it stays private):",
            reply_markup=cancel_reply,
        )
        return GET_NEW_ADMIN_CODE
    except errors.PhoneNumberInvalidError:
        await message.reply_text(
            "❌ This phone number is invalid.\n"
            "💡 Example: +10000000000\n"
            "Try again:",
            reply_markup=cancel_reply,
        )
        return GET_NEW_ADMIN_PHONE_NUMBER
    except Exception as E:
        await send_errors_to_owner(context, "get_new_admin_code", E)
        return ConversationHandler.END

async def _finish_admin_signup(update: Update, context: ContextTypes.DEFAULT_TYPE, client) -> int:
    """Shared tail of the add-admin flow after a successful login: persist and report.

    Called by both the code step and the 2FA password step. Disconnects the
    Telethon client in every outcome so no connection leaks (F10).
    """
    admins_reply = InlineKeyboardMarkup([[InlineKeyboardButton(text="👑 Admin Management", callback_data="manage_admins", style="primary")]])
    try:
        string_session = client.session.save()
        me = await client.get_me()
        admin_id = me.id
        username = me.username or "NotUsername"
        first_name = me.first_name or "NotFirstName"
        last_name = me.last_name or "NotLastName"

        ok = await db.add_admin_data(
            admin_id=admin_id, username=username, first_name=first_name, last_name=last_name,
            phone_number=me.phone, lang_code=me.lang_code, string_session=string_session,
        )
        if ok:
            admins[admin_id] = db.get_admin(str(admin_id))  # register the new admin live
            log.info("New admin added: %s (@%s)", admin_id, username)
            await update.effective_message.reply_text(
                f"✅ User <code>{admin_id}</code> was successfully added as Admin.",
                reply_markup=admins_reply, parse_mode="HTML",
            )
        else:
            log.warning("Admin %s already existed, signup skipped", admin_id)
            await update.effective_message.reply_text(
                f"ℹ️ User <code>{admin_id}</code> is already an Admin.",
                reply_markup=admins_reply, parse_mode="HTML",
            )
    except Exception as signup_error:
        await send_errors_to_owner(context, "_finish_admin_signup", signup_error)
    finally:
        try:
            await client.disconnect()
        except Exception as disconnect_error:
            log.warning("_finish_admin_signup: client disconnect failed: %s", disconnect_error)
        context.user_data.pop("client", None)
        context.user_data.pop("phone", None)
    return ConversationHandler.END

async def get_new_admin_password(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive the login code and sign the new admin in (or hand off to the 2FA step)."""
    uid = str(update.effective_user.id)
    message = update.effective_message
    if message is None or not message.text:
        return GET_NEW_ADMIN_CODE  # edited/non-text update: ignore (F13)
    code = message.text.strip()
    code_clean = re.sub(r"\D", "", code)
    cancel_reply = InlineKeyboardMarkup([[InlineKeyboardButton(text="🔙 Back", callback_data="cancel_add_new_admin", style="primary")]])

    try:
        if not is_owner(uid):
            return ConversationHandler.END

        if len(code_clean) != 5:
            await message.reply_text(
                "❌ Send only the 5-digit login code.\n"
                "💡 Example: 53791\n"
                "Try again:",
                reply_markup=cancel_reply,
            )
            return GET_NEW_ADMIN_CODE

        client = context.user_data.get("client")
        phone = context.user_data.get("phone")
        if not client or not phone:
            context.user_data.pop("client", None)
            context.user_data.pop("phone", None)
            await message.reply_text("⚠️ Session expired, please start over.", reply_markup=admins_menu_reply(uid))
            return ConversationHandler.END

        try:
            await client.sign_in(phone, code_clean)
            if await client.is_user_authorized():
                return await _finish_admin_signup(update, context, client)
        except errors.PhoneCodeInvalidError:
            # The submitted code is never echoed back (F16, Rule 4).
            await message.reply_text(
                "❌ This login code is invalid.\n"
                "📌 Check the code Telegram sent to the account and try again:",
                reply_markup=cancel_reply,
            )
            return GET_NEW_ADMIN_CODE
        except errors.PhoneCodeExpiredError:
            await message.reply_text(
                "❌ This login code expired.\n"
                "📱 Send the phone number again to get a new code:",
                reply_markup=cancel_reply,
            )
            return GET_NEW_ADMIN_PHONE_NUMBER
        except errors.SessionPasswordNeededError:
            await message.reply_text(
                "🔒 This account has 2FA enabled.\n"
                "🔑 Send the 2FA password here:",
                reply_markup=cancel_reply,
            )
            return GET_NEW_ADMIN_PASSWORD
    except Exception as E:
        await send_errors_to_owner(context, "get_new_admin_password", E)
        return ConversationHandler.END

async def add_new_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive the 2FA password and finish the new admin's sign-in."""
    uid = str(update.effective_user.id)
    message = update.effective_message
    if message is None or not message.text:
        return GET_NEW_ADMIN_PASSWORD  # edited/non-text update: ignore (F13)
    client = context.user_data.get("client")
    cancel_reply = InlineKeyboardMarkup([[InlineKeyboardButton(text="🔙 Back", callback_data="cancel_add_new_admin", style="primary")]])

    try:
        if not is_owner(uid):
            return ConversationHandler.END
        if not client:
            context.user_data.pop("client", None)
            context.user_data.pop("phone", None)
            await message.reply_text("⚠️ Session expired, please start over.", reply_markup=admins_menu_reply(uid))
            return ConversationHandler.END

        try:
            await client.sign_in(password=message.text)
            if await client.is_user_authorized():
                return await _finish_admin_signup(update, context, client)
        except errors.PhoneCodeExpiredError:
            await message.reply_text(
                "❌ Login code expired.\n"
                "📱 Send the phone number again to get a new code:",
                reply_markup=cancel_reply,
            )
            return GET_NEW_ADMIN_PHONE_NUMBER
        except errors.PasswordHashInvalidError:
            await message.reply_text(
                "❌ Incorrect password.\n"
                "🔑 Try again:",
                reply_markup=cancel_reply,
            )
            return GET_NEW_ADMIN_PASSWORD
    except Exception as E:
        await send_errors_to_owner(context, "add_new_admin", E)
        return ConversationHandler.END

async def get_new_admin_timeout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Notify the owner and clean up when the add-admin conversation times out (F10)."""
    uid = str(update.effective_user.id)
    try:
        if is_owner(uid):
            client = context.user_data.get("client")
            if client:
                try:
                    await client.disconnect()
                except Exception as disconnect_error:
                    log.warning("get_new_admin_timeout: client disconnect failed: %s", disconnect_error)
            context.user_data.pop("client", None)
            context.user_data.pop("phone", None)
            log.info("Add-admin conversation timed out for owner %s", uid)
            await context.bot.send_message(
                chat_id=uid,
                text="⌛ Time to add a new admin is up.\n🏠 Returned to main menu:",
                reply_markup=main_menu_markup(uid),
            )
    except Exception as E:
        await send_errors_to_owner(context, "get_new_admin_timeout", E)

async def cancel_add_new_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancel the add-admin flow, clean up the pending Telethon client, and return home."""
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    data = query.data
    try:
        if data == "cancel_add_new_admin":
            if not is_owner(uid):
                return ConversationHandler.END
            client = context.user_data.get("client")
            if client:
                try:
                    await client.disconnect()
                except Exception as disconnect_error:
                    log.warning("cancel_add_new_admin: client disconnect failed: %s", disconnect_error)
            context.user_data.pop("client", None)
            context.user_data.pop("phone", None)
            await answer_query(query)
            await edit_message_safe(
                query, "ℹ️ Add New Admin canceled.\n\n🏠 Returned to main menu:",
                reply_markup=main_menu_markup(uid),
            )
            return ConversationHandler.END
    except Exception as E:
        await send_errors_to_owner(context, "cancel_add_new_admin", E)
    return ConversationHandler.END

async def remove_admin_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the list of admins the owner can remove."""
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    data = query.data
    try:
        if data == "remove_admin":
            if not is_owner(uid):
                await answer_query(query, "⛔ You're not allowed to do this.", show_alert=True)
                return
            await answer_query(query)
            admin_ids = await db.get_all_admin_ids()
            buttons = [
                [InlineKeyboardButton(text=f"❌ {admin_id}", callback_data=f"ask_remove_admin_{admin_id}", style="danger")]
                for admin_id in admin_ids
            ]
            if not buttons:
                await answer_query(query, "📭 Admin list is empty.", show_alert=True)
                return
            buttons.append([InlineKeyboardButton(text="🔙 Back", callback_data="back_from_remove_admin", style="primary")])
            await edit_message_safe(query, "🗑 Choose an admin to remove:", reply_markup=InlineKeyboardMarkup(buttons))
    except Exception as E:
        await send_errors_to_owner(context, "remove_admin_list", E)

async def ask_remove_admin_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the destructive-action confirmation screen before removing an admin (F12)."""
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    # callback shape: ask_remove_admin_<admin_id>
    admin_id = data[len("ask_remove_admin_"):]
    try:
        if not is_owner(uid):
            await answer_query(query, "⛔ You're not allowed to do this.", show_alert=True)
            return
        if not await db.admin_exists(admin_id):
            await answer_query(query, f"⚠️ Admin {admin_id} was not found!", show_alert=True)
            return
        await answer_query(query)
        confirm_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton(text="🗑 Yes, remove this admin", callback_data=f"remove_admin_{admin_id}", style="danger")],
            [InlineKeyboardButton(text="🔙 Back", callback_data="back_from_remove_admin", style="primary")],
        ])
        await edit_message_safe(
            query,
            f"⚠️ <b>Remove Admin?</b>\n\n"
            f"📌 Admin <code>{html.escape(str(admin_id))}</code> will be removed together with all their"
            f" groups, banners, and settings. This cannot be undone.",
            reply_markup=confirm_markup, parse_mode="HTML",
        )
    except Exception as E:
        await send_errors_to_owner(context, "ask_remove_admin_confirmation", E)

async def remove_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Final confirmed removal of one admin (reached only via the confirmation screen)."""
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    data = query.data
    parts = data.strip().split("_")
    admin_id = str(parts[2]) if len(parts) > 2 else ""
    owner_manage_reply = InlineKeyboardMarkup([
        [InlineKeyboardButton(text="➕ Add Admin", callback_data="add_admin", style="success")],
        [InlineKeyboardButton(text="➖ Remove Admin", callback_data="remove_admin", style="danger")],
        [InlineKeyboardButton(text="🔙 Back", callback_data="back_from_manage", style="primary")],
    ])
    try:
        if not is_owner(uid):
            await answer_query(query, "⛔ You're not allowed to do this.", show_alert=True)
            return
        await answer_query(query)
        if not await db.admin_exists(admin_id):
            await answer_query(query, f"⚠️ Admin {admin_id} was not found in the database!", show_alert=True)
            return
        admin_view = db.get_admin(admin_id)
        admin_username = (await admin_view.identity()).get("username", "NotUsername")
        # Stop a running Tabchi sender before deleting the admin's data.
        task = context.bot_data.get(f"tabchi_task_{admin_id}")
        if task and not task.done():
            await db.offline_tabchi_status(admin_id)
            task.cancel()
        admins.pop(admin_id, None)  # drop from the live registry
        await db.remove_admin_data(admin_id)
        log.info("Owner %s removed admin %s (@%s)", uid, admin_id, admin_username)
        await edit_message_safe(
            query,
            f"✅ Admin <code>{html.escape(str(admin_id))}</code> (@{html.escape(str(admin_username))}) removed.",
            reply_markup=owner_manage_reply, parse_mode="HTML",
        )
    except Exception as E:
        await send_errors_to_owner(context, "remove_admin", E)

# admins handlers ===>
async def tabchi_management_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Open the Tabchi panel for one admin."""
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    data = query.data
    try:
        if data == "tabchi_management":
            if not is_admin(uid):
                await answer_query(query, "⛔ You're not allowed to do this.", show_alert=True)
                return
            await answer_query(query)
            text, markup = await build_tabchi_panel(uid)
            await edit_message_safe(query, text, reply_markup=markup, parse_mode="HTML")
    except Exception as E:
        await send_errors_to_owner(context, "tabchi_management_handler", E)

async def extract_telethon_entities(entities_as_dicts: List[Dict]) -> list:
    """Convert stored Bot API entity dicts into Telethon entity objects for sending."""
    if not isinstance(entities_as_dicts, list):
        return []

    final_telethon_entities = []
    for entity_dict in entities_as_dicts:
        entity_type = entity_dict.get("type")
        offset = entity_dict.get("offset")
        length = entity_dict.get("length")
        url = entity_dict.get("url")

        if entity_type == "bold":
            final_telethon_entities.append(types.MessageEntityBold(offset, length))
        elif entity_type == "italic":
            final_telethon_entities.append(types.MessageEntityItalic(offset, length))
        elif entity_type == "code":
            final_telethon_entities.append(types.MessageEntityCode(offset, length))
        elif entity_type == "pre":
            final_telethon_entities.append(types.MessageEntityPre(offset, length, ""))
        elif entity_type == "underline":
            final_telethon_entities.append(types.MessageEntityUnderline(offset, length))
        elif entity_type == "strikethrough":
            final_telethon_entities.append(types.MessageEntityStrike(offset, length))
        elif entity_type == "blockquote":
            final_telethon_entities.append(types.MessageEntityBlockquote(offset, length))
        elif entity_type == "spoiler":
            final_telethon_entities.append(types.MessageEntitySpoiler(offset, length))
        elif entity_type == "text_link" and url:
            final_telethon_entities.append(types.MessageEntityTextUrl(offset, length, url))
    return final_telethon_entities

async def extract_tabchi_group(group_data) -> list:
    """Select group IDs that are enabled and free of recorded send errors."""
    active_groups = []
    for gap_id, gap_info in group_data.items():
        has_permission = gap_info.get("group_permission", False)
        no_error = gap_info.get("group_error", "NoErrorYet") == "NoErrorYet"
        if has_permission and no_error:
            active_groups.append(int(gap_id))
    return active_groups

async def tabchi_sender_handler(context: ContextTypes.DEFAULT_TYPE, admin_id: str):
    """Background loop that sends the current banner to all eligible groups per round.

    Reads fresh state from the DB each round so panel changes apply on restart
    (Tabchi must be stopped/started for changes, matching the panel warnings).
    Flood waits are respected by sleeping for the requested duration (F4); a
    successful send clears any previous error on that group (F3).
    """
    log.info("Tabchi sender loop started for admin %s", admin_id)
    try:
        current_index = 0
        while True:
            if admin_id not in admins:
                log.warning("Tabchi sender: admin %s no longer exists, stopping loop", admin_id)
                break

            admin_view = admins[admin_id]
            tabchi_data = await admin_view.tabchi_data()
            if not tabchi_data["status"]:
                log.info("Tabchi sender: status OFF for admin %s, stopping loop", admin_id)
                break

            admin_session = await admin_view.account_session()
            if not admin_session:
                log.error("Tabchi sender: no session for admin %s, stopping loop", admin_id)
                break

            group_data = await admin_view.group_data()
            active_groups = await extract_tabchi_group(group_data=group_data)
            all_banners = tabchi_data.get("banner", {})
            sorted_by = tabchi_data.get("sorted_by", "ordered")
            delay = tabchi_data.get("timer", 60)
            delay_between_group = 2

            if not active_groups or not all_banners:
                log.debug("Tabchi sender: nothing to send for admin %s (groups=%d, banners=%d)", admin_id, len(active_groups), len(all_banners))
                await asyncio.sleep(delay)
                continue

            banner_keys = sorted(all_banners.keys(), key=int)
            if sorted_by == "random":
                banner_to_send_key = random.choice(banner_keys)
            else:
                if current_index >= len(banner_keys):
                    current_index = 0
                banner_to_send_key = banner_keys[-(current_index + 1)] if sorted_by == "reverse" else banner_keys[current_index]
                current_index += 1

            banner_data = all_banners[banner_to_send_key]
            banner_text = banner_data.get("text", "NotBannerText")
            banner_entities = banner_data.get("entities")
            final_entities = await extract_telethon_entities(entities_as_dicts=banner_entities)

            async with TelegramClient(StringSession(admin_session), config.API_ID, config.API_HASH) as client:
                await client.get_dialogs()

                for group_id in active_groups:
                    if admin_id not in admins or not (await admins[admin_id].tabchi_data())["status"]:
                        raise asyncio.CancelledError("Stop command received by admin.")

                    try:
                        input_entity = await client.get_entity(group_id)
                        await client.send_message(
                            entity=input_entity, message=banner_text,
                            formatting_entities=final_entities, link_preview=False,
                        )
                        log.info("Banner #%s sent to group %s (admin %s)", banner_to_send_key, group_id, admin_id)
                        if group_data.get(str(group_id), {}).get("group_error", "NoErrorYet") != "NoErrorYet":
                            await db.clear_admin_group_error(admin_id=admin_id, group_id=str(group_id))
                        await asyncio.sleep(random.uniform(MIN_DELAY_BETWEEN_EACH_MESSAGE, MAX_DELAY_BETWEEN_EACH_MESSAGE))

                    except errors.FloodWaitError as E:
                        # Respect Telegram's retry-after within a sane ceiling (Rule 12).
                        wait_seconds = min(E.seconds, FLOOD_WAIT_MAX_SLEEP_SECONDS)
                        log.warning("FloodWait for group %s (admin %s): sleeping %ss", group_id, admin_id, wait_seconds)
                        await db.add_admin_group_error(admin_id=admin_id, group_id=str(group_id), group_error=f"FloodWaitError: wait {E.seconds/60:.1f} min")
                        await asyncio.sleep(wait_seconds)
                        await db.clear_admin_group_error(admin_id=admin_id, group_id=str(group_id))
                    except errors.ChannelBannedError as E:
                        await db.add_admin_group_error(admin_id=admin_id, group_id=str(group_id), group_error=f"ChannelBannedError: {E}")
                    except errors.ChannelIdInvalidError as E:
                        await db.add_admin_group_error(admin_id=admin_id, group_id=str(group_id), group_error=f"ChannelIdInvalidError: {E}")
                    except errors.ChatWriteForbiddenError as E:
                        await db.add_admin_group_error(admin_id=admin_id, group_id=str(group_id), group_error=f"ChatWriteForbiddenError: {E}")
                    except errors.UserBannedInChannelError as E:
                        await db.add_admin_group_error(admin_id=admin_id, group_id=str(group_id), group_error=f"UserBannedInChannelError: {E}")
                    except errors.RPCError as E:
                        await db.add_admin_group_error(admin_id=admin_id, group_id=str(group_id), group_error=f"RPCError: {E}")
                    except (ValueError, TypeError) as E:
                        await send_errors_to_owner(context, "tabchi_sender_handler", E)
                    except Exception as E:
                        await send_errors_to_admin(context, "tabchi_sender_handler", E, admin_id=admin_id)
                    await asyncio.sleep(delay_between_group)
            await asyncio.sleep(delay)
    except asyncio.CancelledError:
        log.info("Tabchi sender loop cancelled for admin %s", admin_id)
    except Exception as E:
        await send_errors_to_owner(context, "tabchi_sender_handler", E)
    finally:
        context.bot_data.pop(f"tabchi_task_{admin_id}", None)
        log.info("Tabchi sender loop finished for admin %s", admin_id)

async def change_tabchi_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start or stop the Tabchi sender loop for one admin (double-tap safe)."""
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    data = query.data

    try:
        if not is_admin(uid):
            await answer_query(query, "⛔ You're not allowed to do this.", show_alert=True)
            return

        if data == "start_tabchi":
            existing_task = context.bot_data.get(f"tabchi_task_{uid}")
            if existing_task and not existing_task.done():
                await answer_query(query, "Tabchi is already running.")
                return

            group_data = await admins[uid].group_data()
            all_banners = (await admins[uid].tabchi_data()).get("banner", {})
            active_groups = [g for g, info in group_data.items() if info.get("group_permission", False)]
            if not active_groups:
                await answer_query(query, "⚠️ You have no enabled group. Enable at least one group first.", show_alert=True)
                return
            if not all_banners:
                await answer_query(query, "⚠️ You have no banner. Add a banner first.", show_alert=True)
                return

            started = await db.online_tabchi_status(uid)
            if not started:
                await answer_query(query, "⚠️ There was a problem starting Tabchi.", show_alert=True)
                return

            task = asyncio.create_task(tabchi_sender_handler(context, uid))
            context.bot_data[f"tabchi_task_{uid}"] = task
            log.info("Admin %s started Tabchi", uid)
            await answer_query(query, "Tabchi started ▶️")
            text, markup = await build_tabchi_panel(uid)
            await edit_message_safe(query, text, reply_markup=markup, parse_mode="HTML")

        elif data == "stop_tabchi":
            stopped = await db.offline_tabchi_status(uid)
            task = context.bot_data.get(f"tabchi_task_{uid}")
            if not stopped:
                await answer_query(query, "⚠️ There was a problem stopping Tabchi.", show_alert=True)
                return

            if task and not task.done():
                task.cancel()
                log.info("Admin %s stopped Tabchi", uid)
                await answer_query(query, "Tabchi stopped ⏹")
            else:
                await answer_query(query, "Tabchi was already stopped.")

            text, markup = await build_tabchi_panel(uid)
            await edit_message_safe(query, text, reply_markup=markup, parse_mode="HTML")
    except Exception as E:
        await send_errors_to_owner(context, "change_tabchi_status", E)

async def _tabchi_sorted_by(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the send-order selection menu."""
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    data = query.data

    try:
        if data != "change_tabchi_sorted_by" or not is_admin(uid):
            return
        await answer_query(query)
        buttons = [
            [InlineKeyboardButton(text="🔀 Random", callback_data="change_tabchi_sorted_random")],
            [InlineKeyboardButton(text="➡️ Ordered", callback_data="change_tabchi_sorted_ordered")],
            [InlineKeyboardButton(text="⬅️ Reverse", callback_data="change_tabchi_sorted_reverse")],
            [InlineKeyboardButton(text="🔙 Back", callback_data="back_from_change_tabchi_sorted_by", style="primary")],
        ]
        await edit_message_safe(query, "🔀 Select the send order for banners:", reply_markup=InlineKeyboardMarkup(buttons))
    except Exception as E:
        await send_errors_to_owner(context, "_tabchi_sorted_by", E)

async def change_tabchi_sorted_by(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Store the selected send order and reopen the Tabchi panel."""
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    data = query.data
    valid_queries = {"change_tabchi_sorted_random": "random", "change_tabchi_sorted_ordered": "ordered", "change_tabchi_sorted_reverse": "reverse"}

    try:
        if data not in valid_queries or not is_admin(uid):
            return
        new_sorted_by = valid_queries[data]
        if not await db.update_tabchi_sorted_by(uid, new_sorted_by):
            await answer_query(query, "⚠️ Could not update the send order.", show_alert=True)
            return
        log.info("Admin %s changed sorted_by to %s", uid, new_sorted_by)

        is_on = (await admins[uid].tabchi_data())["status"]
        answer = f"✅ Send order updated to: {SORTED_BY_LABELS[new_sorted_by]}\n"
        if is_on:
            answer += "⚠️ Tabchi is currently ON. Restart it for this change to apply."
            await answer_query(query, answer, show_alert=True)
        else:
            await answer_query(query, answer)

        text, markup = await build_tabchi_panel(uid)
        await edit_message_safe(query, text, reply_markup=markup, parse_mode="HTML")
    except Exception as E:
        await send_errors_to_owner(context, "change_tabchi_sorted_by", E)

async def change_tabchi_timer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Adjust the round delay in 15-second steps (bounded) and reopen the panel."""
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    data = query.data

    try:
        if not is_admin(uid):
            return
        old_timer = (await admins[uid].tabchi_data())["timer"]
        direction = data.split("_")[1]

        if direction == "plus":
            new_timer = min(old_timer + 15, TIMER_MAX_SECONDS)
            await db.update_tabchi_timer(uid, new_timer)
            answer = "➕ 15 seconds added to the timer.\n"
        elif direction == "minus":
            if old_timer <= TIMER_MIN_SECONDS:
                await answer_query(query, "⚠️ Timer cannot go below 15 seconds.")
                return
            await db.update_tabchi_timer(uid, old_timer - 15)
            answer = "➖ 15 seconds removed from the timer.\n"
        else:
            return

        log.info("Admin %s changed timer (%s) -> %ss", uid, direction, new_timer if direction == "plus" else old_timer - 15)
        is_on = (await admins[uid].tabchi_data())["status"]
        if is_on:
            answer += "⚠️ Tabchi is currently ON. Restart it for this change to apply."
            await answer_query(query, answer, show_alert=True)
        else:
            await answer_query(query, answer)

        text, markup = await build_tabchi_panel(uid)
        await edit_message_safe(query, text, reply_markup=markup, parse_mode="HTML")
    except Exception as E:
        await send_errors_to_owner(context, "change_tabchi_timer", E)

async def change_tabchi_banner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the banner list with add/remove actions (plain text + entities, no parse mode)."""
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    data = query.data
    admin_tabchi_banner_reply = InlineKeyboardMarkup([
        [InlineKeyboardButton(text="➕ Add Banner", callback_data="add_tabchi_banner", style="success"),
         InlineKeyboardButton(text="➖ Remove Banner", callback_data="remove_tabchi_banner", style="danger")],
        [InlineKeyboardButton(text="🔙 Back", callback_data="back_from_change_tabchi_banner", style="primary")],
    ])

    try:
        if data != "show_tabchi_banners" or not is_admin(uid):
            return
        await answer_query(query)
        banner_msg, final_entities = await build_banner_list_view(uid)
        await edit_message_safe(
            query, text=banner_msg, entities=final_entities, reply_markup=admin_tabchi_banner_reply,
            disable_web_page_preview=True,
        )
    except Exception as E:
        await send_errors_to_owner(context, "change_tabchi_banner", E)

async def add_tabchi_banner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Entry point of the add-banner conversation."""
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    data = query.data
    cancel_reply = InlineKeyboardMarkup([[InlineKeyboardButton(text="🔙 Back", callback_data="cancel_add_tabchi_banner", style="primary")]])

    try:
        if data == "add_tabchi_banner":
            if not is_admin(uid):
                return ConversationHandler.END
            await answer_query(query)
            await edit_message_safe(
                query,
                "✍️ Send your new banner text.\n"
                "💡 You can use Telegram formatting (bold, italic, links) — it will be preserved.\n"
                f"📌 Maximum length: {BANNER_MAX_TEXT_LENGTH} characters.",
                reply_markup=cancel_reply,
            )
            return GET_NEW_TABCHI_BANNER
    except Exception as E:
        await send_errors_to_owner(context, "add_tabchi_banner", E)
    return ConversationHandler.END

async def get_new_tabchi_banner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive the banner text, validate it, store it, and show the updated list."""
    uid = str(update.effective_user.id)
    message = update.effective_message
    admin_tabchi_banner_reply = InlineKeyboardMarkup([
        [InlineKeyboardButton(text="➕ Add Banner", callback_data="add_tabchi_banner", style="success"),
         InlineKeyboardButton(text="➖ Remove Banner", callback_data="remove_tabchi_banner", style="danger")],
        [InlineKeyboardButton(text="🔙 Back", callback_data="back_from_change_tabchi_banner", style="primary")],
    ])

    try:
        if not is_admin(uid):
            return ConversationHandler.END

        if message is None or not message.text:
            if message is not None:
                await message.reply_text(
                    "❌ Please send a text message for the banner.\n"
                    "💡 Formatting (bold, italic, links) is allowed.\n"
                    "Try again:",
                )
            return GET_NEW_TABCHI_BANNER

        banner_tabchi_text = message.text.strip()
        if not banner_tabchi_text:
            await message.reply_text("❌ The banner cannot be empty.\n✍️ Send the banner text again:")
            return GET_NEW_TABCHI_BANNER
        if len(banner_tabchi_text) > BANNER_MAX_TEXT_LENGTH:
            await message.reply_text(
                f"❌ This banner is too long ({len(banner_tabchi_text)} characters).\n"
                f"📌 Send a banner with at most {BANNER_MAX_TEXT_LENGTH} characters.\n"
                "✍️ Try again:",
            )
            return GET_NEW_TABCHI_BANNER

        entities_as_dicts = [entity.to_dict() for entity in (message.entities or [])]
        if not await db.add_admin_tabchi_banner(uid, banner_tabchi_text, entities_as_dicts):
            await message.reply_text("⚠️ Could not save the banner (limit reached or storage error). Try again:")
            return GET_NEW_TABCHI_BANNER
        log.info("Admin %s added a new banner", uid)

        banner_msg, final_entities = await build_banner_list_view(uid)
        is_on = (await admins[uid].tabchi_data())["status"]
        if is_on:
            banner_msg = "⚠️ Tabchi is currently ON. Restart it for this change to apply.\n\n" + banner_msg

        await message.reply_text(
            text=banner_msg, entities=final_entities, reply_markup=admin_tabchi_banner_reply,
            disable_web_page_preview=True,
        )
        return ConversationHandler.END
    except Exception as E:
        await send_errors_to_owner(context, "get_new_tabchi_banner", E)
        return ConversationHandler.END

async def get_new_tabchi_banner_timeout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Notify the admin when the add-banner conversation times out."""
    uid = str(update.effective_user.id)
    admin_tabchi_banner_reply = InlineKeyboardMarkup([
        [InlineKeyboardButton(text="➕ Add Banner", callback_data="add_tabchi_banner", style="success"),
         InlineKeyboardButton(text="➖ Remove Banner", callback_data="remove_tabchi_banner", style="danger")],
        [InlineKeyboardButton(text="🔙 Back", callback_data="back_from_change_tabchi_banner", style="primary")],
    ])
    try:
        if is_admin(uid):
            log.info("Add-banner conversation timed out for admin %s", uid)
            await context.bot.send_message(chat_id=uid, text="⌛ Time to add a banner is up.\n🗒 Returned to banner menu:", reply_markup=admin_tabchi_banner_reply)
    except Exception as E:
        await send_errors_to_admin(context, "get_new_tabchi_banner_timeout", E, admin_id=uid)

async def cancel_add_tabchi_banner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancel the add-banner flow and return to the banner list."""
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    data = query.data
    admin_tabchi_banner_reply = InlineKeyboardMarkup([
        [InlineKeyboardButton(text="➕ Add Banner", callback_data="add_tabchi_banner", style="success"),
         InlineKeyboardButton(text="➖ Remove Banner", callback_data="remove_tabchi_banner", style="danger")],
        [InlineKeyboardButton(text="🔙 Back", callback_data="back_from_change_tabchi_banner", style="primary")],
    ])

    try:
        if data != "cancel_add_tabchi_banner" or not is_admin(uid):
            return ConversationHandler.END
        await answer_query(query)
        banner_msg, final_entities = await build_banner_list_view(uid)
        await query.edit_message_text(
            text=banner_msg, entities=final_entities, reply_markup=admin_tabchi_banner_reply,
            parse_mode="HTML", disable_web_page_preview=True,
        )
        return ConversationHandler.END
    except Exception as E:
        await send_errors_to_owner(context, "cancel_add_tabchi_banner", E)
    return ConversationHandler.END

async def _display_remove_banner_page(update: Update, context: ContextTypes.DEFAULT_TYPE, page: int = 0):
    """Show one paginated page of banners with delete buttons (plain text + entities)."""
    query = update.callback_query
    uid = str(query.from_user.id)

    try:
        if not is_admin(uid):
            await answer_query(query, "⛔ You're not allowed to do this.", show_alert=True)
            return
        banners_dict = (await admins[uid].tabchi_data())["banner"]
        if not banners_dict:
            await edit_message_safe(
                query, "📭 Banner list is empty.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back", callback_data="back_from_remove_tabchi_banner", style="primary")]]),
            )
            return

        sorted_keys = sorted(banners_dict.keys(), key=int)
        total_pages = math.ceil(len(sorted_keys) / ITEMS_PER_PAGE)
        page = max(0, min(page, total_pages - 1))

        start_index = page * ITEMS_PER_PAGE
        end_index = start_index + ITEMS_PER_PAGE
        keys_for_page = sorted_keys[start_index:end_index]

        final_text = "🗑 Select the banner you want to delete:\n\n"
        final_entities = []
        delete_buttons = []
        row = []

        for key in keys_for_page:
            banner_data = banners_dict[key]
            original_text = banner_data.get("text", "")
            entities_from_db = banner_data.get("entities")

            base_offset_utf16 = len(final_text.encode("utf-16-le")) // 2
            prefix = f"#{key}:\n"
            final_text += prefix + original_text + "\n\n"

            if isinstance(entities_from_db, list):
                prefix_length_utf16 = len(prefix.encode("utf-16-le")) // 2
                for entity_dict in entities_from_db:
                    new_offset = base_offset_utf16 + prefix_length_utf16 + entity_dict["offset"]
                    shifted_dict = entity_dict.copy()
                    shifted_dict["offset"] = new_offset
                    final_entities.append(MessageEntity.de_json(shifted_dict, context.bot))

            row.append(InlineKeyboardButton(text=f"🗑 #{key}", callback_data=f"ask_delete_banner_{key}_{page}", style="danger"))
            if len(row) == 2:
                delete_buttons.append(row)
                row = []
        if row:
            delete_buttons.append(row)

        # One consistent navigation row: [<] [Page x/y] [>]
        nav_buttons_row = [InlineKeyboardButton(f"📄 Page {page + 1}/{total_pages}", callback_data="show_page")]
        if page > 0:
            nav_buttons_row.insert(0, InlineKeyboardButton("⬅️", callback_data=f"remove_banner_page_{page - 1}"))
        if page < total_pages - 1:
            nav_buttons_row.append(InlineKeyboardButton("➡️", callback_data=f"remove_banner_page_{page + 1}"))
        delete_buttons.append(nav_buttons_row)

        delete_buttons.append([InlineKeyboardButton("🔙 Back", callback_data="back_from_remove_tabchi_banner", style="primary")])

        await edit_message_safe(
            query, text=final_text, entities=final_entities, reply_markup=InlineKeyboardMarkup(delete_buttons),
            disable_web_page_preview=True,
        )
    except Exception as E:
        await send_errors_to_owner(context, "_display_remove_banner_page", E)

async def remove_banner_menu_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Route the remove-banner screens: list paging, confirmation, and deletion (F12)."""
    query = update.callback_query
    data = query.data
    uid = str(query.from_user.id)
    try:
        if not is_admin(uid):
            await answer_query(query, "⛔ You're not allowed to do this.", show_alert=True)
            return
        await answer_query(query)

        if data == "remove_tabchi_banner":
            await _display_remove_banner_page(update, context, page=0)
        elif data.startswith("remove_banner_page_"):
            page = int(data.split("_")[-1])
            await _display_remove_banner_page(update, context, page=page)
        elif data.startswith("ask_delete_banner_"):
            # callback shape: ask_delete_banner_<banner_id>_<page>
            parts = data.split("_")
            banner_id, page_str = parts[3], parts[4]
            confirm_markup = InlineKeyboardMarkup([
                [InlineKeyboardButton(text=f"🗑 Yes, delete banner #{banner_id}", callback_data=f"delete_banner_{banner_id}_{page_str}", style="danger")],
                [InlineKeyboardButton(text="🔙 Back", callback_data=f"remove_banner_page_{page_str}", style="primary")],
            ])
            await edit_message_safe(
                query,
                f"⚠️ <b>Delete banner #{html.escape(banner_id)}?</b>\n\nThis cannot be undone.",
                reply_markup=confirm_markup, parse_mode="HTML",
            )
        elif data.startswith("delete_banner_"):
            # callback shape: delete_banner_<banner_id>_<page>
            parts = data.split("_")
            banner_id, page_str = parts[2], parts[3]
            success = await db.remove_admin_tabchi_banner(admin_id=uid, banner_id=banner_id)
            if success:
                log.info("Admin %s deleted banner #%s", uid, banner_id)
                await _display_remove_banner_page(update, context, page=int(page_str))
            else:
                await answer_query(query, "⚠️ Error deleting banner (it may already be gone).", show_alert=True)
                await _display_remove_banner_page(update, context, page=int(page_str))
    except Exception as E:
        await send_errors_to_owner(context, "remove_banner_menu_handler", E)

async def forwarder_management_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Placeholder until the forwarder UI is implemented."""
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    data = query.data
    try:
        if data == "forwarder_management":
            if not is_admin(uid):
                await answer_query(query, "⛔ You're not allowed to do this.", show_alert=True)
                return
            await answer_query(query, "🚧 Coming soon...", show_alert=True)
    except Exception as E:
        await send_errors_to_admin(context, "forwarder_management_handler", E, admin_id=uid)

async def _display_group_page(update: Update, context: ContextTypes.DEFAULT_TYPE, page: int = 0):
    """Show one paginated page of the admin's groups with enable/disable toggles."""
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    if not is_admin(uid):
        return
    group_data = await admins[uid].group_data()
    all_groups = list(group_data.items())

    if not all_groups:
        await answer_query(query, "📭 You haven't joined any group yet.\nUse Refresh Groups first.", show_alert=True)
        return

    total_pages = math.ceil(len(all_groups) / ITEMS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start_index = page * ITEMS_PER_PAGE
    end_index = start_index + ITEMS_PER_PAGE
    groups_on_page = all_groups[start_index:end_index]
    group_data_msg = "👥 <b>Group Data</b>\n\n"
    admin_group_data_button = [[InlineKeyboardButton("🔄 Refresh Groups", callback_data="groups_management_refresh", style="primary")]]

    for gap_id, gap_info in groups_on_page:
        gap_title = str(gap_info["group_title"])
        status = gap_info["group_permission"]
        gap_status = "Enabled ✅" if status else "Disabled ❌"
        error_note = ""
        if gap_info.get("group_error", "NoErrorYet") != "NoErrorYet":
            error_note = " ⚠️"
        # Titles come from Telegram dialogs and can contain HTML characters: escape them (F6).
        safe_title = html.escape(gap_title[:GROUP_TITLE_MAX_LENGTH])
        group_data_msg += f"• {safe_title} (<code>{gap_id}</code>) — {gap_status}{error_note}\n"
        callback_for_toggle = f"toggle_status_{gap_id}_{page}"
        admin_group_data_button.append([InlineKeyboardButton(text=f"{gap_title[:12]} | {gap_status}{error_note}", callback_data=callback_for_toggle)])

    nav_buttons = []
    if page > 0:
        nav_buttons.append(InlineKeyboardButton("⬅️", callback_data=f"groups_page_{page - 1}"))
    if page < total_pages - 1:
        nav_buttons.append(InlineKeyboardButton("➡️", callback_data=f"groups_page_{page + 1}"))

    if total_pages > 1:
        admin_group_data_button.append([
            InlineKeyboardButton(f"📄 Page {page + 1} of {total_pages}", callback_data="show_page")
        ])
    if nav_buttons:
        admin_group_data_button.append(nav_buttons)

    admin_group_data_button.append([InlineKeyboardButton("🔙 Back", callback_data="back_from_groups_management", style="primary")])
    await edit_message_safe(query, group_data_msg, reply_markup=InlineKeyboardMarkup(admin_group_data_button), parse_mode="HTML")

async def groups_management_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Group management: sync the admin's dialog list, page it, and toggle sending.

    Refresh connects with the admin's stored Telethon session; if the session is
    no longer authorized the admin is told clearly instead of the flow blocking
    or crashing (F11). Refresh is rate-limited per admin (F24).
    """
    uid = str(update.callback_query.from_user.id)
    query = update.callback_query
    data = query.data

    try:
        if not is_admin(uid) and not data.startswith("show_page"):
            await answer_query(query, "⛔ You're not allowed to do this.", show_alert=True)
            return

        if data.startswith("show_page"):
            await answer_query(query, "ℹ️ This button only shows the current page.", show_alert=True)
            return

        if data == "groups_management" or data == "groups_management_refresh":
            await answer_query(query)
            await edit_message_safe(query, "⏳ <b>Fetching your groups, please wait...</b>", parse_mode="HTML")

            # Per-admin cooldown for the expensive dialog refresh (Rule 10/12).
            now = time.monotonic()
            last_refresh = context.bot_data.get(f"groups_refresh_at_{uid}")
            if last_refresh is not None and now - last_refresh < GROUP_REFRESH_COOLDOWN_SECONDS:
                remaining = int(GROUP_REFRESH_COOLDOWN_SECONDS - (now - last_refresh))
                await answer_query(query, f"⚠️ Please wait {remaining}s before refreshing again.", show_alert=True)
                await _display_group_page(update, context, page=0)
                return
            context.bot_data[f"groups_refresh_at_{uid}"] = now

            admin_view = admins[uid]
            admin_session = await admin_view.account_session()
            group_data = await admin_view.group_data()

            client = TelegramClient(session=StringSession(admin_session), api_id=config.API_ID, api_hash=config.API_HASH)
            await client.connect()
            if not await client.is_user_authorized():
                await client.disconnect()
                log.warning("Group refresh for admin %s: session not authorized", uid)
                await answer_query(query, "⚠️ Your Telegram session is no longer valid. Ask the owner to re-add your account.", show_alert=True)
                await edit_message_safe(query, "🏠 Returned to main menu:", reply_markup=main_menu_markup(uid))
                return

            dialogs = await client.get_dialogs()
            current_group_ids = set()
            groups = []

            for dialog in dialogs:
                entity = dialog.entity
                if isinstance(entity, (types.Chat, types.Channel)) and getattr(entity, "megagroup", True):
                    group_id = str(dialog.id)
                    current_group_ids.add(group_id)
                    title = entity.title or "NotTitle"
                    username = getattr(entity, "username", "NotUsername") or "NotUsername"
                    groups.append(entity)

                    if group_id not in group_data:
                        await db.add_admin_group(admin_id=uid, group_id=group_id, group_title=title, group_username=username)
                    elif group_data[group_id]["group_title"] != title:
                        await db.update_admin_group(admin_id=uid, group_id=group_id, new_group_title=title, new_group_username=username)

            await client.disconnect()
            log.info("Admin %s refreshed groups: found %d", uid, len(groups))

            for old_gap_id in list(group_data.keys()):
                if old_gap_id not in current_group_ids:
                    await db.remove_admin_group(uid, old_gap_id)

            if not groups:
                await query.delete_message()
                await context.bot.send_message(
                    chat_id=uid,
                    text="😕 You don't have any groups.\nPlease join a group and try again.\n🏠 Returned to main menu:",
                    reply_markup=main_menu_markup(uid),
                )
                return

            await _display_group_page(update, context, page=0)

        elif data.startswith("groups_page_"):
            page = int(data.split("_")[-1])
            await answer_query(query)
            await _display_group_page(update, context, page=page)

        elif data.startswith("toggle_status_"):
            _, _, group_id, page_str = data.split("_")
            page = int(page_str)
            group_data = await admins[uid].group_data()

            if group_id in group_data:
                await db.toggle_group_permission(uid, group_id)
                log.info("Admin %s toggled group %s permission", uid, group_id)
            await answer_query(query)
            await _display_group_page(update, context, page=page)
    except Exception as E:
        await send_errors_to_admin(context, "groups_management_handler", E, admin_id=uid)

def main():
    """Wire the application together and run it (entry point stays thin, Rule 8)."""
    log.info("Starting Tabchi bot...")

    async def _on_startup(app: Application) -> None:
        """Connect the database and rebuild the in-memory admin registry."""
        await db.connect()
        admin_ids = await db.get_all_admin_ids()
        for admin_id in admin_ids:
            admins[admin_id] = db.get_admin(admin_id)
        log.info("Registry loaded: %d admin(s) from database", len(admins))

    async def _on_shutdown(app: Application) -> None:
        """Close the database connection cleanly on shutdown (Rule 13)."""
        for task_key in [k for k in app.bot_data if k.startswith("tabchi_task_")]:
            task = app.bot_data.get(task_key)
            if task and not task.done():
                task.cancel()
        await db.close()

    # post_init/post_shutdown are builder hooks in current PTB versions; passing
    # them to run_polling() raises TypeError (see logs/logs.1796909280821.log).
    bot = (
        Application.builder()
        .token(token=config.BOT_TOKEN)
        .post_init(_on_startup)
        .post_shutdown(_on_shutdown)
        .build()
    )

    bot.add_handler(CommandHandler("start", start_handler))

    bot.add_handler(CallbackQueryHandler(manage_handler, pattern=r"^manage_.+"))
    bot.add_handler(CallbackQueryHandler(back_handler, pattern=r"^back_.+"))
    bot.add_handler(CallbackQueryHandler(remove_admin_list, pattern=r"^remove_admin$"))
    bot.add_handler(CallbackQueryHandler(ask_remove_admin_confirmation, pattern=r"^ask_remove_admin_.+"))
    bot.add_handler(CallbackQueryHandler(remove_admin, pattern=r"^remove_admin_.+"))
    bot.add_handler(CallbackQueryHandler(tabchi_management_handler, pattern=r"^tabchi_management$"))
    bot.add_handler(CallbackQueryHandler(_tabchi_sorted_by, pattern=r"^change_tabchi_sorted_by$"))
    bot.add_handler(CallbackQueryHandler(change_tabchi_status, pattern=r"^(start_tabchi|stop_tabchi)$"))
    bot.add_handler(CallbackQueryHandler(change_tabchi_sorted_by, pattern=r"^change_tabchi_sorted_.+"))
    bot.add_handler(CallbackQueryHandler(change_tabchi_timer, pattern=r"^(tabchi_plus_timer|tabchi_minus_timer)$"))
    bot.add_handler(CallbackQueryHandler(show_timer_handler, pattern=r"^show_timer$"))
    bot.add_handler(CallbackQueryHandler(change_tabchi_banner, pattern=r"^show_tabchi_banners$"))
    bot.add_handler(CallbackQueryHandler(remove_banner_menu_handler, pattern=r"^(remove_tabchi_banner|remove_banner_page_\d+|ask_delete_banner_.+|delete_banner_.+)"))
    bot.add_handler(CallbackQueryHandler(forwarder_management_handler, pattern=r"^forwarder_management$"))
    bot.add_handler(CallbackQueryHandler(groups_management_handler, pattern=r"^(groups_management|groups_management_refresh|groups_page_\d+|toggle_status_.+|show_page)$"))

    add_admin_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(get_new_admin_phone_number, pattern=r"^add_admin$")],
        states={
            GET_NEW_ADMIN_PHONE_NUMBER: [MessageHandler(filters.TEXT & ~filters.COMMAND & filters.UpdateType.MESSAGE, get_new_admin_code)],
            GET_NEW_ADMIN_CODE: [MessageHandler(filters.TEXT & ~filters.COMMAND & filters.UpdateType.MESSAGE, get_new_admin_password)],
            GET_NEW_ADMIN_PASSWORD: [MessageHandler(filters.TEXT & ~filters.COMMAND & filters.UpdateType.MESSAGE, add_new_admin)],
            ConversationHandler.TIMEOUT: [CallbackQueryHandler(get_new_admin_timeout, pattern=r".*")],
        },
        fallbacks=[CallbackQueryHandler(cancel_add_new_admin, pattern=r"^cancel_add_new_admin$")],
        conversation_timeout=ADD_ADMIN_TIMEOUT,
    )
    add_tabchi_banners_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(add_tabchi_banner, pattern=r"^add_tabchi_banner$")],
        states={
            GET_NEW_TABCHI_BANNER: [MessageHandler(filters.TEXT & ~filters.COMMAND & filters.UpdateType.MESSAGE, get_new_tabchi_banner)],
            ConversationHandler.TIMEOUT: [CallbackQueryHandler(get_new_tabchi_banner_timeout, pattern=r".*")],
        },
        fallbacks=[CallbackQueryHandler(cancel_add_tabchi_banner, pattern=r"^cancel_add_tabchi_banner$")],
        conversation_timeout=ADD_TABCHI_BANNER_TIMEOUT,
    )
    bot.add_handler(add_admin_conv)
    bot.add_handler(add_tabchi_banners_conv)

    # Global safety net so no exception escapes reporting (Rule 9 / F14).
    bot.add_error_handler(global_error_handler)

    async def _on_startup(app: Application) -> None:
        """Connect the database and rebuild the in-memory admin registry."""
        await db.connect()
        admin_ids = await db.get_all_admin_ids()
        for admin_id in admin_ids:
            admins[admin_id] = db.get_admin(admin_id)
        log.info("Registry loaded: %d admin(s) from database", len(admins))

    async def _on_shutdown(app: Application) -> None:
        """Close the database connection cleanly on shutdown (Rule 13)."""
        for task_key in [k for k in app.bot_data if k.startswith("tabchi_task_")]:
            task = app.bot_data.get(task_key)
            if task and not task.done():
                task.cancel()
        await db.close()

    log.info("Bot activated, starting polling...")
    bot.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
    log.info("Bot deactivated!")
