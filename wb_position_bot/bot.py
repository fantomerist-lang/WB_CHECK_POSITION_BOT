from __future__ import annotations

import asyncio
import hmac
import logging
import re
import secrets
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from datetime import datetime, time

from telegram import Update
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from .analytics import (
    PositionSeries,
    current_week_range,
    format_all_targets_summary,
    format_history_summary,
    load_position_history,
    owner_label_text,
    plural_ru,
    render_marketplace_report_pdf,
    render_position_chart,
    render_week_position_chart,
)
from .analyzer import analyze_target
from .clients import build_wb_client, build_ym_client, search_depth, uses_position_limit
from .config import Config, get_config
from .db import (
    active_authorized_users,
    active_targets,
    authorize_user,
    claim_unowned_targets,
    connect,
    consume_member_invite,
    create_member_invite,
    delete_setting,
    disable_targets_for_owner,
    duplicate_target_groups,
    get_authorized_user,
    get_target_by_id,
    get_setting,
    remove_user_target_access,
    revoke_user,
    save_position_check,
    set_target_active,
    set_setting,
    set_user_target_access,
    target_shared_with_others,
    targets_for_user,
    transfer_targets_between_owners,
    upsert_target,
    user_has_target_access,
    user_labels,
    user_names,
)
from .models import ProductTarget
from .report import format_analysis, format_full_report_messages
from .target_parser import parse_add_args
from .wildberries import WildberriesClient, WildberriesError
from .yandex_market import YandexMarketClient, YandexMarketError


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger(__name__)

# Telegram rejects messages over 4096 characters.
MESSAGE_LIMIT = 3900
SEND_ATTEMPTS = 4
BUSY_TEXT = "Другая проверка уже выполняется. Дождись её результата и повтори команду."


@dataclass(frozen=True)
class CheckFailure:
    target: ProductTarget
    reason: str


def db_path(context: ContextTypes.DEFAULT_TYPE) -> str:
    return context.application.bot_data["config"].database_path


def wb_client(context: ContextTypes.DEFAULT_TYPE) -> WildberriesClient:
    return build_wb_client(context.application.bot_data["config"])


def ym_client(context: ContextTypes.DEFAULT_TYPE) -> YandexMarketClient:
    return build_ym_client(context.application.bot_data["config"])


def client_for_target(context: ContextTypes.DEFAULT_TYPE, target: ProductTarget):
    return ym_client(context) if target.marketplace == "ym" else wb_client(context)


def max_pages_for_target(config: Config, target: ProductTarget) -> int:
    return config.ym_max_search_pages if target.marketplace == "ym" else config.wb_max_search_pages


def check_lock(context: ContextTypes.DEFAULT_TYPE) -> asyncio.Lock:
    lock = context.application.bot_data.get("marketplace_check_lock")
    if lock is None:
        lock = asyncio.Lock()
        context.application.bot_data["marketplace_check_lock"] = lock
    return lock


def analyze_target_bounded(
    target: ProductTarget,
    client,
    max_pages: int,
    timeout_seconds: float,
):
    start_operation = getattr(client, "start_operation", None)
    finish_operation = getattr(client, "finish_operation", None)
    if start_operation:
        start_operation(timeout_seconds)
    try:
        return analyze_target(target, client, max_pages)
    finally:
        if finish_operation:
            finish_operation()


def configured_admin_chat_id(context: ContextTypes.DEFAULT_TYPE) -> int | None:
    config: Config = context.application.bot_data["config"]
    if config.admin_chat_id:
        return config.admin_chat_id
    with closing(connect(config.database_path)) as conn:
        saved = get_setting(conn, "admin_chat_id")
    return int(saved) if saved else None


