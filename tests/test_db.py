from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from wb_position_bot import db
from wb_position_bot.db import (
    active_targets,
    authorize_user,
    connect,
    disable_targets_for_owner,
    duplicate_target_groups,
    get_target_by_id,
    remove_user_target_access,
    save_position_check,
    set_target_active,
    set_user_target_access,
    target_shared_with_others,
    targets_for_user,
    upsert_target,
    user_has_target_access,
)
from wb_position_bot.models import PositionAnalysis, ProductTarget, normalize_query


def wb_target(query: str, owner: int = 101, **extra) -> ProductTarget:
    return ProductTarget(
        owner_chat_id=owner,
        marketplace="wb",
        external_id="399568521",
        nm_id=399568521,
        sku="399568521",
        search_query=query,
        **extra,
    )


class QueryNormalizationTest(unittest.TestCase):
    def test_folds_case_spaces_yo_and_latin_lookalikes(self):
        expected = "1с бухгалтерия еж"

        self.assertEqual(normalize_query("  1С   Бухгалтерия Ёж "), expected)
        self.assertEqual(normalize_query("1c бухгалтерия еж"), expected)  # Latin c

    def test_keeps_pure_latin_words(self):
        self.assertEqual(normalize_query("Office PC"), "office pc")

    def test_cyrillic_queries_in_different_case_are_one_record(self):
        with closing(connect(":memory:")) as conn:
            first = upsert_target(conn, wb_target("1С Бухгалтерия"))
            second = upsert_target(conn, wb_target("1с  бухгалтерия"))
            third = upsert_target(conn, wb_target("1c бухгалтерия"))

            self.assertEqual({first.id, second.id, third.id}, {first.id})
            self.assertEqual(len(active_targets(conn)), 1)

    def test_supplier_only_records_are_deduplicated_too(self):
        with closing(connect(":memory:")) as conn:
            first = upsert_target(conn, ProductTarget(search_query="Бухгалтерия", own_supplier_name="Кодерлайн"))
            second = upsert_target(conn, ProductTarget(search_query="бухгалтерия", own_supplier_name="КОДЕРЛАЙН"))

            self.assertEqual(first.id, second.id)


class ExistingDatabaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "bot.db")

    def tearDown(self):
        self.tmp.cleanup()

    def _make_old_database_with_duplicates(self) -> None:
        """The schema produced by the previous release: no normalized_query column."""
        with closing(connect(self.path)) as conn:
            for query in ("1С бухгалтерия", "1с бухгалтерия"):
                conn.execute(
                    "insert into tracked_products(owner_chat_id, marketplace, external_id, nm_id, sku, search_query) "
                    "values (101, 'wb', '399568521', 399568521, '399568521', ?)",
                    (query,),
                )
            conn.execute("alter table tracked_products drop column normalized_query")
            conn.execute(
                "insert into position_checks(product_id, query, checked_at, top_json) "
                "values (1, 'x', '2026-10-07T09:00:00+00:00', '[]')"
            )
            conn.execute("pragma user_version = 0")
            conn.commit()

    def test_migration_keeps_old_duplicates_and_history(self):
        self._make_old_database_with_duplicates()

        with closing(connect(self.path)) as conn:
            rows = conn.execute("select normalized_query from tracked_products order by id").fetchall()
            checks = conn.execute("select count(*) from position_checks").fetchone()[0]
            groups = duplicate_target_groups(active_targets(conn))

        self.assertEqual([row[0] for row in rows], ["1с бухгалтерия", "1с бухгалтерия"])
        self.assertEqual(checks, 1)
        self.assertEqual([[target.id for target in group] for group in groups], [[1, 2]])

    def test_readding_an_old_duplicate_does_not_violate_the_unique_index(self):
        self._make_old_database_with_duplicates()

        with closing(connect(self.path)) as conn:
            self.assertEqual(upsert_target(conn, wb_target("1с бухгалтерия")).id, 2)
            self.assertEqual(upsert_target(conn, wb_target("1С бухгалтерия")).id, 1)
            set_target_active(conn, 1, False)
            self.assertEqual(upsert_target(conn, wb_target("1с БУХГАЛТЕРИЯ")).id, 2)

    def test_migrates_once_per_process_and_uses_wal(self):
        with patch.object(db, "migrate", wraps=db.migrate) as migrate:
            for _ in range(3):
                with closing(connect(self.path)) as conn:
                    journal = conn.execute("pragma journal_mode").fetchone()[0]
                    busy = conn.execute("pragma busy_timeout").fetchone()[0]

        self.assertEqual(migrate.call_count, 1)
        self.assertEqual(journal, "wal")
        self.assertEqual(busy, 30000)

    def test_replaced_database_file_is_migrated_again(self):
        connect(self.path).close()
        Path(self.path).unlink()
        sqlite3.connect(self.path).close()

        with closing(connect(self.path)) as conn:
            self.assertEqual(active_targets(conn), [])


