from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.error import Forbidden

from wb_position_bot import bot
from wb_position_bot.config import get_config
from wb_position_bot.db import authorize_user, connect, get_setting, set_setting, upsert_target
from wb_position_bot.models import ProductTarget, SearchResultItem
from wb_position_bot.yandex_market import YandexMarketError


ADMIN = 1
BLOCKED = 2
MEMBER = 3


class FakeSearchClient:
    def search(self, query: str, page: int = 1):
        if query.startswith("fail"):
            raise YandexMarketError("CAPTCHA")
        return [SearchResultItem(rank=0, nm_id=42, name="Card", url="https://example.test/42")] if page == 1 else []


def make_context(database_path: str, blocked: set[int], **config_changes):
    with patch.dict(os.environ, {}, clear=True), patch("wb_position_bot.config.load_dotenv"):
        config = get_config(require_telegram=False)
    config = replace(config, database_path=database_path, admin_chat_id=ADMIN, **config_changes)
    sent: list[tuple[str, int, str]] = []

    async def send_message(chat_id, text, **_):
        if chat_id in blocked:
            raise Forbidden("bot was blocked by the user")
        sent.append(("message", chat_id, text))

    async def send_document(chat_id, filename, **_):
        if chat_id in blocked:
            raise Forbidden("bot was blocked by the user")
        sent.append(("document", chat_id, filename))

    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"config": config}),
        bot=SimpleNamespace(send_message=send_message, send_document=send_document),
        args=[],
    )
    return context, sent


class BotTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "bot.db")
        with closing(connect(self.path)) as conn:
            authorize_user(conn, BLOCKED, display_name="Blocked")
            authorize_user(conn, MEMBER, display_name="Member")
        for name in ("wb_client", "ym_client"):
            patcher = patch.object(bot, name, return_value=FakeSearchClient())
            patcher.start()
            self.addCleanup(patcher.stop)
        # Cleanups run in reverse order; every connection must be closed by now.
        self.addCleanup(self.tmp.cleanup)

    def add_target(self, owner: int, query: str, nm_id: int = 42) -> None:
        with closing(connect(self.path)) as conn:
            upsert_target(
                conn,
                ProductTarget(owner_chat_id=owner, nm_id=nm_id, external_id=str(nm_id), search_query=query),
            )

    def auto_checks(self) -> int:
        with closing(connect(self.path)) as conn:
            return conn.execute("select count(*) from position_checks where check_source = 'auto'").fetchone()[0]


class ScheduledReportTest(BotTestCase):
    async def test_blocked_member_does_not_stop_the_others(self):
        self.add_target(ADMIN, "admin query")
        self.add_target(BLOCKED, "blocked query")
        self.add_target(MEMBER, "member query")
        context, sent = make_context(self.path, blocked={BLOCKED})

        await bot.scheduled_report(context)

        documents = {(chat, name) for kind, chat, name in sent if kind == "document"}
        self.assertEqual({chat for chat, _ in documents}, {ADMIN, MEMBER})
        self.assertTrue(any(chat == MEMBER and "member query" in text for _, chat, text in sent))
        self.assertEqual(self.auto_checks(), 3)

    async def test_pdf_file_names_differ_by_chat(self):
        self.add_target(MEMBER, "member query")
        context, sent = make_context(self.path, blocked=set())

        await bot.scheduled_report(context)

        names = {chat: name for kind, chat, name in sent if kind == "document"}
        self.assertIn(f"chat{ADMIN}-", names[ADMIN])
        self.assertIn(f"chat{MEMBER}-", names[MEMBER])
        self.assertNotEqual(names[ADMIN], names[MEMBER])

    async def test_errors_arrive_as_one_message_per_recipient(self):
        for index in range(5):
            self.add_target(MEMBER, f"fail {index}", nm_id=100 + index)
        context, sent = make_context(self.path, blocked=set())

        await bot.scheduled_report(context)

        for chat in (ADMIN, MEMBER):
            errors = [text for _, target, text in sent if target == chat and "CAPTCHA" in text]
            self.assertEqual(len(errors), 1)
            self.assertIn("5 запросов", errors[0])
            self.assertIn("fail 4", errors[0])

    async def test_busy_lock_does_not_consume_the_scheduled_date(self):
        self.add_target(ADMIN, "admin query")
        context, sent = make_context(self.path, blocked=set(), report_interval_days=3)
        with closing(connect(self.path)) as conn:
            set_setting(conn, "last_auto_report_date", "2000-01-01")

        async with bot.check_lock(context):
            await bot.scheduled_report(context)

        with closing(connect(self.path)) as conn:
            self.assertEqual(get_setting(conn, "last_auto_report_date"), "2000-01-01")
        self.assertIn("/runreport", sent[0][2])

        await bot.scheduled_report(context)

        with closing(connect(self.path)) as conn:
            self.assertNotEqual(get_setting(conn, "last_auto_report_date"), "2000-01-01")
        self.assertEqual(self.auto_checks(), 1)

    async def test_runreport_saves_auto_checks_for_admin_only(self):
        self.add_target(ADMIN, "admin query")
        context, sent = make_context(self.path, blocked=set())

        def update(chat_id):
            return SimpleNamespace(
                effective_chat=SimpleNamespace(id=chat_id),
                effective_message=SimpleNamespace(reply_text=AsyncMock()),
            )

        await bot.runreport(update(MEMBER), context)
        self.assertEqual(self.auto_checks(), 0)

        await bot.runreport(update(ADMIN), context)
        self.assertEqual(self.auto_checks(), 1)
        self.assertTrue(any(kind == "document" for kind, _, _ in sent))


class OwnerLabelTest(BotTestCase):
    def test_admin_report_labels_have_no_emoji(self):
        with closing(connect(self.path)) as conn:
            authorize_user(conn, MEMBER, username="rinvin", display_name="🔥✨")

            labels = bot.admin_owner_labels(conn, [ProductTarget(owner_chat_id=MEMBER)], ADMIN)

        self.assertEqual(labels, {MEMBER: f"@rinvin (chat_id {MEMBER})"})


class SendingTest(BotTestCase):
    async def test_admin_notification_failure_does_not_break_member_command(self):
        context, _ = make_context(self.path, blocked={ADMIN})
        update = SimpleNamespace(
            effective_chat=SimpleNamespace(id=MEMBER),
            effective_message=SimpleNamespace(text="/list"),
            effective_user=SimpleNamespace(full_name="Member", username=""),
        )

        await bot.audit_member_command(update, context)  # must not raise

    async def test_long_message_is_sent_in_chunks_without_losing_lines(self):
        context, sent = make_context(self.path, blocked=set())
        text = "\n".join(f"line {index} " + "x" * 100 for index in range(100))

        await bot.safe_send_message(context, ADMIN, text)

        self.assertGreater(len(sent), 1)
        self.assertTrue(all(len(chunk) <= bot.MESSAGE_LIMIT for _, _, chunk in sent))
        self.assertEqual("\n".join(chunk for _, _, chunk in sent), text)

    def test_list_shows_every_record_and_warns_about_duplicates(self):
        targets = [
            ProductTarget(id=index, external_id=str(index), search_query=f"query {index}")
            for index in range(1, 61)
        ]
        targets.append(ProductTarget(id=99, owner_chat_id=MEMBER, external_id="1", search_query="Query 1"))

        text = bot.format_target_list(targets, for_admin=True, admin_id=ADMIN)

        self.assertIn("60: [Wildberries]", text)
        self.assertIn("ID 1, 99 — у разных пользователей", text)


if __name__ == "__main__":
    unittest.main()