def is_admin_chat(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> bool:
    return configured_admin_chat_id(context) == int(chat_id)


def is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    chat = update.effective_chat
    return bool(chat and is_admin_chat(context, chat.id))


def is_authorized_chat(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> bool:
    if is_admin_chat(context, chat_id):
        return True
    with closing(connect(db_path(context))) as conn:
        return get_authorized_user(conn, chat_id) is not None


async def ensure_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if is_admin(update, context):
        return True
    if update.effective_message:
        await update.effective_message.reply_text("Нет доступа. Этот бот привязан к владельцу.")
    return False


async def ensure_access(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    chat = update.effective_chat
    if chat and is_authorized_chat(context, chat.id):
        return True
    if update.effective_message:
        await update.effective_message.reply_text("Нет доступа. Попроси владельца создать приглашение командой /invite.")
    return False


HELP_TEXT = """КАК РАБОТАЕТ БОТ

Каждая запись связывает площадку, карточку и поисковый запрос. Ежедневно бот вводит запрос в поиск, находит позицию карточки, сохраняет результат и присылает отчет. Ручные проверки нужны для теста; недельные общие графики строятся по автоматическим проверкам.

ДОБАВЛЕНИЕ ЗАПРОСА WILDBERRIES
/add АРТИКУЛ_КАРТОЧКИ | ПОИСКОВЫЙ_ЗАПРОС | НАЗВАНИЕ_МАГАЗИНА

• АРТИКУЛ_КАРТОЧКИ — номер карточки вашей фирмы на Wildberries.
• ПОИСКОВЫЙ_ЗАПРОС — фраза, которую покупатель вводит в поиск WB.
• НАЗВАНИЕ_МАГАЗИНА — ваш магазин или продавец на WB.

Бот введет указанный запрос в поиск Wildberries и покажет, на каком месте находится именно эта карточка.

Пример:
/add 399568521 | 1с бухгалтерия базовая | Кодерлайн

ДОБАВЛЕНИЕ ЗАПРОСА ЯНДЕКС МАРКЕТА
/addym ID_КАРТОЧКИ_ИЛИ_ССЫЛКА | ПОИСКОВЫЙ_ЗАПРОС | НАЗВАНИЕ_МАГАЗИНА

• ID_КАРТОЧКИ_ИЛИ_ССЫЛКА — номер или полная ссылка на карточку вашей фирмы в Яндекс Маркете.
• ПОИСКОВЫЙ_ЗАПРОС — фраза, которую покупатель вводит в поиск Яндекс Маркета.
• НАЗВАНИЕ_МАГАЗИНА — ваш магазин или продавец в Яндекс Маркете.

Бот введет запрос в поиск Яндекс Маркета и покажет позицию указанной карточки.

Пример:
/addym 4717385177 | 1с бухгалтерия базовая | Кодерлайн

Чтобы отслеживать одну карточку по нескольким поисковым фразам, добавь каждую фразу отдельной командой.

УПРАВЛЕНИЕ
/list — активные записи и их ID
/status — состояние базы и расписания
/disable ID — приостановить ежедневную проверку
/enable ID — возобновить проверку
/delete ID — убрать из отслеживания, сохранив историю

ПРОВЕРКИ
/check ID — проверить одну запись сейчас
/checkall — проверить все доступные активные записи
/runreport — прогнать полный автоотчет сейчас: с записью в графики и PDF (только владелец)

ГРАФИКИ
/week ID — неделя по одной записи
/weekwb — неделя по всем доступным запросам WB
/weekym — неделя по всем доступным запросам Яндекс Маркета
/stats — краткая статистика
/stats ID — одна запись за всё время
/statswb — все запросы WB за всё время
/statsym — все запросы Яндекс Маркета за всё время

ДОСТУП
/invite — создать бессрочное приглашение для нового пользователя (только владелец)
/users — показать подключенных пользователей (только владелец)
/userset CHAT_ID ID1 ID2 ... — назначить пользователю список ID запросов, диапазон 8-27, all или clear (только владелец)
/transferuser СТАРЫЙ_CHAT_ID НОВЫЙ_CHAT_ID — перенести все запросы пользователя (только владелец)
/removeuser CHAT_ID — закрыть доступ пользователя (только владелец)

/start — запустить бота
/help — снова показать эту инструкцию

ID записи берется из /list."""


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_access(update, context):
        return
    if update.effective_message:
        await update.effective_message.reply_text(HELP_TEXT)


def invite_code_matches(stored_code: str, supplied_code: str) -> bool:
    return bool(stored_code) and bool(supplied_code) and hmac.compare_digest(stored_code, supplied_code)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if not chat or not update.effective_message:
        return
    with closing(connect(db_path(context))) as conn:
        await _start_with_db(update, context, conn)


async def _start_with_db(update: Update, context: ContextTypes.DEFAULT_TYPE, conn) -> None:
    chat = update.effective_chat
    config: Config = context.application.bot_data["config"]
    saved = get_setting(conn, "admin_chat_id")
    args = context.args or []

    if saved or config.admin_chat_id:
        if not is_admin(update, context):
            if get_authorized_user(conn, chat.id):
                await update.effective_message.reply_text(f"Готов.\n\n{HELP_TEXT}")
                return
            supplied_code = args[0] if args else ""
            invite_claimed = bool(supplied_code) and consume_member_invite(conn, supplied_code, chat.id)
            legacy_code = get_setting(conn, "member_invite_code") or ""
            legacy_invite = invite_code_matches(legacy_code, supplied_code)
            if not invite_claimed and not legacy_invite:
                await update.effective_message.reply_text(
                    "Бот уже привязан к владельцу. Для доступа попроси у него команду приглашения."
                )
                return
            user = update.effective_user
            authorize_user(
                conn,
                chat.id,
                username=user.username if user else "",
                display_name=user.full_name if user else "",
            )
            if legacy_invite:
                delete_setting(conn, "member_invite_code")
                delete_setting(conn, "member_invite_expires")
            admin_id = configured_admin_chat_id(context)
            if admin_id:
                label = user.full_name if user else str(chat.id)
                await try_send_message(context, admin_id, f"Подключен пользователь: {label} (chat_id {chat.id}).")
            await update.effective_message.reply_text(f"Доступ открыт.\n\n{HELP_TEXT}")
            return
    elif config.setup_key and config.setup_key != "change-me" and (not args or args[0] != config.setup_key):
        await update.effective_message.reply_text("Для первого запуска напиши /start SETUP_KEY.")
        return
    else:
        set_setting(conn, "admin_chat_id", str(chat.id))

    claim_unowned_targets(conn, chat.id)

    await update.effective_message.reply_text(f"Готов.\n\n{HELP_TEXT}")


async def invite_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_admin(update, context):
        return
    code = secrets.token_urlsafe(6)
    with closing(connect(db_path(context))) as conn:
        create_member_invite(conn, code)
    await update.effective_message.reply_text(
        "Перешли новому пользователю эту команду:\n\n"
        f"/start {code}\n\n"
        "Код одноразовый и не имеет срока действия. Можно создать любое количество приглашений."
    )


async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_admin(update, context):
        return
    admin_id = configured_admin_chat_id(context)
    lines = [f"Владелец: chat_id {admin_id}"]
    with closing(connect(db_path(context))) as conn:
        users = active_authorized_users(conn)
        counts = {
            int(user["chat_id"]): len(targets_for_user(conn, int(user["chat_id"])))
            for user in users
        }
    if not users:
        lines.append("Подключенных пользователей нет")
    for user in users:
        member_id = int(user["chat_id"])
        label = str(user["display_name"] or user["username"] or "без имени")
        username = f"@{user['username']}" if user["username"] else "без username"
        lines.append(
            f"Пользователь: {label}, {username}, chat_id {member_id} | запросов: {counts.get(member_id, 0)}"
        )
    await safe_send_message(context, update.effective_chat.id, "\n".join(lines))


def parse_target_id_spec(raw_args: list[str], all_active_ids: list[int]) -> list[int]:
    """Parse /userset target ID specification: numbers, commas, ranges (8-27), all, or clear."""
    joined = " ".join(str(part or "") for part in raw_args).strip()
    if not joined:
        raise ValueError("Укажи ID запросов, диапазон (например 8-27), all или clear.")
    lowered = joined.casefold()
    if lowered in {"all", "все", "всё"}:
        return sorted({int(tid) for tid in all_active_ids})
    if lowered in {"clear", "none", "очистить", "-"}:
        return []

    tokens = [token for token in re.split(r"[\s,;]+", joined) if token]
    result: set[int] = set()
    for token in tokens:
        if "-" in token:
            parts = token.split("-")
            if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
                raise ValueError(f"Неверный диапазон ID: {token!r}. Пример: 8-27")
            start, end = int(parts[0]), int(parts[1])
            if start <= 0 or end < start:
                raise ValueError(f"Неверный диапазон ID: {token!r}. Начало должно быть меньше или равно концу.")
            if end - start > 500:
                raise ValueError(f"Слишком большой диапазон ID: {token!r}.")
            result.update(range(start, end + 1))
        elif token.isdigit() and int(token) > 0:
            result.add(int(token))
        else:
            raise ValueError(f"Неверный ID: {token!r}. Используй числа, диапазоны (8-27), all или clear.")
    return sorted(result)


async def userset_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_admin(update, context):
        return
    args = context.args or []
    if len(args) < 2:
        await update.effective_message.reply_text(
            "Формат: /userset CHAT_ID ID1 ID2 ...\n\n"
            "Примеры:\n"
            "• /userset 1277970485 8 12 16 28-32\n"
            "• /userset 1277970485 8-27\n"
            "• /userset 1277970485 all — назначить все активные запросы\n"
            "• /userset 1277970485 clear — убрать все запросы у пользователя\n\n"
            "CHAT_ID берётся из /users, ID запросов — из /list."
        )
        return
    try:
        member_id = int(args[0])
    except ValueError:
        await update.effective_message.reply_text("CHAT_ID должен быть числом. Узнать его можно через /users.")
        return

    admin_id = configured_admin_chat_id(context)
    if admin_id and member_id == admin_id:
        await update.effective_message.reply_text(
            "Владелец и так видит все активные запросы и получает общие отчёты.\n"
            "Чтобы забрать запросы пользователя себе, выполни /userset CHAT_ID clear — его запросы перейдут владельцу и останутся активными."
        )
        return

    with closing(connect(db_path(context))) as conn:
        user_row = get_authorized_user(conn, member_id)
        if not user_row:
            await update.effective_message.reply_text(
                "Пользователь не найден среди подключенных. Сначала отправь ему /invite и дождись /start КОД."
            )
            return

        all_targets = active_targets(conn, include_inactive=True)
        by_id = {target.id: target for target in all_targets if target.id is not None}
        active_ids = [target.id for target in all_targets if target.active and target.id is not None]

        try:
            wanted_ids = parse_target_id_spec(args[1:], active_ids)
        except ValueError as error:
            await update.effective_message.reply_text(str(error))
            return

        missing = [tid for tid in wanted_ids if tid not in by_id]
        if missing:
            missing_text = ", ".join(str(tid) for tid in missing[:20])
            await update.effective_message.reply_text(
                f"Не найдены ID в базе: {missing_text}. Проверь актуальные ID через /list."
            )
            return

        inactive = [tid for tid in wanted_ids if not by_id[tid].active]
        if inactive:
            inactive_text = ", ".join(str(tid) for tid in inactive[:20])
            await update.effective_message.reply_text(
                f"Эти ID сейчас выключены/удалены: {inactive_text}.\n"
                "Убери их из списка или сначала включи через /enable ID."
            )
            return

        assigned_ids = set_user_target_access(
            conn,
            member_id,
            wanted_ids,
            fallback_owner_chat_id=admin_id or update.effective_chat.id,
        )
        label = str(user_row["display_name"] or user_row["username"] or member_id)

    if not assigned_ids:
        await update.effective_message.reply_text(
            f"У пользователя {label} (chat_id {member_id}) очищен список отслеживаемых запросов.\n"
            "Все записи остались активными у владельца, история сохранена."
        )
        await try_send_message(
            context,
            member_id,
            "Владелец очистил ваш список отслеживаемых запросов.",
        )
        return

    wb_count = sum(1 for tid in assigned_ids if by_id[tid].marketplace == "wb")
    ym_count = sum(1 for tid in assigned_ids if by_id[tid].marketplace == "ym")
    ids_preview = ", ".join(str(tid) for tid in assigned_ids)
    await safe_send_message(
        context,
        update.effective_chat.id,
        f"Назначено пользователю {label} (chat_id {member_id}): {len(assigned_ids)} "
        f"{plural_ru(len(assigned_ids), 'запрос', 'запроса', 'запросов')} "
        f"(WB: {wb_count}, Яндекс Маркет: {ym_count}).\n"
        f"ID: {ids_preview}\n\n"
        "Дубли не создаются, история и графики уже доступны пользователю, а автоотчёты и PDF будут приходить по этому списку.",
    )
    await try_send_message(
        context,
        member_id,
        f"Владелец обновил ваш список отслеживаемых запросов ({len(assigned_ids)} шт.: WB {wb_count}, Яндекс Маркет {ym_count}).\n"
        "Они уже доступны в /list, /weekwb, /weekym и будут приходить в ежедневных автоотчётах.",
    )


async def remove_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_admin(update, context):
        return
    args = context.args or []
    if not args:
        await update.effective_message.reply_text("Формат: /removeuser CHAT_ID. Узнать ID можно через /users.")
        return
    try:
        chat_id = int(args[0])
    except ValueError:
        await update.effective_message.reply_text("CHAT_ID должен быть числом.")
        return
    with closing(connect(db_path(context))) as conn:
        revoked = revoke_user(conn, chat_id)
        if revoked:
            disable_targets_for_owner(conn, chat_id)
    if not revoked:
        await update.effective_message.reply_text("Активный пользователь с таким CHAT_ID не найден.")
        return
    await update.effective_message.reply_text(
        f"Доступ пользователя {chat_id} закрыт. Его личные запросы остановлены, общие запросы и история сохранены."
    )
    await try_send_message(context, chat_id, "Владелец закрыл доступ к боту.")


async def transfer_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_admin(update, context):
        return
    args = context.args or []
    if len(args) != 2:
        await update.effective_message.reply_text(
            "Формат: /transferuser СТАРЫЙ_CHAT_ID НОВЫЙ_CHAT_ID. ID есть в /users."
        )
        return
    try:
        source_chat_id, destination_chat_id = (int(value) for value in args)
    except ValueError:
        await update.effective_message.reply_text("Оба CHAT_ID должны быть числами.")
        return

    admin_id = configured_admin_chat_id(context)
    if source_chat_id == destination_chat_id:
        await update.effective_message.reply_text("Источник и получатель должны быть разными пользователями.")
        return
    if admin_id in {source_chat_id, destination_chat_id}:
        await update.effective_message.reply_text("Админские запросы этой командой не переносятся.")
        return

    with closing(connect(db_path(context))) as conn:
        if not get_authorized_user(conn, source_chat_id):
            await update.effective_message.reply_text("Исходный пользователь не найден среди подключенных.")
            return
        if not get_authorized_user(conn, destination_chat_id):
            await update.effective_message.reply_text(
                "Новый пользователь еще не подключен. Пусть сначала выполнит команду /start из приглашения."
            )
            return

        source_targets = active_targets(conn, include_inactive=True, owner_chat_id=source_chat_id)
        if not source_targets:
            await update.effective_message.reply_text("У исходного пользователя нет запросов для переноса.")
            return
        if active_targets(conn, include_inactive=True, owner_chat_id=destination_chat_id):
            await update.effective_message.reply_text(
                "У нового пользователя уже есть запросы. Перенос остановлен, чтобы не создать дубликаты."
            )
            return

        try:
            moved = transfer_targets_between_owners(conn, source_chat_id, destination_chat_id)
        except ValueError as error:
            await update.effective_message.reply_text(str(error))
            return

    active_count = sum(target.active for target in source_targets)
    await update.effective_message.reply_text(
        f"Перенесено запросов: {moved} (активных: {active_count}).\n"
        "История проверок и графики сохранены. Админские запросы не затронуты.\n"
        f"Чтобы закрыть старому пользователю доступ, отправь: /removeuser {source_chat_id}"
    )
    for user_chat_id, text in (
        (source_chat_id, "Владелец перенес ваши запросы другому пользователю. В этом чате они больше не доступны."),
        (destination_chat_id, "Владелец перенес вам запросы. Их история и будущие автоотчеты уже доступны."),
    ):
        await try_send_message(context, user_chat_id, text)


async def audit_member_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    message = update.effective_message
    if not chat or not message or is_admin_chat(context, chat.id):
        return
    user = update.effective_user
    with closing(connect(db_path(context))) as conn:
        if not get_authorized_user(conn, chat.id):
            return
        authorize_user(
            conn,
            chat.id,
            username=user.username if user else "",
            display_name=user.full_name if user else "",
        )
    admin_id = configured_admin_chat_id(context)
    if not admin_id:
        return
    label = user.full_name if user else str(chat.id)
    username = f" @{user.username}" if user and user.username else ""
    await try_send_message(
        context,
        admin_id,
        f"Команда пользователя {label}{username} (chat_id {chat.id}):\n{message.text or ''}",
    )


def visible_targets_for_chat(
    context: ContextTypes.DEFAULT_TYPE,
    conn,
    chat_id: int,
    include_inactive: bool = False,
) -> list[ProductTarget]:
    if is_admin_chat(context, chat_id):
        return active_targets(conn, include_inactive=include_inactive)
    return targets_for_user(conn, chat_id, include_inactive=include_inactive)


def can_access_target(context: ContextTypes.DEFAULT_TYPE, conn, chat_id: int, target: ProductTarget) -> bool:
    if is_admin_chat(context, chat_id):
        return True
    return user_has_target_access(conn, chat_id, target)


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_access(update, context):
        return
    config: Config = context.application.bot_data["config"]
    chat_id = update.effective_chat.id
    with closing(connect(config.database_path)) as conn:
        targets = visible_targets_for_chat(context, conn, chat_id, include_inactive=True)
        member_count = len(active_authorized_users(conn))
    active_count = len([target for target in targets if target.active])
    wb_count = len([target for target in targets if target.marketplace == "wb"])
    ym_count = len([target for target in targets if target.marketplace == "ym"])
    users_line = ""
    if is_admin_chat(context, chat_id):
        users_line = f"\nДопущенных пользователей: {1 + member_count}"
    await update.effective_message.reply_text(
        f"Карточек в базе: {len(targets)}\n"
        f"Wildberries: {wb_count}\n"
        f"Яндекс Маркет: {ym_count}\n"
        f"Активных: {active_count}\n"
        f"Автоотчеты: {', '.join(config.report_times)} каждые {config.report_interval_days} дн.\n"
        f"Лимит WB: {config.wb_max_search_pages} стр.\n"
        + (
            f"Лимит Яндекс: первые {config.ym_apify_max_items} позиций через Apify"
            if config.apify_api_token
            else f"Лимит Яндекс: {config.ym_max_search_pages} стр. напрямую"
        )
        + users_line
    )


async def add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_access(update, context):
        return
    try:
        target = parse_add_args(update.effective_message.text or "", marketplace="wb")
    except (TypeError, ValueError) as error:
        await update.effective_message.reply_text(str(error))
        return
    target = replace(target, owner_chat_id=update.effective_chat.id)
    with closing(connect(db_path(context))) as conn:
        saved = upsert_target(conn, target)
    await update.effective_message.reply_text(
        f"Сохранено: id={saved.id}, площадка={saved.marketplace_label()}, карточка={saved.product_id()}"
    )


async def add_yandex(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_access(update, context):
        return
    try:
        target = parse_add_args(update.effective_message.text or "", marketplace="ym")
    except (TypeError, ValueError) as error:
        await update.effective_message.reply_text(str(error))
        return
    target = replace(target, owner_chat_id=update.effective_chat.id)
    with closing(connect(db_path(context))) as conn:
        saved = upsert_target(conn, target)
    await update.effective_message.reply_text(
        f"Сохранено: id={saved.id}, площадка={saved.marketplace_label()}, карточка={saved.product_id()}"
    )


async def list_targets(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_access(update, context):
        return
    chat_id = update.effective_chat.id
    with closing(connect(db_path(context))) as conn:
        targets = visible_targets_for_chat(context, conn, chat_id)
    if not targets:
        await update.effective_message.reply_text("Активных карточек пока нет.")
        return
    await safe_send_message(
        context,
        chat_id,
        format_target_list(targets, is_admin_chat(context, chat_id), configured_admin_chat_id(context)),
    )


def format_target_list(targets: list[ProductTarget], for_admin: bool, admin_id: int | None) -> str:
    lines = []
    for target in targets:
        owner = ""
        if for_admin and target.owner_chat_id not in {0, admin_id}:
            owner = f" | пользователь {target.owner_chat_id}"
        lines.append(
            f"{target.id}: [{target.marketplace_label()}] {target.product_id() or '-'} | "
            f"{target.search_query}{owner}"
        )
    groups = duplicate_target_groups(targets)
    if groups:
        lines.append("\nВозможные дубли (та же карточка и тот же запрос):")
        for group in groups:
            ids = ", ".join(str(target.id) for target in group)
            owners = {target.owner_chat_id for target in group}
            lines.append(f"• ID {ids}" + (" — у разных пользователей" if len(owners) > 1 else ""))
        lines.append("Лишнюю запись можно убрать командой /delete ID, история сохранится.")
    return "\n".join(lines)


def target_by_number(
    context: ContextTypes.DEFAULT_TYPE,
    conn,
    chat_id: int,
    value: int,
) -> ProductTarget | None:
    targets = visible_targets_for_chat(context, conn, chat_id, include_inactive=True)
    for target in targets:
        if target.id == value:
            return target
    for target in targets:
        if target.nm_id == value or target.external_id == str(value):
            return target
    return None


async def set_active_command(update: Update, context: ContextTypes.DEFAULT_TYPE, active: bool) -> None:
    if not await ensure_access(update, context):
        return
    args = context.args or []
    command = "enable" if active else "disable"
    if not args:
        await update.effective_message.reply_text(f"Напиши /{command} nm_id или id из /list.")
        return
    try:
        value = int(args[0])
    except ValueError:
        await update.effective_message.reply_text("ID должен быть числом.")
        return

    chat_id = update.effective_chat.id
    with closing(connect(db_path(context))) as conn:
        target = target_by_number(context, conn, chat_id, value)
        if not target or not target.id:
            await update.effective_message.reply_text("Карточка не найдена в базе.")
            return
        if not is_admin_chat(context, chat_id) and target_shared_with_others(conn, target, chat_id):
            hint = (
                f" Чтобы убрать запрос только из своего списка, отправь /delete {target.id}."
                if not active
                else ""
            )
            await update.effective_message.reply_text(
                f"Запрос {target.id} общий с другими пользователями — включать и выключать его глобально может только владелец.{hint}"
            )
            return
        saved = set_target_active(conn, target.id, active)

    status = "включена" if active else "выключена"
    await update.effective_message.reply_text(f"Запись {saved.id if saved else target.id} {status}: {target.search_query}")


async def disable(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await set_active_command(update, context, active=False)


async def enable(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await set_active_command(update, context, active=True)


async def delete_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_access(update, context):
        return
    args = context.args or []
    if not args:
        await update.effective_message.reply_text("Напиши /delete ID из /list.")
        return
    try:
        target_id = int(args[0])
    except ValueError:
        await update.effective_message.reply_text("ID должен быть числом.")
        return

    chat_id = update.effective_chat.id
    admin_id = configured_admin_chat_id(context)
    unlinked_only = False
    with closing(connect(db_path(context))) as conn:
        target = get_target_by_id(conn, target_id)
        allowed = bool(target) and can_access_target(context, conn, chat_id, target)
        if allowed and target.active:
            if not is_admin_chat(context, chat_id) and target_shared_with_others(conn, target, chat_id):
                remove_user_target_access(conn, chat_id, target_id, fallback_owner_chat_id=admin_id or 0)
                unlinked_only = True
            else:
                set_target_active(conn, target_id, False)
    if not allowed:
        await update.effective_message.reply_text("Запрос с таким id не найден в базе.")
        return
    if unlinked_only:
        await update.effective_message.reply_text(
            f"Запрос убран из вашего списка: {target.search_query}\n"
            "У остальных пользователей отслеживание и история сохранены."
        )
        return
    if not target.active:
        await update.effective_message.reply_text(
            f"Запрос {target.id} уже удалён из отслеживания. Его история сохранена."
        )
        return

    await update.effective_message.reply_text(
        f"Запрос удалён из ежедневного отслеживания: {target.search_query}\n"
        "Собранная история сохранена и останется на недельных и общих графиках до даты удаления."
    )


async def check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_access(update, context):
        return
    args = context.args or []
    if not args:
        await update.effective_message.reply_text("Напиши /check nm_id или id из /list.")
        return
    try:
        value = int(args[0])
    except ValueError:
        await update.effective_message.reply_text("ID должен быть числом.")
        return
    with closing(connect(db_path(context))) as conn:
        target = target_by_number(context, conn, update.effective_chat.id, value)
    if not target:
        await update.effective_message.reply_text("Карточка не найдена в базе.")
        return
    lock = check_lock(context)
    if lock.locked():
        await update.effective_message.reply_text(BUSY_TEXT)
        return
    config: Config = context.application.bot_data["config"]
    async with lock:
        await update.effective_message.reply_text(f"Проверяю выдачу {target.marketplace_label()}...")
        try:
            analysis = await asyncio.to_thread(
                analyze_target_bounded,
                target,
                client_for_target(context, target),
                max_pages_for_target(config, target),
                config.ym_check_timeout if target.marketplace == "ym" else 0,
            )
        except (WildberriesError, YandexMarketError) as error:
            await update.effective_message.reply_text(f"Ошибка {target.marketplace_label()}: {error}")
            return
        except Exception:
            log.exception("Unexpected marketplace check error for target id=%s", target.id)
            await update.effective_message.reply_text(
                f"Ошибка {target.marketplace_label()}: проверка аварийно остановлена. Попробуй ещё раз позже."
            )
            return
        with closing(connect(db_path(context))) as conn:
            save_position_check(conn, analysis, check_source="manual")
        report = format_analysis(analysis)
        await safe_send_message(context, update.effective_chat.id, report)
        if not is_admin_chat(context, update.effective_chat.id):
            user = update.effective_user
            label = user.full_name if user else str(update.effective_chat.id)
            admin_id = configured_admin_chat_id(context)
            if admin_id:
                await try_send_message(
                    context,
                    admin_id,
                    f"Ручная проверка пользователя {label} (chat_id {update.effective_chat.id}):\n\n{report}",
                )


async def checkall(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_access(update, context):
        return
    await run_checks_for_chat(context, update.effective_chat.id)


def chart_path(context: ContextTypes.DEFAULT_TYPE, prefix: str, target: ProductTarget, suffix: str) -> Path:
    database_path = Path(db_path(context))
    reports_dir = database_path.parent / "reports"
    raw_id = f"{target.marketplace}-{target.product_id() or target.sku or 'target'}-id{target.id or 0}"
    safe_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in raw_id)
    return reports_dir / f"{prefix}-{safe_id}-{suffix}.png"


def marketplace_report_path(
    context: ContextTypes.DEFAULT_TYPE,
    prefix: str,
    marketplace: str,
    chat_id: int,
    suffix: str,
) -> Path:
    database_path = Path(db_path(context))
    reports_dir = database_path.parent / "reports"
    return reports_dir / f"{prefix}-{marketplace}-chat{chat_id}-{suffix}.pdf"


def marketplace_series(
    conn,
    targets: list[ProductTarget],
    config: Config,
    marketplace: str,
    start=None,
    end=None,
    owners: dict[int, str] | None = None,
) -> list[PositionSeries]:
    result: list[PositionSeries] = []
    for target in targets:
        if target.marketplace != marketplace:
            continue
        points = load_position_history(
            conn,
            target,
            config.timezone,
            start=start,
            end=end,
            check_source="auto",
        )
        owner_label = (owners or {}).get(target.owner_chat_id, "")
        result.append(PositionSeries(target=target, points=points, owner_label=owner_label))
    return result


def admin_owner_labels(conn, targets: list[ProductTarget], admin_id: int) -> dict[int, str]:
    names = user_names(conn)
    return {
        target.owner_chat_id: (
            "админ"
            if target.owner_chat_id in {0, admin_id}
            else owner_label_text(*names.get(target.owner_chat_id, ("", "")), target.owner_chat_id)
        )
        for target in targets
    }


async def send_marketplace_overview(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    marketplace: str,
    all_time: bool = False,
    notify_if_empty: bool = True,
) -> bool:
    config: Config = context.application.bot_data["config"]
    marketplace_label = "Яндекс Маркет" if marketplace == "ym" else "Wildberries"
    if all_time:
        week_range = None
        output = marketplace_report_path(context, "stats", marketplace, chat_id, "all-time-report")
        period_title = "Статистика за все время"
        suffix = "за все время"
    else:
        week_range = current_week_range(config.timezone)
        output = marketplace_report_path(context, "week", marketplace, chat_id, f"{week_range.key}-report")
        period_title = f"Неделя {week_range.label()}"
        suffix = "за текущую неделю"

    with closing(connect(config.database_path)) as conn:
        targets = visible_targets_for_chat(context, conn, chat_id, include_inactive=True)
        marketplace_targets = [target for target in targets if target.marketplace == marketplace]
        owners = (
            admin_owner_labels(conn, marketplace_targets, chat_id)
            if is_admin_chat(context, chat_id)
            else None
        )
        series = marketplace_series(
            conn,
            marketplace_targets,
            config,
            marketplace,
            start=week_range.start if week_range else None,
            end=week_range.end if week_range else None,
            owners=owners,
        )
    if not marketplace_targets:
        if notify_if_empty:
            await safe_send_message(context, chat_id, f"Нет активных запросов для {marketplace_label}.")
        return False

    series = [item for item in series if item.target.active or item.points]
    if not series:
        if notify_if_empty:
            await safe_send_message(context, chat_id, f"Пока нет сохранённых проверок для {marketplace_label}.")
        return False

    try:
        render_marketplace_report_pdf(
            series,
            output,
            marketplace=marketplace,
            period_title=period_title,
            max_search_pages=search_depth(config, marketplace),
            week_range=week_range,
            is_position_limit=uses_position_limit(config, marketplace),
        )
    except RuntimeError as error:
        await safe_send_message(context, chat_id, f"Не удалось построить график {marketplace_label}: {error}")
        return False

    await safe_send_document(
        context,
        chat_id,
        output,
        caption=f"{marketplace_label}: PDF-отчет по запросам {suffix}",
    )
    return True


async def target_from_first_arg(update: Update, context: ContextTypes.DEFAULT_TYPE, command: str) -> ProductTarget | None:
    args = context.args or []
    if not args:
        await update.effective_message.reply_text(f"Напиши /{command} nm_id или id из /list.")
        return None
    try:
        value = int(args[0])
    except ValueError:
        await update.effective_message.reply_text("ID должен быть числом.")
        return None
    with closing(connect(db_path(context))) as conn:
        target = target_by_number(context, conn, update.effective_chat.id, value)
    if not target:
        await update.effective_message.reply_text("Карточка не найдена в базе.")
        return None
    return target


async def week(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_access(update, context):
        return
    target = await target_from_first_arg(update, context, "week")
    if not target:
        return

    config: Config = context.application.bot_data["config"]
    week_range = current_week_range(config.timezone)
    with closing(connect(config.database_path)) as conn:
        points = load_position_history(
            conn,
            target,
            config.timezone,
            start=week_range.start,
            end=week_range.end,
            check_source="auto",
        )
    output = chart_path(context, "week", target, week_range.key)
    try:
        render_week_position_chart(
            target,
            points,
            output,
            week_range,
            max_search_pages=search_depth(config, target.marketplace),
            is_position_limit=uses_position_limit(config, target.marketplace),
        )
    except RuntimeError as error:
        await update.effective_message.reply_text(f"Не удалось построить график: {error}")
        return
    await safe_send_message(
        context,
        update.effective_chat.id,
        format_history_summary(target, points, f"Текущая неделя {week_range.label()} (только автоотчеты)"),
    )
    await safe_send_photo(context, update.effective_chat.id, output, caption="График текущей недели")


async def week_wb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_access(update, context):
        return
    await send_marketplace_overview(context, update.effective_chat.id, "wb")


async def week_yandex(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_access(update, context):
        return
    await send_marketplace_overview(context, update.effective_chat.id, "ym")


async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_access(update, context):
        return
    config: Config = context.application.bot_data["config"]

    if not context.args:
        with closing(connect(config.database_path)) as conn:
            targets = visible_targets_for_chat(
                context,
                conn,
                update.effective_chat.id,
                include_inactive=True,
            )
            summary = format_all_targets_summary(conn, targets, config.timezone)
        await safe_send_message(context, update.effective_chat.id, summary)
        return

    target = await target_from_first_arg(update, context, "stats")
    if not target:
        return

    with closing(connect(config.database_path)) as conn:
        points = load_position_history(conn, target, config.timezone)
    output = chart_path(context, "stats", target, "all-time")
    try:
        render_position_chart(
            target,
            points,
            output,
            title=f"{target.marketplace_label()}: позиции за все время",
            subtitle=f"{target.search_query} | {target.label()}",
        )
    except RuntimeError as error:
        await update.effective_message.reply_text(f"Не удалось построить график: {error}")
        return
    await safe_send_message(
        context,
        update.effective_chat.id,
        format_history_summary(target, points, "Статистика за все время"),
    )
    await safe_send_photo(context, update.effective_chat.id, output, caption="График за все время")


async def stats_wb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_access(update, context):
        return
    await send_marketplace_overview(context, update.effective_chat.id, "wb", all_time=True)


async def stats_yandex(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_access(update, context):
        return
    await send_marketplace_overview(context, update.effective_chat.id, "ym", all_time=True)


def should_run_auto_report(conn, config: Config) -> bool:
    """Read-only: the date is recorded by mark_auto_report_run once a run starts."""
    if config.report_interval_days <= 1:
        return True
    last = get_setting(conn, "last_auto_report_date")
    if not last:
        return True
    try:
        last_date = datetime.fromisoformat(last).date()
    except ValueError:
        return True
    return (datetime.now(config.timezone).date() - last_date).days >= config.report_interval_days


def mark_auto_report_run(conn, config: Config) -> None:
    set_setting(conn, "last_auto_report_date", datetime.now(config.timezone).date().isoformat())


async def check_targets(
    context: ContextTypes.DEFAULT_TYPE,
    conn,
    targets: list[ProductTarget],
    check_source: str,
) -> tuple[list, list[CheckFailure]]:
    """Check targets one by one; one client per marketplace shares its search cache."""
    config: Config = context.application.bot_data["config"]
    clients = {"wb": wb_client(context), "ym": ym_client(context)}
    analyses = []
    failures: list[CheckFailure] = []
    for target in targets:
        try:
            analysis = await asyncio.to_thread(
                analyze_target_bounded,
                target,
                clients[target.marketplace],
                max_pages_for_target(config, target),
                config.ym_check_timeout if target.marketplace == "ym" else 0,
            )
        except (WildberriesError, YandexMarketError) as error:
            log.warning("Check failed for target id=%s: %s", target.id, error)
            failures.append(CheckFailure(target, str(error)))
            continue
        except Exception:
            log.exception("Unexpected marketplace check error for target id=%s", target.id)
            failures.append(CheckFailure(target, "проверка аварийно остановлена"))
            continue
        save_position_check(conn, analysis, check_source=check_source)
        analyses.append(analysis)
        if analysis.incomplete:
            failures.append(CheckFailure(target, "выдача проверена не полностью, позиция не сохранена"))
    return analyses, failures


def format_check_failures(failures: list[CheckFailure]) -> str:
    count = len(failures)
    lines = [f"Не удалось определить позицию: {count} {plural_ru(count, 'запрос', 'запроса', 'запросов')}"]
    grouped: dict[tuple[str, str], list[ProductTarget]] = {}
    for failure in failures:
        key = (failure.target.marketplace_label(), failure.reason)
        grouped.setdefault(key, []).append(failure.target)
    for (marketplace_label, reason), targets in grouped.items():
        lines.append(f"\n{marketplace_label}: {reason}")
        lines.extend(f"• ID {target.id}: {target.search_query}" for target in targets)
    return "\n".join(lines)


async def run_checks_for_chat(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    lock = check_lock(context)
    if lock.locked():
        await safe_send_message(context, chat_id, BUSY_TEXT)
        return
    async with lock:
        await run_checks_for_chat_unlocked(context, chat_id)


async def run_checks_for_chat_unlocked(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    with closing(connect(db_path(context))) as conn:
        targets = visible_targets_for_chat(context, conn, chat_id)
        if not targets:
            await safe_send_message(context, chat_id, "Нет активных карточек для проверки.")
            return
        analyses, failures = await check_targets(context, conn, targets, check_source="manual")
        user_name = user_labels(conn).get(chat_id, str(chat_id))

    messages = format_full_report_messages(analyses)
    if failures:
        messages.append(format_check_failures(failures))
    for message in messages:
        await safe_send_message(context, chat_id, message)

    admin_id = configured_admin_chat_id(context)
    if admin_id and not is_admin_chat(context, chat_id):
        header = f"Ручной общий отчет пользователя {user_name} (chat_id {chat_id}):"
        for message in [header, *messages]:
            await try_send_message(context, admin_id, message)


async def run_auto_report(context: ContextTypes.DEFAULT_TYPE, admin_id: int) -> None:
    """The full daily cycle. The caller holds the check lock.

    Every send is isolated: a user who blocked the bot must not stop the others.
    """
    with closing(connect(db_path(context))) as conn:
        targets = active_targets(conn)
        if not targets:
            await try_send_message(context, admin_id, "Нет активных карточек для автоматической проверки.")
            return
        analyses, failures = await check_targets(context, conn, targets, check_source="auto")
        users = [user for user in active_authorized_users(conn) if int(user["chat_id"]) != admin_id]
        member_target_ids: dict[int, set[int]] = {
            int(user["chat_id"]): {
                target.id for target in targets_for_user(conn, int(user["chat_id"])) if target.id is not None
            }
            for user in users
        }

    sent_to_admin: set[int] = set()
    admin_own_analyses = [
        analysis for analysis in analyses if (analysis.target.owner_chat_id or admin_id) == admin_id
    ]
    for message in format_full_report_messages(admin_own_analyses):
        await try_send_message(context, admin_id, message)
    sent_to_admin.update(analysis.target.id for analysis in admin_own_analyses if analysis.target.id is not None)

    for user in users:
        member_id = int(user["chat_id"])
        allowed_ids = member_target_ids.get(member_id, set())
        member_analyses = [analysis for analysis in analyses if analysis.target.id in allowed_ids]
        member_messages = format_full_report_messages(member_analyses)
        for message in member_messages:
            await try_send_message(context, member_id, message)

        admin_new_analyses = [
            analysis
            for analysis in member_analyses
            if analysis.target.id is not None and analysis.target.id not in sent_to_admin
        ]
        if admin_new_analyses:
            label = str(user["display_name"] or user["username"] or member_id)
            await try_send_message(context, admin_id, f"Автоотчет пользователя {label} (chat_id {member_id}):")
            for message in format_full_report_messages(admin_new_analyses):
                await try_send_message(context, admin_id, message)
            sent_to_admin.update(analysis.target.id for analysis in admin_new_analyses if analysis.target.id is not None)

    remaining_for_admin = [
        analysis for analysis in analyses if analysis.target.id is not None and analysis.target.id not in sent_to_admin
    ]
    for message in format_full_report_messages(remaining_for_admin):
        await try_send_message(context, admin_id, message)

    if failures:
        await try_send_message(context, admin_id, format_check_failures(failures))
    for user in users:
        member_id = int(user["chat_id"])
        allowed_ids = member_target_ids.get(member_id, set())
        own = [failure for failure in failures if failure.target.id in allowed_ids]
        if own:
            await try_send_message(context, member_id, format_check_failures(own))

    await try_send_overviews(context, admin_id)
    for user in users:
        member_id = int(user["chat_id"])
        allowed_ids = member_target_ids.get(member_id, set())
        if any(analysis.target.id in allowed_ids for analysis in analyses):
            await try_send_overviews(context, member_id)


async def try_send_overviews(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    for marketplace in ("wb", "ym"):
        try:
            await send_marketplace_overview(context, chat_id, marketplace, notify_if_empty=False)
        except TelegramError as error:
            log.warning("Could not send %s PDF to chat_id=%s: %s", marketplace, chat_id, error)
        except Exception:
            log.exception("Could not build %s PDF for chat_id=%s", marketplace, chat_id)


def split_message(text: str, limit: int = MESSAGE_LIMIT) -> list[str]:
    """Split on line breaks; only a single over-long line is cut mid-way."""
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            chunks.append(current)
            chunks.append(line[:limit])
            current, line = "", line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    chunks.append(current)
    return [chunk for chunk in chunks if chunk.strip()]


async def _send_with_retry(send) -> None:
    for attempt in range(1, SEND_ATTEMPTS + 1):
        try:
            await send()
            return
        except RetryAfter as error:
            if attempt >= SEND_ATTEMPTS:
                raise
            await asyncio.sleep(float(error.retry_after or 3) + 0.5)
        except BadRequest:  # a NetworkError subclass that never succeeds on retry
            raise
        except (TimedOut, NetworkError):
            if attempt >= SEND_ATTEMPTS:
                raise
            await asyncio.sleep(1.5 * attempt)


async def safe_send_message(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    text: str,
    disable_web_page_preview: bool = True,
) -> None:
    for chunk in split_message(text):
        await _send_with_retry(
            lambda: context.bot.send_message(
                chat_id=chat_id,
                text=chunk,
                disable_web_page_preview=disable_web_page_preview,
            )
        )


async def try_send_message(context: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str) -> bool:
    """For notifications whose failure must not break the surrounding work."""
    try:
        await safe_send_message(context, chat_id, text)
    except TelegramError as error:
        log.warning("Could not send a message to chat_id=%s: %s", chat_id, error)
        return False
    return True


async def safe_send_photo(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    path: Path,
    caption: str = "",
) -> None:
    async def send() -> None:
        with path.open("rb") as photo:
            await context.bot.send_photo(chat_id=chat_id, photo=photo, caption=caption[:1000])

    await _send_with_retry(send)


async def safe_send_document(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    path: Path,
    caption: str = "",
) -> None:
    async def send() -> None:
        with path.open("rb") as document:
            await context.bot.send_document(
                chat_id=chat_id,
                document=document,
                caption=caption[:1000],
                filename=path.name,
            )

    await _send_with_retry(send)


async def scheduled_report(context: ContextTypes.DEFAULT_TYPE) -> None:
    config: Config = context.application.bot_data["config"]
    admin_id = configured_admin_chat_id(context)
    if not admin_id:
        log.info("No admin chat id yet; scheduled report skipped")
        return

    lock = check_lock(context)
    if lock.locked():
        log.warning("Scheduled report skipped because another marketplace check is running")
        with closing(connect(config.database_path)) as conn:
            due = should_run_auto_report(conn, config)
        if due:
            await try_send_message(
                context,
                admin_id,
                "Автоотчет пропущен: в это время шла другая проверка. Запусти его командой /runreport.",
            )
        return

    async with lock:
        with closing(connect(config.database_path)) as conn:
            if not should_run_auto_report(conn, config):
                return
            if active_targets(conn):
                mark_auto_report_run(conn, config)
        await run_auto_report(context, admin_id)


async def runreport(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Re-run the automatic report by hand; the schedule itself is not shifted."""
    if not await ensure_admin(update, context):
        return
    lock = check_lock(context)
    if lock.locked():
        await update.effective_message.reply_text(BUSY_TEXT)
        return
    async with lock:
        await update.effective_message.reply_text(
            "Запускаю полный автоотчет по всем пользователям. Это может занять несколько минут."
        )
        await run_auto_report(context, update.effective_chat.id)


def schedule_reports(app: Application, config: Config) -> None:
    if not app.job_queue:
        log.warning("Job queue is unavailable; scheduled reports disabled")
        return
    for value in config.report_times:
        hour, minute = [int(part) for part in value.split(":", 1)]
        app.job_queue.run_daily(scheduled_report, time=time(hour, minute, tzinfo=config.timezone))
        log.info("Scheduled report at %s %s", value, config.timezone)


def main() -> None:
    config = get_config(require_telegram=True)
    app = Application.builder().token(config.telegram_token).build()
    app.bot_data["config"] = config
    with closing(connect(config.database_path)) as conn:
        admin_id = config.admin_chat_id or get_setting(conn, "admin_chat_id")
        if admin_id:
            claim_unowned_targets(conn, int(admin_id))

    app.add_handler(MessageHandler(filters.COMMAND, audit_member_command), group=-1)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("invite", invite_user))
    app.add_handler(CommandHandler("users", users_command))
    app.add_handler(CommandHandler(["userset", "user_set"], userset_command))
    app.add_handler(CommandHandler("transferuser", transfer_user))
    app.add_handler(CommandHandler("removeuser", remove_user))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("add", add))
    app.add_handler(CommandHandler("addym", add_yandex))
    app.add_handler(CommandHandler("list", list_targets))
    app.add_handler(CommandHandler("disable", disable))
    app.add_handler(CommandHandler("enable", enable))
    app.add_handler(CommandHandler("delete", delete_query))
    app.add_handler(CommandHandler("check", check))
    app.add_handler(CommandHandler("checkall", checkall))
    app.add_handler(CommandHandler("runreport", runreport))
    app.add_handler(CommandHandler("week", week))
    app.add_handler(CommandHandler("weekwb", week_wb))
    app.add_handler(CommandHandler("weekym", week_yandex))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(CommandHandler("statswb", stats_wb))
    app.add_handler(CommandHandler("statsym", stats_yandex))

    schedule_reports(app, config)
    app.run_polling(allowed_updates=Update.ALL_TYPES)