class IncompleteCheckTest(unittest.TestCase):
    def test_incomplete_check_is_not_written_to_history(self):
        with closing(connect(":memory:")) as conn:
            target = upsert_target(conn, wb_target("запрос"))
            analysis = PositionAnalysis(
                target=target,
                query="запрос",
                checked_at="2026-12-07T09:00:00+00:00",
                top_items=[],
                own_item=None,
                own_position=None,
                match_reason="",
                pages_checked=1,
                warnings=[],
                incomplete=True,
            )

            self.assertEqual(save_position_check(conn, analysis, "auto"), 0)
            self.assertEqual(conn.execute("select count(*) from position_checks").fetchone()[0], 0)


class UserTargetAccessTest(unittest.TestCase):
    def test_set_user_target_access_shares_without_duplicating_rows(self):
        with closing(connect(":memory:")) as conn:
            authorize_user(conn, 201, display_name="User A")
            authorize_user(conn, 202, display_name="User B")
            t1 = upsert_target(conn, wb_target("запрос один", owner=101))
            t2 = upsert_target(conn, wb_target("запрос два", owner=101))

            set_user_target_access(conn, 201, [t1.id, t2.id], fallback_owner_chat_id=101)
            set_user_target_access(conn, 202, [t1.id], fallback_owner_chat_id=101)

            self.assertEqual(len(active_targets(conn)), 2)
            self.assertEqual([t.id for t in targets_for_user(conn, 201)], [t1.id, t2.id])
            self.assertEqual([t.id for t in targets_for_user(conn, 202)], [t1.id])
            self.assertTrue(user_has_target_access(conn, 202, t1))
            self.assertFalse(user_has_target_access(conn, 202, t2))
            self.assertTrue(target_shared_with_others(conn, t1, 202))

    def test_clear_reassigns_owned_active_targets_to_fallback_even_with_deleted_admin_duplicate(self):
        with closing(connect(":memory:")) as conn:
            authorize_user(conn, 201, display_name="User A")
            admin_old = upsert_target(conn, wb_target("1с бухгалтерия базовая", owner=101))
            set_target_active(conn, admin_old.id, False)
            member_dup = upsert_target(conn, wb_target("1с бухгалтерия базовая", owner=201))
            member_own = upsert_target(conn, wb_target("1с розница базовая", owner=201))

            set_user_target_access(conn, 201, [], fallback_owner_chat_id=101)

            self.assertEqual(targets_for_user(conn, 201), [])
            reloaded_dup = get_target_by_id(conn, member_dup.id)
            reloaded_own = get_target_by_id(conn, member_own.id)
            self.assertTrue(reloaded_dup.active)
            self.assertEqual(reloaded_dup.owner_chat_id, 0)
            self.assertTrue(reloaded_own.active)
            self.assertEqual(reloaded_own.owner_chat_id, 101)

    def test_disable_targets_for_owner_preserves_shared_targets_and_stops_private_ones(self):
        with closing(connect(":memory:")) as conn:
            authorize_user(conn, 201, display_name="User A")
            authorize_user(conn, 202, display_name="User B")
            shared = upsert_target(conn, wb_target("общий запрос", owner=201))
            private = upsert_target(conn, wb_target("личный запрос", owner=201))
            set_user_target_access(conn, 202, [shared.id], fallback_owner_chat_id=101)

            disable_targets_for_owner(conn, 201)

            reloaded_shared = get_target_by_id(conn, shared.id)
            reloaded_private = get_target_by_id(conn, private.id)
            self.assertTrue(reloaded_shared.active)
            self.assertEqual(reloaded_shared.owner_chat_id, 202)
            self.assertFalse(reloaded_private.active)
            self.assertEqual([t.id for t in targets_for_user(conn, 202)], [shared.id])

    def test_remove_user_target_access_unlinks_owner_and_hands_off_to_other_user(self):
        with closing(connect(":memory:")) as conn:
            authorize_user(conn, 201, display_name="User A")
            authorize_user(conn, 202, display_name="User B")
            shared = upsert_target(conn, wb_target("общий запрос", owner=201))
            set_user_target_access(conn, 202, [shared.id], fallback_owner_chat_id=101)

            remove_user_target_access(conn, 201, shared.id, fallback_owner_chat_id=101)

            reloaded = get_target_by_id(conn, shared.id)
            self.assertTrue(reloaded.active)
            self.assertEqual(reloaded.owner_chat_id, 202)
            self.assertEqual(targets_for_user(conn, 201), [])
            self.assertEqual([t.id for t in targets_for_user(conn, 202)], [shared.id])


if __name__ == "__main__":
    unittest.main()
