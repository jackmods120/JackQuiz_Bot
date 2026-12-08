import hmac
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

import redis.asyncio as redis_asyncio
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import (
    CallbackQuery,
    Chat,
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaSticker,
    InputPollOption,
    Message,
    PollAnswer,
    TelegramObject,
    Update,
)
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse

app = FastAPI(
    title="Telegram Quiz Bot",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
LETTERS = "ABCDEFGHIJKL"
PRIMARY = "primary"
SUCCESS = "success"
DANGER = "danger"


def setting(name: str) -> str:
    return os.getenv(name, "").strip()


def require_settings() -> tuple[str, int, str, str]:
    token = setting("BOT_TOKEN")
    owner = setting("OWNER_ID")
    secret = setting("WEBHOOK_SECRET")
    redis_url = setting("REDIS_URL")
    if not token or not owner.isdigit() or not secret or not redis_url:
        raise HTTPException(
            status_code=503,
            detail="BOT_TOKEN, OWNER_ID, WEBHOOK_SECRET and REDIS_URL must be set.",
        )
    return token, int(owner), secret, redis_url


def owner_id() -> int:
    return int(setting("OWNER_ID") or "0")


def redis_client():
    return redis_asyncio.from_url(setting("REDIS_URL"), decode_responses=True)


def chats_key() -> str:
    return f"quizbot:chats:{owner_id()}"


class OwnerOnly(BaseMiddleware):
    def __init__(self, owner: int) -> None:
        self.owner = owner

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is not None and user.id != self.owner:
            if isinstance(event, CallbackQuery):
                await event.answer("ئەم بۆتە تایبەتە بە خاوەنەکەی.", show_alert=True)
            elif isinstance(event, Message) and event.chat.type == ChatType.PRIVATE:
                await event.answer("ئەم بۆتە تایبەتە بە خاوەنەکەی.")
            return None
        return await handler(event, data)


class Form(StatesGroup):
    question = State()
    options = State()
    correct = State()
    option_media_choice = State()
    option_media_wait = State()
    explanation_choice = State()
    explanation = State()
    explanation_media_choice = State()
    explanation_photo = State()
    description_choice = State()
    description = State()
    media_choice = State()
    photo = State()
    sticker = State()
    settings = State()
    country_codes = State()
    target_choice = State()
    target = State()
    confirm = State()


router = Router()


def keyboard(rows: list[list[tuple]]) -> InlineKeyboardMarkup:
    """Rows contain (text, callback_data) or (text, callback_data, style)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=item[0],
                    callback_data=item[1],
                    style=item[2] if len(item) > 2 else None,
                )
                for item in row
            ]
            for row in rows
        ]
    )


def cancel_row() -> list[tuple]:
    return [("🗑 هەڵوەشێنەرەوە", "cancel", DANGER)]


def main_keyboard() -> InlineKeyboardMarkup:
    return keyboard(
        [
            [("🚀 کویزی نوێ دروست بکە", "new", SUCCESS)],
            [("📢 کەناڵ/گروپەکانم", "chats:list", PRIMARY)],
        ]
    )


def cancel_keyboard() -> InlineKeyboardMarkup:
    return keyboard([cancel_row()])


def clean_option(line: str) -> str:
    return re.sub(
        r"^\s*(?:[-•*]\s+|\d{1,2}[.)]\s+|[A-Za-z][.)]\s+)",
        "",
        line.strip(),
    ).strip()


def default_settings() -> dict[str, Any]:
    return {
        "show_usernames": True,
        "shuffle": False,
        "revoting": False,
        "multiple_answers": False,
        "hide_results": False,
        "members_only": False,
        "notify_answers": False,
        "silent": False,
        "protect": False,
        "open_period": 0,
        "country_codes": [],
    }


def media_name(choice: str | None) -> str:
    return {
        "image": "تەنها وێنە",
        "sticker": "تەنها ستیکەر",
        "both": "وێنە و ستیکەر",
        "none": "بێ وێنە و ستیکەر",
    }.get(choice or "none", "بێ وێنە و ستیکەر")


async def remove_chat(chat_id: int) -> None:
    client = redis_client()
    try:
        await client.hdel(chats_key(), str(chat_id))
    finally:
        await client.aclose()


async def maybe_register_chat(bot: Bot, chat: Chat) -> bool:
    """Remember a channel/group only when both the bot and owner are admins."""
    if chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL}:
        return False
    try:
        me = await bot.get_me()
        bot_member = await bot.get_chat_member(chat.id, me.id)
        owner_member = await bot.get_chat_member(chat.id, owner_id())
    except TelegramAPIError:
        return False

    if bot_member.status not in {"administrator", "creator"}:
        await remove_chat(chat.id)
        return False
    if owner_member.status not in {"administrator", "creator"}:
        await remove_chat(chat.id)
        return False

    can_post = True
    if chat.type == ChatType.CHANNEL:
        can_post = bool(getattr(bot_member, "can_post_messages", False))
    if not can_post:
        await remove_chat(chat.id)
        return False

    title = chat.title or (f"@{chat.username}" if chat.username else str(chat.id))
    record = {
        "id": chat.id,
        "title": title,
        "username": chat.username,
        "type": chat.type.value if hasattr(chat.type, "value") else str(chat.type),
        "updated": int(time.time()),
    }
    client = redis_client()
    try:
        await client.hset(chats_key(), str(chat.id), json.dumps(record, ensure_ascii=False))
    finally:
        await client.aclose()
    return True


async def list_registered_chats(bot: Bot) -> list[dict[str, Any]]:
    client = redis_client()
    try:
        raw = await client.hgetall(chats_key())
    finally:
        await client.aclose()

    chats: list[dict[str, Any]] = []
    for raw_id, raw_record in raw.items():
        try:
            record = json.loads(raw_record)
            chat = await bot.get_chat(int(raw_id))
        except (ValueError, json.JSONDecodeError, TelegramAPIError):
            try:
                await remove_chat(int(raw_id))
            except ValueError:
                pass
            continue
        if await maybe_register_chat(bot, chat):
            record["title"] = chat.title or record.get("title") or str(chat.id)
            record["username"] = chat.username
            record["type"] = chat.type.value if hasattr(chat.type, "value") else str(chat.type)
            record["id"] = chat.id
            chats.append(record)
    return sorted(chats, key=lambda item: str(item.get("title", "")).lower())


def chat_button_label(chat: dict[str, Any]) -> str:
    icon = "📢" if chat.get("type") == "channel" else "👥"
    title = str(chat.get("title") or chat.get("id"))
    username = chat.get("username")
    label = f"{icon} {title}"
    if username:
        label += f" (@{username})"
    return label[:64]


async def ask_option_media_start(message: Message, state: FSMContext) -> None:
    await state.set_state(Form.option_media_choice)
    await message.answer(
        "✨ بۆ هەر هەڵبژاردنێک بە جیا وێنە یان ستیکەر زیاد دەکەیت؟\n"
        "دەتوانیت بۆ هەندێکیان دابنێیت و هەندێکیش بەبێ میدیا بهێڵیتەوە.",
        reply_markup=keyboard(
            [
                [("🖼🏷 بەڵێ، دانە دانە", "optionmedia:start", SUCCESS)],
                [("➡️ نا، بەردەوام بە", "optionmedia:skip", PRIMARY)],
                cancel_row(),
            ]
        ),
    )


async def ask_option_media_item(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    options = data.get("options", [])
    index = int(data.get("option_media_index", 0))
    if index >= len(options):
        await ask_explanation(message, state)
        return
    await state.set_state(Form.option_media_choice)
    await message.answer(
        f"🎨 هەڵبژاردنی {LETTERS[index]}:\n{options[index]}\n\n"
        "بۆ ئەم هەڵبژاردنە چی دادەنێیت؟",
        reply_markup=keyboard(
            [
                [
                    ("🖼 وێنە", "optionmedia:photo", PRIMARY),
                    ("🏷 ستیکەر", "optionmedia:sticker", SUCCESS),
                ],
                [
                    ("➡️ بێ میدیا", "optionmedia:next", PRIMARY),
                    ("✅ هەمووی تەواوە", "optionmedia:finish", SUCCESS),
                ],
                cancel_row(),
            ]
        ),
    )


async def ask_explanation(message: Message, state: FSMContext) -> None:
    await state.set_state(Form.explanation_choice)
    await message.answer(
        "💡 ڕوونکردنەوە زیاد دەکەیت؟\n"
        "ڕوونکردنەوەکە دوای وەڵامدانی هەڵە یان داگرتنی نیشانەی گڵۆپەکە پیشان دەدرێت.",
        reply_markup=keyboard(
            [
                [("📝 ڕوونکردنەوە زیاد بکە", "explanation:add", SUCCESS)],
                [("➡️ بێ ڕوونکردنەوە", "explanation:skip", PRIMARY)],
                cancel_row(),
            ]
        ),
    )


async def ask_description(message: Message, state: FSMContext) -> None:
    await state.set_state(Form.description_choice)
    await message.answer(
        "✍️ دەقی سەرەوەی کویزەکە زیاد دەکەیت؟\n"
        "ئەم دەقە لە سەرەوەی کویزەکەدا دەردەکەوێت و دەتوانێت تا 1024 پیت بێت.",
        reply_markup=keyboard(
            [
                [("✨ دەق زیاد بکە", "description:add", SUCCESS)],
                [("➡️ بێ دەق", "description:skip", PRIMARY)],
                cancel_row(),
            ]
        ),
    )


async def ask_media(message: Message, state: FSMContext) -> None:
    await state.set_state(Form.media_choice)
    await message.answer(
        "ستیکەر و وێنە لە کویزەکەت دادەنێیت یاخود نا؟",
        reply_markup=keyboard(
            [
                [
                    ("🖼 تەنها وێنە", "media:image", PRIMARY),
                    ("🏷 تەنها ستیکەر", "media:sticker", SUCCESS),
                ],
                [
                    ("🖼🏷 وێنە و ستیکەر", "media:both", SUCCESS),
                    ("➡️ هیچیان", "media:none", PRIMARY),
                ],
                cancel_row(),
            ]
        ),
    )


def timer_label(seconds: int) -> str:
    return {
        0: "بێ کات",
        60: "1 خولەک",
        300: "5 خولەک",
        900: "15 خولەک",
        3600: "1 کاتژمێر",
        86400: "1 ڕۆژ",
        604800: "1 هەفتە",
    }.get(seconds, f"{seconds} چرکە")


def settings_keyboard(settings: dict[str, Any]) -> InlineKeyboardMarkup:
    def mark(key: str) -> str:
        return "✅" if settings.get(key) else "⬜"

    return keyboard(
        [
            [
                (f"{mark('show_usernames')} 👤 ناوی بەکارهێنەرەکان", "settings:toggle:show_usernames", PRIMARY),
                (f"{mark('shuffle')} 🔀 تێکەڵکردنی هەڵبژاردنەکان", "settings:toggle:shuffle", SUCCESS),
            ],
            [
                (f"{mark('revoting')} 🔁 گۆڕینی وەڵام", "settings:toggle:revoting", SUCCESS),
                (f"{mark('multiple_answers')} ☑️ چەند وەڵامێک", "settings:toggle:multiple_answers", PRIMARY),
            ],
            [
                (f"{mark('hide_results')} 🙈 شاردنەوەی ئەنجام", "settings:toggle:hide_results", PRIMARY),
                (f"{mark('members_only')} 👑 تەنها ئەندامە کۆنەکان", "settings:toggle:members_only", SUCCESS),
            ],
            [
                (f"{mark('notify_answers')} 🔔 ئاگادارم بکەرەوە", "settings:toggle:notify_answers", SUCCESS),
                (f"{mark('silent')} 🔕 بێ دەنگ", "settings:toggle:silent", PRIMARY),
            ],
            [
                (f"{mark('protect')} 🛡 پاراستنی ناوەڕۆک", "settings:toggle:protect", PRIMARY),
                (f"⏱ کات: {timer_label(int(settings.get('open_period', 0)))}", "settings:timer", SUCCESS),
            ],
            [("🌍 سنووردارکردن بە وڵات", "settings:country", PRIMARY)],
            [("🚀 بەردەوام بە", "settings:continue", SUCCESS)],
            cancel_row(),
        ]
    )


async def show_settings(message: Message, state: FSMContext, edit: bool = False) -> None:
    data = await state.get_data()
    settings = {**default_settings(), **data.get("settings", {})}
    await state.update_data(settings=settings)
    await state.set_state(Form.settings)
    text = (
        "⚙️ ڕێکخستنەکانی کویزەکە\n\n"
        "دوگمەکان دابگرە بۆ چالاککردن یان ناچالاککردن.\n"
        "👤 ناوی بەکارهێنەرەکان لە گروپدا دەردەکەون؛ کەناڵ لەوانەیە هەر بە نهێنی بیهێڵێتەوە."
    )
    if edit:
        try:
            await message.edit_text(text, reply_markup=settings_keyboard(settings))
            return
        except TelegramBadRequest:
            pass
    await message.answer(text, reply_markup=settings_keyboard(settings))


async def ask_target(message: Message, state: FSMContext, bot: Bot) -> None:
    await state.set_state(Form.target_choice)
    chats = await list_registered_chats(bot)
    rows: list[list[tuple]] = [[("💬 هەر لێرە بینێرە", "target:here", PRIMARY)]]
    for index, chat in enumerate(chats):
        style = SUCCESS if index % 2 == 0 else PRIMARY
        rows.append([(chat_button_label(chat), f"target:chat:{chat['id']}", style)])
    rows.append([("🔄 نوێکردنەوەی لیستەکە", "target:refresh", SUCCESS)])
    rows.append([("✍️ بە دەستی @username یان ID بنووسە", "target:other", PRIMARY)])
    rows.append(cancel_row())

    if chats:
        text = "🚀 کویزەکە بۆ کوێ بنێرم؟\nکەناڵ/گروپەکەت هەڵبژێرە:"
    else:
        text = (
            "🚀 کویزەکە بۆ کوێ بنێرم؟\n\n"
            "هێشتا هیچ کەناڵ/گروپێک لە لیستەکەدا نییە.\n"
            "بۆتەکە بکە بە ئەدمین و دەسەڵاتی پۆستکردنی پێ بدە؛ پاشان لە کەناڵەکە پۆستێک بکە "
            "یان لە گروپەکەدا /register بنێرە و لیستەکە نوێ بکەرەوە."
        )
    await message.answer(text, reply_markup=keyboard(rows))


def settings_summary(settings: dict[str, Any]) -> str:
    enabled = []
    labels = {
        "show_usernames": "ناوی بەکارهێنەرەکان",
        "shuffle": "تێکەڵکردن",
        "revoting": "گۆڕینی وەڵام",
        "multiple_answers": "چەند وەڵامێک",
        "hide_results": "شاردنەوەی ئەنجام",
        "members_only": "تەنها ئەندامە کۆنەکان",
        "notify_answers": "ئاگادارکردنەوە",
        "silent": "بێ دەنگ",
        "protect": "پاراستنی ناوەڕۆک",
    }
    for key, label in labels.items():
        if settings.get(key):
            enabled.append(label)
    if settings.get("open_period"):
        enabled.append(f"کات: {timer_label(int(settings['open_period']))}")
    if settings.get("country_codes"):
        enabled.append("وڵات: " + ", ".join(settings["country_codes"]))
    return "، ".join(enabled) if enabled else "ئاسایی"


async def show_preview(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.set_state(Form.confirm)
    correct_ids = set(data.get("correct_ids", []))
    option_media = data.get("option_media", [])
    lines = []
    for index, option in enumerate(data.get("options", [])):
        mark = " ✅" if index in correct_ids else ""
        media = option_media[index] if index < len(option_media) else None
        media_mark = ""
        if media:
            media_mark = " 🖼" if media.get("type") == "photo" else " 🏷"
        lines.append(f"{LETTERS[index]}. {option}{media_mark}{mark}")

    description = data.get("description")
    text = "👑 پێش ناردن سەیری بکە:\n\n"
    if description:
        text += f"دەقی سەرەوە:\n{description}\n\n"
    text += (
        f"پرسیار:\n{data.get('question', '')}\n\n"
        "هەڵبژاردنەکان:\n"
        + "\n".join(lines)
        + f"\n\nڕوونکردنەوە: {data.get('explanation') or 'نییە'}"
        + f"\nوێنەی ڕوونکردنەوە: {'هەیە 🖼' if data.get('explanation_photo_file_id') else 'نییە'}"
        + f"\nوێنە/ستیکەری گشتی: {media_name(data.get('media_choice'))}"
        + f"\nڕێکخستنەکان: {settings_summary(data.get('settings', {}))}"
        + f"\nشوێنی ناردن: {data.get('target_label', 'هەر لێرە')}"
    )
    await message.answer(
        text,
        reply_markup=keyboard(
            [
                [("🚀 کویزەکە بنێرە", "confirm:send", SUCCESS)],
                [("🔄 لە سەرەتاوە", "confirm:restart", PRIMARY)],
                cancel_row(),
            ]
        ),
    )


async def begin(message: Message, state: FSMContext) -> None:
    await state.clear()
    await state.update_data(
        correct_ids=[],
        option_media=[],
        option_media_index=0,
        explanation=None,
        explanation_photo_file_id=None,
        description=None,
        media_choice="none",
        photo_file_id=None,
        sticker_file_id=None,
        settings=default_settings(),
    )
    await state.set_state(Form.question)
    await message.answer(
        "✨ پرسیارەکەت بنووسە:\nدەتوانێت تا 300 پیت بێت.",
        reply_markup=cancel_keyboard(),
    )


@router.my_chat_member()
async def bot_membership_changed(event: ChatMemberUpdated, bot: Bot) -> None:
    if event.new_chat_member.status in {"administrator", "creator"}:
        await maybe_register_chat(bot, event.chat)
    else:
        await remove_chat(event.chat.id)


@router.channel_post()
async def channel_post_seen(message: Message, bot: Bot) -> None:
    await maybe_register_chat(bot, message.chat)


@router.message(Command("register"))
async def register_chat_command(message: Message, bot: Bot) -> None:
    if message.chat.type == ChatType.PRIVATE:
        await message.answer("ئەم فەرمانە لە گروپەکەدا بنێرە.", reply_markup=main_keyboard())
        return
    if await maybe_register_chat(bot, message.chat):
        await message.answer("✅ ئەم گروپە زیاد کرا بۆ لیستی کەناڵ/گروپەکانت.")
    else:
        await message.answer(
            "❌ زیاد نەکرا. دڵنیابە تۆ و بۆتەکە هەردووکتان ئەدمینن."
        )


@router.poll_answer()
async def poll_answer_received(answer: PollAnswer, bot: Bot) -> None:
    client = redis_client()
    try:
        raw = await client.get(f"quizbot:poll:{answer.poll_id}")
    finally:
        await client.aclose()
    if not raw:
        return
    try:
        meta = json.loads(raw)
    except json.JSONDecodeError:
        return

    if answer.user:
        name = answer.user.full_name
        if answer.user.username:
            name += f" (@{answer.user.username})"
    elif answer.voter_chat:
        name = answer.voter_chat.title or str(answer.voter_chat.id)
        if answer.voter_chat.username:
            name += f" (@{answer.voter_chat.username})"
    else:
        name = "بەکارهێنەرێکی نهێنی"

    options = meta.get("options", [])
    correct_ids = set(meta.get("correct_ids", []))
    chosen = []
    for index in answer.option_ids:
        if 0 <= index < len(options):
            mark = " ✅" if index in correct_ids else " ❌"
            chosen.append(f"{LETTERS[index]}. {options[index]}{mark}")
    if not chosen:
        chosen = ["وەڵامەکەی سڕییەوە"]
    try:
        await bot.send_message(
            owner_id(),
            f"🔔 وەڵامێکی نوێ\n\n👤 {name}\n❓ {meta.get('question', '')}\n"
            + "\n".join(chosen),
        )
    except TelegramAPIError:
        pass


@router.message(CommandStart())
@router.message(Command("newquiz"))
async def start(message: Message, state: FSMContext) -> None:
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("بۆ دروستکردنی کویز، لە چاتی تایبەتی بۆتەکەدا /start بنێرە.")
        return
    await state.clear()
    await message.answer(
        "👑 سڵاو شێرەکەم!\n"
        "من کویزی تیلیگرامت بۆ دروست دەکەم بە وێنە، ستیکەر و ڕێکخستنی تایبەتەوە. ✨\n"
        "دوگمەکە دابگرە و هەنگاو بە هەنگاو بەردەوام بە.",
        reply_markup=main_keyboard(),
    )


@router.message(Command("cancel"))
async def cancel_command(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("هەڵوەشێنرایەوە.", reply_markup=main_keyboard())


@router.callback_query(F.data == "cancel")
async def cancel_callback(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer("هەڵوەشێنرایەوە")
    if callback.message:
        await callback.message.answer("هەڵوەشێنرایەوە.", reply_markup=main_keyboard())


@router.callback_query(F.data == "new")
async def new_quiz(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer("لە چاتی تایبەتی بۆتەکەدا دروستی بکە.", show_alert=True)
        return
    await callback.answer()
    await begin(callback.message, state)


@router.callback_query(F.data == "chats:list")
async def chats_list(callback: CallbackQuery, bot: Bot) -> None:
    if not callback.message:
        return
    chats = await list_registered_chats(bot)
    await callback.answer()
    if chats:
        lines = ["📢 کەناڵ/گروپەکانت:\n"]
        lines.extend(chat_button_label(chat) for chat in chats)
        text = "\n".join(lines)
    else:
        text = (
            "هێشتا هیچ کەناڵ/گروپێک لە لیستەکەدا نییە.\n\n"
            "بۆتەکە بکە بە ئەدمین و دەسەڵاتی پۆستکردنی پێ بدە.\n"
            "پاشان لە کەناڵەکە پۆستێک بکە یان لە گروپەکەدا /register بنێرە."
        )
    await callback.message.answer(text, reply_markup=main_keyboard())


@router.message(StateFilter(Form.question), F.text)
async def receive_question(message: Message, state: FSMContext) -> None:
    question = (message.text or "").strip()
    if not question or len(question) > 300:
        await message.answer("پرسیارەکە دەبێت لە 1 تا 300 پیت بێت. دووبارە بینووسە:")
        return
    await state.update_data(question=question)
    await state.set_state(Form.options)
    await message.answer(
        "✨ تەنها هەڵبژاردنەکان بنێرە، هەر هەڵبژاردنێک لە دێڕێکدا.\n"
        "خۆم A و B و C و D و هتدت بۆ زیاد دەکەم. 👑\n\n"
        "دەتوانیت 2 تا 12 هەڵبژاردن بنووسیت.",
        reply_markup=cancel_keyboard(),
    )


@router.message(StateFilter(Form.question))
async def question_not_text(message: Message) -> None:
    await message.answer("تکایە پرسیارەکە بە دەق بنووسە:")


async def show_correct_choices(
    message: Message, state: FSMContext, edit: bool = False
) -> None:
    data = await state.get_data()
    options = data.get("options", [])
    correct_ids = set(data.get("correct_ids", []))
    rows = []
    for index, option in enumerate(options):
        mark = "✅ " if index in correct_ids else ""
        style = SUCCESS if index % 2 == 0 else PRIMARY
        text = f"{mark}{LETTERS[index]}. {option}"
        if len(text) > 58:
            text = text[:55] + "..."
        rows.append([(text, f"correct:toggle:{index}", style)])
    rows.append([("🚀 تەواوە، بەردەوام بە", "correct:done", SUCCESS)])
    rows.append(cancel_row())
    text = (
        "🎯 وەڵامە ڕاستەکان هەڵبژێرە.\n"
        "دەتوانیت یەک وەڵام یان چەند وەڵامێکی ڕاست دیاری بکەیت، پاشان «تەواوە» دابگرە."
    )
    if edit:
        try:
            await message.edit_text(text, reply_markup=keyboard(rows))
            return
        except TelegramBadRequest:
            pass
    await message.answer(text, reply_markup=keyboard(rows))


@router.message(StateFilter(Form.options), F.text)
async def receive_options(message: Message, state: FSMContext) -> None:
    options = [clean_option(line) for line in (message.text or "").splitlines()]
    options = [option for option in options if option]
    if not 2 <= len(options) <= 12:
        await message.answer("دەبێت 2 تا 12 هەڵبژاردن بنووسیت، هەر یەکێک لە دێڕێکدا:")
        return
    if any(len(option) > 97 for option in options):
        await message.answer(
            "هەر هەڵبژاردنێک دەبێت لە 97 پیت زیاتر نەبێت، چونکە خۆم A. و B.ی بۆ زیاد دەکەم."
        )
        return
    await state.update_data(
        options=options,
        correct_ids=[],
        option_media=[None] * len(options),
        option_media_index=0,
    )
    await state.set_state(Form.correct)
    await show_correct_choices(message, state)


@router.message(StateFilter(Form.options))
async def options_not_text(message: Message) -> None:
    await message.answer("تکایە هەڵبژاردنەکان بە دەق بنووسە، هەر یەکێک لە دێڕێکدا:")


@router.callback_query(StateFilter(Form.correct), F.data.startswith("correct:toggle:"))
async def toggle_correct(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or not callback.data:
        return
    try:
        index = int(callback.data.rsplit(":", 1)[1])
    except ValueError:
        await callback.answer("هەڵبژاردنەکە هەڵەیە.", show_alert=True)
        return
    data = await state.get_data()
    options = data.get("options", [])
    if not 0 <= index < len(options):
        await callback.answer("هەڵبژاردنەکە هەڵەیە.", show_alert=True)
        return
    correct_ids = set(data.get("correct_ids", []))
    if index in correct_ids:
        correct_ids.remove(index)
    else:
        correct_ids.add(index)
    await state.update_data(correct_ids=sorted(correct_ids))
    await callback.answer()
    await show_correct_choices(callback.message, state, edit=True)


@router.callback_query(StateFilter(Form.correct), F.data == "correct:done")
async def correct_done(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    data = await state.get_data()
    if not data.get("correct_ids"):
        await callback.answer("لانیکەم یەک وەڵامی ڕاست هەڵبژێرە.", show_alert=True)
        return
    settings = {**default_settings(), **data.get("settings", {})}
    if len(data["correct_ids"]) > 1:
        settings["multiple_answers"] = True
        await state.update_data(settings=settings)
    await callback.answer("وەڵامە ڕاستەکان دیاری کران ✅")
    await ask_option_media_start(callback.message, state)


@router.callback_query(StateFilter(Form.option_media_choice), F.data == "optionmedia:start")
async def option_media_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await callback.answer()
    await ask_option_media_item(callback.message, state)


@router.callback_query(StateFilter(Form.option_media_choice), F.data == "optionmedia:skip")
async def option_media_skip_all(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await callback.answer()
    await ask_explanation(callback.message, state)


@router.callback_query(
    StateFilter(Form.option_media_choice),
    F.data.in_({"optionmedia:photo", "optionmedia:sticker"}),
)
async def option_media_choose_type(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or not callback.data:
        return
    media_type = callback.data.rsplit(":", 1)[1]
    data = await state.get_data()
    index = int(data.get("option_media_index", 0))
    options = data.get("options", [])
    await state.update_data(option_media_pending_type=media_type)
    await state.set_state(Form.option_media_wait)
    await callback.answer()
    await callback.message.answer(
        f"{'🖼 وێنەکە' if media_type == 'photo' else '🏷 ستیکەرەکە'} "
        f"بۆ هەڵبژاردنی {LETTERS[index]} بنێرە:\n{options[index]}",
        reply_markup=cancel_keyboard(),
    )


@router.callback_query(StateFilter(Form.option_media_choice), F.data == "optionmedia:next")
async def option_media_next(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    data = await state.get_data()
    await state.update_data(option_media_index=int(data.get("option_media_index", 0)) + 1)
    await callback.answer()
    await ask_option_media_item(callback.message, state)


@router.callback_query(StateFilter(Form.option_media_choice), F.data == "optionmedia:finish")
async def option_media_finish(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await callback.answer()
    await ask_explanation(callback.message, state)


@router.message(StateFilter(Form.option_media_wait), F.photo | F.sticker)
async def receive_option_media(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    pending = data.get("option_media_pending_type")
    index = int(data.get("option_media_index", 0))
    option_media = list(data.get("option_media", []))
    while len(option_media) < len(data.get("options", [])):
        option_media.append(None)

    if pending == "photo" and message.photo:
        option_media[index] = {"type": "photo", "file_id": message.photo[-1].file_id}
    elif pending == "sticker" and message.sticker:
        option_media[index] = {"type": "sticker", "file_id": message.sticker.file_id}
    else:
        await message.answer(
            "تکایە هەمان جۆرە میدیایە بنێرە کە هەڵتبژاردووە:"
        )
        return

    await state.update_data(
        option_media=option_media,
        option_media_index=index + 1,
        option_media_pending_type=None,
    )
    await message.answer("وەرگیرا ✅")
    await ask_option_media_item(message, state)


@router.message(StateFilter(Form.option_media_wait))
async def option_media_missing(message: Message) -> None:
    await message.answer("تکایە وێنە یان ستیکەرەکە بنێرە:")


@router.callback_query(StateFilter(Form.explanation_choice), F.data == "explanation:add")
async def explanation_add(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await state.set_state(Form.explanation)
    await callback.answer()
    await callback.message.answer(
        "ڕوونکردنەوەکە بنووسە. دەبێت لە 200 پیت زیاتر نەبێت:",
        reply_markup=cancel_keyboard(),
    )


@router.callback_query(StateFilter(Form.explanation_choice), F.data == "explanation:skip")
async def explanation_skip(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await state.update_data(explanation=None, explanation_photo_file_id=None)
    await callback.answer()
    await ask_description(callback.message, state)


@router.message(StateFilter(Form.explanation), F.text)
async def receive_explanation(message: Message, state: FSMContext) -> None:
    explanation = (message.text or "").strip()
    if len(explanation) > 200 or explanation.count("\n") > 2:
        await message.answer(
            "ڕوونکردنەوەکە دەبێت لە 200 پیت زیاتر نەبێت و لە 2 دێڕی نوێ زیاتر نەبێت. دووبارە بینووسە:"
        )
        return
    await state.update_data(explanation=explanation or None)
    await state.set_state(Form.explanation_media_choice)
    await message.answer(
        "🖼 وێنە بۆ ڕوونکردنەوەکە زیاد دەکەیت؟",
        reply_markup=keyboard(
            [
                [("🖼 وێنە زیاد بکە", "explanationmedia:add", SUCCESS)],
                [("➡️ بێ وێنە", "explanationmedia:skip", PRIMARY)],
                cancel_row(),
            ]
        ),
    )


@router.message(StateFilter(Form.explanation))
async def explanation_not_text(message: Message) -> None:
    await message.answer("تکایە ڕوونکردنەوەکە بە دەق بنووسە:")


@router.callback_query(
    StateFilter(Form.explanation_media_choice), F.data == "explanationmedia:add"
)
async def explanation_media_add(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await state.set_state(Form.explanation_photo)
    await callback.answer()
    await callback.message.answer(
        "وێنەی ڕوونکردنەوەکە بنێرە. وەک وێنە بینێرە، نەک وەک فایل:",
        reply_markup=cancel_keyboard(),
    )


@router.callback_query(
    StateFilter(Form.explanation_media_choice), F.data == "explanationmedia:skip"
)
async def explanation_media_skip(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await state.update_data(explanation_photo_file_id=None)
    await callback.answer()
    await ask_description(callback.message, state)


@router.message(StateFilter(Form.explanation_photo), F.photo)
async def receive_explanation_photo(message: Message, state: FSMContext) -> None:
    if not message.photo:
        return
    await state.update_data(explanation_photo_file_id=message.photo[-1].file_id)
    await message.answer("وێنەی ڕوونکردنەوەکە وەرگیرا ✅")
    await ask_description(message, state)


@router.message(StateFilter(Form.explanation_photo))
async def explanation_photo_missing(message: Message) -> None:
    await message.answer("تکایە وێنەیەک بنێرە. وەک وێنە بینێرە، نەک وەک فایل:")


@router.callback_query(StateFilter(Form.description_choice), F.data == "description:add")
async def description_add(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await state.set_state(Form.description)
    await callback.answer()
    await callback.message.answer(
        "دەقی سەرەوەی کویزەکە بنووسە. دەتوانێت تا 1024 پیت بێت:",
        reply_markup=cancel_keyboard(),
    )


@router.callback_query(StateFilter(Form.description_choice), F.data == "description:skip")
async def description_skip(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await state.update_data(description=None)
    await callback.answer()
    await ask_media(callback.message, state)


@router.message(StateFilter(Form.description), F.text)
async def receive_description(message: Message, state: FSMContext) -> None:
    description = (message.text or "").strip()
    if len(description) > 1024:
        await message.answer("دەقەکە دەبێت لە 1024 پیت زیاتر نەبێت. دووبارە بینووسە:")
        return
    await state.update_data(description=description or None)
    await ask_media(message, state)


@router.message(StateFilter(Form.description))
async def description_not_text(message: Message) -> None:
    await message.answer("تکایە دەقەکە بە دەق بنووسە:")


@router.callback_query(StateFilter(Form.media_choice), F.data.startswith("media:"))
async def receive_media_choice(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or not callback.data:
        return
    choice = callback.data.split(":", 1)[1]
    if choice not in {"image", "sticker", "both", "none"}:
        await callback.answer("هەڵبژاردنەکە هەڵەیە.", show_alert=True)
        return
    await state.update_data(media_choice=choice, photo_file_id=None, sticker_file_id=None)
    await callback.answer()
    if choice in {"image", "both"}:
        await state.set_state(Form.photo)
        await callback.message.answer(
            "وێنەکە بنێرە. وەک وێنە بینێرە، نەک وەک فایل:",
            reply_markup=cancel_keyboard(),
        )
    elif choice == "sticker":
        await state.set_state(Form.sticker)
        await callback.message.answer("ستیکەرەکە بنێرە:", reply_markup=cancel_keyboard())
    else:
        await show_settings(callback.message, state)


@router.message(StateFilter(Form.photo), F.photo)
async def receive_photo(message: Message, state: FSMContext) -> None:
    if not message.photo:
        return
    await state.update_data(photo_file_id=message.photo[-1].file_id)
    if (await state.get_data()).get("media_choice") == "both":
        await state.set_state(Form.sticker)
        await message.answer(
            "وێنەکە وەرگیرا ✅\nئێستا ستیکەرەکە بنێرە:",
            reply_markup=cancel_keyboard(),
        )
    else:
        await message.answer("وێنەکە وەرگیرا ✅")
        await show_settings(message, state)


@router.message(StateFilter(Form.photo))
async def photo_missing(message: Message) -> None:
    await message.answer("تکایە وێنەیەک بنێرە. وەک وێنە بینێرە، نەک وەک فایل:")


@router.message(StateFilter(Form.sticker), F.sticker)
async def receive_sticker(message: Message, state: FSMContext) -> None:
    if not message.sticker:
        return
    await state.update_data(sticker_file_id=message.sticker.file_id)
    await message.answer("ستیکەرەکە وەرگیرا ✅")
    await show_settings(message, state)


@router.message(StateFilter(Form.sticker))
async def sticker_missing(message: Message) -> None:
    await message.answer("تکایە ستیکەرێک بنێرە:")


@router.callback_query(StateFilter(Form.settings), F.data.startswith("settings:toggle:"))
async def toggle_setting(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or not callback.data:
        return
    key = callback.data.rsplit(":", 1)[1]
    data = await state.get_data()
    settings = {**default_settings(), **data.get("settings", {})}
    if key not in settings or not isinstance(settings[key], bool):
        await callback.answer("ڕێکخستنەکە هەڵەیە.", show_alert=True)
        return
    settings[key] = not settings[key]
    if key == "multiple_answers" and not settings[key] and len(data.get("correct_ids", [])) > 1:
        settings[key] = True
        await callback.answer(
            "چەند وەڵامێکی ڕاستت هەڵبژاردووە، بۆیە ئەمە دەبێت چالاک بێت.",
            show_alert=True,
        )
        return
    await state.update_data(settings=settings)
    await callback.answer()
    await show_settings(callback.message, state, edit=True)


@router.callback_query(StateFilter(Form.settings), F.data == "settings:timer")
async def cycle_timer(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    choices = [0, 60, 300, 900, 3600, 86400, 604800]
    data = await state.get_data()
    settings = {**default_settings(), **data.get("settings", {})}
    current = int(settings.get("open_period", 0))
    settings["open_period"] = choices[(choices.index(current) + 1) % len(choices)] if current in choices else 0
    await state.update_data(settings=settings)
    await callback.answer(timer_label(settings["open_period"]))
    await show_settings(callback.message, state, edit=True)


@router.callback_query(StateFilter(Form.settings), F.data == "settings:country")
async def country_codes_start(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await state.set_state(Form.country_codes)
    await callback.answer()
    await callback.message.answer(
        "🌍 کۆدی وڵاتەکان بنووسە، وەک:\nIQ, TR, IR\n\n"
        "ئەمە تەنها بۆ کەناڵ کاردەکات. بۆ هەڵوەشاندنەوەی سنوورەکە «هەموو وڵاتەکان» دابگرە.",
        reply_markup=keyboard(
            [
                [("🌍 هەموو وڵاتەکان", "settings:country:all", SUCCESS)],
                cancel_row(),
            ]
        ),
    )


@router.callback_query(StateFilter(Form.country_codes), F.data == "settings:country:all")
async def country_codes_all(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    data = await state.get_data()
    settings = {**default_settings(), **data.get("settings", {}), "country_codes": []}
    await state.update_data(settings=settings)
    await callback.answer()
    await show_settings(callback.message, state)


@router.message(StateFilter(Form.country_codes), F.text)
async def receive_country_codes(message: Message, state: FSMContext) -> None:
    codes = [code.upper() for code in re.split(r"[\s,]+", (message.text or "").strip()) if code]
    if not codes or len(codes) > 12 or any(not re.fullmatch(r"[A-Z]{2}", code) for code in codes):
        await message.answer("کۆدەکان دەبێت دوو پیت بن، وەک IQ, TR. دووبارە بینووسە:")
        return
    data = await state.get_data()
    settings = {**default_settings(), **data.get("settings", {}), "country_codes": codes}
    await state.update_data(settings=settings)
    await show_settings(message, state)


@router.callback_query(StateFilter(Form.settings), F.data == "settings:continue")
async def settings_continue(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not callback.message:
        return
    await callback.answer()
    await ask_target(callback.message, state, bot)


@router.callback_query(StateFilter(Form.target_choice), F.data == "target:here")
async def target_here(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await state.update_data(target_chat_id=callback.message.chat.id, target_label="هەر لێرە")
    await callback.answer()
    await show_preview(callback.message, state)


@router.callback_query(StateFilter(Form.target_choice), F.data == "target:refresh")
async def target_refresh(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not callback.message:
        return
    await callback.answer("لیستەکە نوێ کرایەوە 🔄")
    await ask_target(callback.message, state, bot)


@router.callback_query(StateFilter(Form.target_choice), F.data.startswith("target:chat:"))
async def target_registered_chat(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not callback.message or not callback.data:
        return
    try:
        chat_id = int(callback.data.rsplit(":", 1)[1])
        chat = await bot.get_chat(chat_id)
    except (ValueError, TelegramAPIError):
        await callback.answer("ئەم کەناڵ/گروپە نەدۆزرایەوە.", show_alert=True)
        return
    if not await maybe_register_chat(bot, chat):
        await callback.answer(
            "بۆتەکە یان تۆ لەوێ ئەدمین نین، یان بۆتەکە دەسەڵاتی پۆستکردنی نییە.",
            show_alert=True,
        )
        return
    label = chat.title or (f"@{chat.username}" if chat.username else str(chat.id))
    if chat.username:
        label += f" (@{chat.username})"
    await state.update_data(target_chat_id=chat.id, target_label=label)
    await callback.answer()
    await show_preview(callback.message, state)


@router.callback_query(StateFilter(Form.target_choice), F.data == "target:other")
async def target_other(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await state.set_state(Form.target)
    await callback.answer()
    await callback.message.answer(
        "ناوی بەکارهێنەری کەناڵ/گروپەکە یان IDیەکەی بنووسە.\n\n"
        "نموونە: @channelname\nیان: -1001234567890\n\n"
        "بۆتەکە دەبێت لە کەناڵ/گروپەکەدا ئەدمین بێت و دەسەڵاتی پۆستکردنی هەبێت.",
        reply_markup=cancel_keyboard(),
    )


@router.message(StateFilter(Form.target), F.text)
async def receive_target(message: Message, state: FSMContext, bot: Bot) -> None:
    text = (message.text or "").strip()
    match = re.search(r"(?:https?://)?t\.me/([A-Za-z0-9_]{5,})", text)
    if match:
        target: int | str = f"@{match.group(1)}"
    elif re.fullmatch(r"@[A-Za-z0-9_]{5,}", text):
        target = text
    elif re.fullmatch(r"-?\d+", text):
        target = int(text)
    else:
        await message.answer("ئەمە ڕاست نییە. @username یان IDی کەناڵ/گروپەکە بنووسە:")
        return
    try:
        chat = await bot.get_chat(target)
    except TelegramAPIError:
        await message.answer("ئەم کەناڵ/گروپە نەدۆزرایەوە. دووبارە بینووسە:")
        return
    await maybe_register_chat(bot, chat)
    label = chat.title or (f"@{chat.username}" if chat.username else str(chat.id))
    if chat.username:
        label += f" (@{chat.username})"
    await state.update_data(target_chat_id=chat.id, target_label=label)
    await show_preview(message, state)


@router.message(StateFilter(Form.target))
async def target_not_text(message: Message) -> None:
    await message.answer("تکایە @username یان IDی کەناڵ/گروپەکە بە دەق بنووسە:")


async def publish(bot: Bot, data: dict[str, Any]) -> str | None:
    target = data["target_chat_id"]
    chat = await bot.get_chat(target)
    settings = {**default_settings(), **data.get("settings", {})}
    photo_id = data.get("photo_file_id")
    sticker_id = data.get("sticker_file_id")
    explanation_photo_id = data.get("explanation_photo_file_id")
    option_media = data.get("option_media", [])

    options: list[InputPollOption] = []
    for index, option in enumerate(data["options"]):
        media = option_media[index] if index < len(option_media) else None
        poll_media = None
        if media and media.get("type") == "photo":
            poll_media = InputMediaPhoto(media=media["file_id"])
        elif media and media.get("type") == "sticker":
            poll_media = InputMediaSticker(media=media["file_id"])
        options.append(
            InputPollOption(text=f"{LETTERS[index]}. {option}", media=poll_media)
        )

    is_channel = chat.type == ChatType.CHANNEL
    poll: dict[str, Any] = {
        "chat_id": target,
        "question": data["question"],
        "options": options,
        "type": "quiz",
        "correct_option_ids": sorted(int(item) for item in data["correct_ids"]),
        "explanation": data.get("explanation"),
        "explanation_media": (
            InputMediaPhoto(media=explanation_photo_id) if explanation_photo_id else None
        ),
        "description": data.get("description"),
        "media": InputMediaPhoto(media=photo_id) if photo_id else None,
        "is_anonymous": not bool(settings.get("show_usernames")),
        "allows_multiple_answers": bool(settings.get("multiple_answers")),
        "allows_revoting": bool(settings.get("revoting")),
        "shuffle_options": bool(settings.get("shuffle")),
        "allow_adding_options": False,
        "hide_results_until_closes": bool(settings.get("hide_results")),
        "members_only": bool(settings.get("members_only")) if is_channel else False,
        "country_codes": settings.get("country_codes", []) if is_channel else [],
        "open_period": int(settings.get("open_period", 0)) or None,
        "disable_notification": bool(settings.get("silent")),
        "protect_content": bool(settings.get("protect")),
    }

    if sticker_id:
        await bot.send_sticker(chat_id=target, sticker=sticker_id)

    note = None
    try:
        sent = await bot.send_poll(**poll)
    except TelegramBadRequest:
        # Channels may force anonymous voting or reject channel-only settings.
        fallback = dict(poll)
        fallback["is_anonymous"] = True
        fallback["members_only"] = False
        fallback["country_codes"] = []
        try:
            sent = await bot.send_poll(**fallback)
            if settings.get("show_usernames"):
                note = "کەناڵەکە ناوی بەکارهێنەرەکانی پیشان نەدا، بۆیە کویزەکە بە نهێنی نێردرا."
        except TelegramBadRequest:
            # Last safe fallback: keep the quiz itself and its option media.
            fallback.update(
                {
                    "description": None,
                    "media": None,
                    "explanation_media": None,
                    "hide_results_until_closes": False,
                    "open_period": None,
                    "disable_notification": False,
                    "protect_content": False,
                }
            )
            if photo_id:
                await bot.send_photo(chat_id=target, photo=photo_id)
            sent = await bot.send_poll(**fallback)
            note = "هەندێک ڕێکخستن لەو شوێنەدا قبوڵ نەکران، بەڵام کویزەکە نێردرا."

    if settings.get("notify_answers") and sent.poll:
        client = redis_client()
        try:
            await client.set(
                f"quizbot:poll:{sent.poll.id}",
                json.dumps(
                    {
                        "question": data["question"],
                        "options": data["options"],
                        "correct_ids": data["correct_ids"],
                    },
                    ensure_ascii=False,
                ),
                ex=60 * 60 * 24 * 30,
            )
        finally:
            await client.aclose()
    return note


@router.callback_query(StateFilter(Form.confirm), F.data == "confirm:restart")
async def restart(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message:
        return
    await callback.answer()
    await begin(callback.message, state)


@router.callback_query(StateFilter(Form.confirm), F.data == "confirm:send")
async def confirm_send(callback: CallbackQuery, state: FSMContext, bot: Bot) -> None:
    if not callback.message:
        return
    data = await state.get_data()
    if not {"question", "options", "correct_ids", "target_chat_id"}.issubset(data):
        await callback.answer("زانیارییەکان تەواو نین. لە سەرەتاوە دەست پێبکە.", show_alert=True)
        return
    await callback.answer("کویزەکە دەنێردرێت...")
    try:
        note = await publish(bot, data)
    except TelegramAPIError as exc:
        await callback.message.answer(
            "کویزەکە نەنێردرا ❌\n"
            "دڵنیابە بۆتەکە لە کەناڵ/گروپەکەدا ئەدمینە و دەسەڵاتی پۆستکردنی هەیە.\n\n"
            f"هەڵەکە: {exc}",
            reply_markup=keyboard(
                [
                    [("🚀 دووبارە هەوڵ بدە", "confirm:send", SUCCESS)],
                    [("🔄 لە سەرەتاوە", "confirm:restart", PRIMARY)],
                    cancel_row(),
                ]
            ),
        )
        return
    await state.clear()
    text = "👑 کویزەکە بە سەرکەوتوویی نێردرا ✅"
    if note:
        text += f"\n\n{note}"
    await callback.message.answer(text, reply_markup=main_keyboard())


@router.message()
async def fallback(message: Message) -> None:
    if message.chat.type == ChatType.PRIVATE:
        await message.answer(
            "بۆ دروستکردنی کویزی نوێ دوگمەکە دابگرە:",
            reply_markup=main_keyboard(),
        )


_dispatcher: Dispatcher | None = None
_dispatcher_key: tuple[int, str] | None = None


def get_dispatcher(owner: int, redis_url: str) -> Dispatcher:
    """Reuse one dispatcher in a warm serverless instance."""
    global _dispatcher, _dispatcher_key
    key = (owner, redis_url)
    if _dispatcher is None or _dispatcher_key != key:
        storage = RedisStorage.from_url(redis_url)
        dispatcher = Dispatcher(storage=storage)
        dispatcher.include_router(router)
        router.message.middleware(OwnerOnly(owner))
        router.callback_query.middleware(OwnerOnly(owner))
        _dispatcher = dispatcher
        _dispatcher_key = key
    return _dispatcher


@app.get("/")
async def health() -> dict[str, bool | str]:
    return {"ok": True, "service": "telegram-quiz-bot"}


@app.get("/api/setup")
async def setup_webhook(request: Request, key: str = Query(...)) -> JSONResponse:
    token, _owner, secret, _redis_url = require_settings()
    if not hmac.compare_digest(key, secret):
        raise HTTPException(status_code=403, detail="Wrong setup key.")

    production_host = setting("VERCEL_PROJECT_PRODUCTION_URL")
    if production_host:
        base_url = f"https://{production_host}".rstrip("/")
    else:
        base_url = str(request.base_url).rstrip("/")

    bot = Bot(token=token)
    try:
        await bot.set_webhook(
            url=f"{base_url}/api/webhook",
            secret_token=secret,
            allowed_updates=[
                "message",
                "callback_query",
                "channel_post",
                "my_chat_member",
                "poll_answer",
            ],
            drop_pending_updates=False,
        )
        me = await bot.get_me()
    finally:
        await bot.session.close()

    return JSONResponse(
        {
            "ok": True,
            "bot": f"@{me.username}",
            "webhook": f"{base_url}/api/webhook",
            "next": "Open the bot in Telegram and send /start.",
        }
    )


@app.post("/api/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> JSONResponse:
    token, owner, secret, redis_url = require_settings()
    if not x_telegram_bot_api_secret_token or not hmac.compare_digest(
        x_telegram_bot_api_secret_token, secret
    ):
        raise HTTPException(status_code=403, detail="Wrong webhook secret.")

    update = Update.model_validate(await request.json())
    bot = Bot(token=token)
    dispatcher = get_dispatcher(owner, redis_url)
    try:
        await dispatcher.feed_update(bot, update)
    finally:
        await bot.session.close()
    return JSONResponse({"ok": True})
