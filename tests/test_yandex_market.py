from __future__ import annotations

import json
import unittest
import sqlite3
import os
import time
from unittest.mock import patch

from wb_position_bot.analyzer import analyze_target
from wb_position_bot.config import get_config
from wb_position_bot.db import (
    active_authorized_users,
    active_targets,
    authorize_user,
    claim_unowned_targets,
    consume_member_invite,
    connect,
    create_member_invite,
    get_authorized_user,
    get_target_by_external_id,
    get_target_by_nm_id,
    migrate,
    revoke_user,
    transfer_targets_between_owners,
    upsert_target,
)
from wb_position_bot.models import ProductTarget
from wb_position_bot.target_parser import extract_yandex_product_id, parse_add_args
from wb_position_bot.yandex_market import (
    APIFY_YANDEX_ENDPOINT,
    YandexMarketClient,
    YandexMarketError,
    extract_offer_to_osku,
    extract_seller_names,
    parse_apify_search_items,
    parse_market_price,
    parse_yandex_search_html,
)


SEARCH_HTML = r'''
<html><body>
<a href="/card/telefon-test/103705469335?do-waremd5=offer-one">Телефон</a>
<script>
{"widget":{"oskuId":103705469335,"offerId":"offer-one"}}
{"pendingCartItem":{"productId":1172957405,"skuId":"103691210179","offerId":"offer-one","businessId":157398429,"name":"Телефон Test 64 ГБ","price":4545}}
{"businessId":157398429,"businessName":"Магазин Тест"}
{"widget":{"oskuId":998877665544,"offerId":"offer-two"}}
{"pendingCartItem":{"productId":998877,"skuId":"99887711","offerId":"offer-two","businessId":924574,"name":"Второй телефон","price":{"value":7990}}}
{"businessId":924574,"shopName":"Второй продавец"}
</script>
</body></html>
'''


APIFY_ROWS = [
    {
        "searchPosition": 2,
        "title": "Вторая карточка",
        "modelId": 2002,
        "marketSku": "900000002",
        "oskuId": 4717385177,
        "articleNumber": 4717385177,
        "sellerName": "Кодерлайн",
        "businessId": 77,
        "price": 2590,
        "rating": 4.9,
        "reviewCount": 12,
        "productUrl": "https://market.yandex.ru/card/programma/4717385177",
    },
    {
        "searchPosition": 1,
        "title": "Первая карточка",
        "modelId": 1001,
        "marketSku": "900000001",
        "oskuId": 1111111111,
        "sellerName": "Другой магазин",
        "businessId": 88,
        "price": 2999,
        "productUrl": "https://market.yandex.ru/card/programma/1111111111",
    },
]


class StaticClient:
    def __init__(self, items):
        self.items = items

    def search(self, query: str, page: int = 1):
        return self.items if page == 1 else []


class _Response:
    def __init__(self, body: str):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body.encode("utf-8")


class _Opener:
    def __init__(self, *bodies: str):
        self.bodies = list(bodies)
        self.user_agents = []

    def open(self, request, timeout):
        self.user_agents.append(request.get_header("User-agent"))
        return _Response(self.bodies.pop(0))


def direct_client(**extra) -> YandexMarketClient:
    return YandexMarketClient(request_delay_seconds=0, request_delay_jitter_seconds=0, enrich_sellers=False, **extra)


CAPTCHA_HTML = "<html><div class='smart-captcha'></div></html>"


class YandexPriceTest(unittest.TestCase):
    def test_scaled_price_from_pending_cart_item(self):
        html = '{"pendingCartItem":{"skuId":"103577910618","offerId":"a","price":30390000000}}'

        self.assertEqual(parse_yandex_search_html(html)[0].price, 3039.0)
        self.assertEqual(parse_market_price(6330000000, allow_scaled_units=True), 633.0)
        self.assertEqual(parse_market_price("10470000000", allow_scaled_units=True), 1047.0)
        self.assertEqual(parse_market_price(100_000_000, allow_scaled_units=True), 10.0)

    def test_ordinary_rubles_are_not_scaled(self):
        for value in (10, 4545, 99_999_999):
            self.assertEqual(parse_market_price(value, allow_scaled_units=True), float(value))
        self.assertEqual(parse_market_price(30390000000), 30390000000.0)

    def test_apify_prices_in_both_formats(self):
        rows = [{"oskuId": 1, "price": 8820000000}, {"oskuId": 2, "price": "10\u00a0470 ₽"}]

        self.assertEqual([item.price for item in parse_apify_search_items(rows)], [882.0, 10470.0])

    def test_strings_and_dictionaries(self):
        self.assertEqual(parse_market_price("10 470 ₽"), 10470.0)
        self.assertEqual(parse_market_price("10\u202f470,50 руб."), 10470.5)
        for key in ("value", "current", "discount", "price", "amount"):
            self.assertEqual(parse_market_price({key: "1 200"}), 1200.0)
        for junk in ("", "нет в наличии", "-15%", None, {}, True, 0):
            self.assertIsNone(parse_market_price(junk))


class YandexDirectClientTest(unittest.TestCase):
    def test_direct_search_is_cached(self):
        client = direct_client()
        with patch.object(client, "_get_html", return_value=SEARCH_HTML) as request:
            client.search("Телефон")
            client.search("телефон")

        self.assertEqual(request.call_count, 1)

    def test_keeps_every_identifier(self):
        item = parse_yandex_search_html(SEARCH_HTML)[0]

        self.assertEqual(item.external_id, "103705469335")
        self.assertEqual(set(item.alternate_ids), {"103691210179", "1172957405"})

    def test_offer_id_may_precede_osku_id(self):
        text = '{"offerId":"a","oskuId":111}{"offerId":"b","oskuId":222}'

        self.assertEqual(extract_offer_to_osku(text), {"a": "111", "b": "222"})

    def test_seller_names_from_separate_collections(self):
        text = (
            '{"shops":{"186341218":{"id":186341218,"name":"Софт Центр"}}}'
            '{"entity":"business","id":555,"name":"Бизнес"}'
            '{"id":777,"name":"Это товар, а не магазин"}'
        )

        names = extract_seller_names(text)

        self.assertEqual(names[186341218], "Софт Центр")
        self.assertEqual(names[555], "Бизнес")
        self.assertNotIn(777, names)

    def test_apify_nested_seller_name(self):
        rows = [
            {"oskuId": 1, "seller": {"id": 9, "name": "Вложенный"}},
            {"oskuId": 2, "merchantName": "Мерчант"},
        ]

        items = parse_apify_search_items(rows)

        self.assertEqual([item.supplier_name for item in items], ["Вложенный", "Мерчант"])

    def test_captcha_is_retried_with_another_user_agent(self):
        client = direct_client(retries=1)
        client.opener = _Opener(CAPTCHA_HTML, SEARCH_HTML)
        with patch.object(client, "_sleep"):
            self.assertEqual(len(client.search("телефон")), 2)

        self.assertNotEqual(client.opener.user_agents[0], client.opener.user_agents[1])

    def test_persistent_captcha_fails_after_two_retries(self):
        client = direct_client(retries=1)
        client.opener = _Opener(CAPTCHA_HTML, CAPTCHA_HTML, CAPTCHA_HTML)
        with patch.object(client, "_sleep"), self.assertRaisesRegex(YandexMarketError, "CAPTCHA"):
            client.search("телефон")

        self.assertEqual(len(client.opener.user_agents), 3)

    def test_failed_second_page_keeps_top_results_as_incomplete(self):
        class FlakyClient:
            def search(self, query, page=1):
                if page > 1:
                    raise YandexMarketError("CAPTCHA")
                return parse_yandex_search_html(SEARCH_HTML)

        analysis = analyze_target(ProductTarget(marketplace="ym", external_id="1", search_query="q"), FlakyClient(), 3)

        self.assertTrue(analysis.incomplete)
        self.assertEqual(len(analysis.top_items), 2)
        self.assertIsNone(analysis.own_position)


DAMI_ROW = {
    "name": 'Программа "1С: Розница 8. Базовая версия. Электронная поставка"',
    "price": 1115,
    "oldPrice": 3500,
    "discountPercent": 68,
    "currency": "RUB",
    "sellerName": None,
    "rating": 5,
    "ratingCount": 12,
    "inStock": True,
    "brand": None,
    "url": "https://market.yandex.ru/card/1s-roznitsa-8-bazovaya-versiya-elektronnaya-postavka/4641538586",
    "imageUrl": "https://...",
}
DAMI_SECOND_ROW = {
    "name": "Вторая программа",
    "price": 633,
    "oldPrice": None,
    "sellerName": None,
    "brand": None,
    "url": "https://market.yandex.ru/card/vtoraya/103201447948?do-waremd5=x",
}


class _ApifyOpener:
    def __init__(self, rows):
        self.rows = rows
        self.requests = []

    def open(self, request, timeout):
        self.requests.append(request)
        return _Response(json.dumps(self.rows, ensure_ascii=False))


class _SequenceOpener(_ApifyOpener):
    """Answers with the next prepared dataset on every request."""

    def __init__(self, *answers):
        super().__init__(None)
        self.answers = list(answers)

    def open(self, request, timeout):
        self.rows = self.answers.pop(0)
        return super().open(request, timeout)


def apify_client(rows, **extra):
    client = YandexMarketClient(apify_api_token="token", apify_max_items=15, **extra)
    client.apify_opener = _ApifyOpener(rows)
    return client


def ym_target(external_id: str) -> ProductTarget:
    return ProductTarget(marketplace="ym", external_id=external_id, search_query="1с розница")


class DamiStudioActorTest(unittest.TestCase):
    def test_is_the_default_actor(self):
        with patch.dict(os.environ, {}, clear=True), patch("wb_position_bot.config.load_dotenv"):
            config = get_config(require_telegram=False)

        self.assertIn("/dami_studio~yandex-market-scraper/", config.ym_apify_api_url)
        self.assertEqual(config.ym_apify_api_url, APIFY_YANDEX_ENDPOINT)

    def test_request_body_and_cost_limits(self):
        client = apify_client([DAMI_ROW])

        client.search("1с розница")

        request = client.apify_opener.requests[0]
        self.assertEqual(
            json.loads(request.data),
            {
                "searchQueries": ["1с розница"],
                "maxItems": 15,
                "sortBy": "relevance",
                "proxyConfiguration": {"useApifyProxy": True},
            },
        )
        self.assertIn("maxChargedDatasetItems=15", request.full_url)
        self.assertIn("timeout=240", request.full_url)

    def test_zen_studio_url_keeps_the_old_body(self):
        url = "https://api.apify.com/v2/actors/zen-studio~yandex-market-scraper-parser/run-sync-get-dataset-items"
        client = apify_client([DAMI_ROW], apify_api_url=url, region_id=213)

        client.search("1с розница")

        self.assertEqual(
            json.loads(client.apify_opener.requests[0].data),
            {
                "query": "1с розница",
                "maxItems": 15,
                "enrichProducts": True,
                "includeReviews": False,
                "region": "213",
            },
        )

    def test_parses_real_response(self):
        first, second = parse_apify_search_items([DAMI_ROW, DAMI_SECOND_ROW])

        self.assertEqual(first.external_id, "4641538586")
        self.assertEqual((first.sale_price, first.price), (1115.0, 3500.0))
        self.assertEqual((first.rating, first.feedbacks), (5.0, 12))
        self.assertEqual((first.supplier_name, first.brand), ("", ""))
        self.assertEqual((second.external_id, second.sale_price, second.price), ("103201447948", 633.0, 633.0))
        self.assertEqual([first.rank, second.rank], [1, 2])

    def test_url_id_wins_and_other_ids_still_match(self):
        row = dict(DAMI_ROW, sku="900", productId=800, sellerId=77)

        item = parse_apify_search_items([row])[0]

        self.assertEqual(item.external_id, "4641538586")
        self.assertEqual(item.alternate_ids, ("900", "800"))
        self.assertEqual(item.supplier_id, 77)

    def test_finds_position_by_card_id(self):
        client = apify_client([DAMI_ROW, DAMI_SECOND_ROW])

        analysis = analyze_target(ym_target("103201447948"), client, max_pages=1)

        self.assertEqual(analysis.own_position, 2)
        self.assertFalse(analysis.incomplete)

    def test_blocked_or_empty_run_is_an_error_not_a_missing_card(self):
        for rows in ([{"errorCode": "FETCH_FAILED"}], [{"ok": False}], []):
            with self.assertRaises(YandexMarketError):
                apify_client(rows).search("1с розница")

    def test_no_results_is_an_honest_empty_answer(self):
        self.assertEqual(apify_client([{"errorCode": "NO_RESULTS"}]).search("1с розница"), [])

    def test_run_stopped_early_does_not_record_a_missing_card(self):
        client = apify_client([DAMI_ROW, {"errorCode": "TIME_LIMIT"}])

        missing = analyze_target(ym_target("1"), client, max_pages=1)
        found = analyze_target(ym_target("4641538586"), client, max_pages=1)

        self.assertTrue(missing.incomplete)
        self.assertEqual(len(missing.top_items), 1)
        self.assertFalse(found.incomplete)
        self.assertEqual(found.own_position, 1)


NOT_SERVED = {"errorCode": "NOT_SERVED"}


@patch("wb_position_bot.yandex_market.time.sleep")
class NotServedRetryTest(unittest.TestCase):
    def client(self, *answers):
        client = apify_client([])
        client.apify_opener = _SequenceOpener(*answers)
        return client

    def test_empty_answer_is_retried(self, sleep):
        client = self.client([NOT_SERVED], [DAMI_ROW])

        analysis = analyze_target(ym_target("4641538586"), client, max_pages=1)

        self.assertEqual(analysis.own_position, 1)
        self.assertEqual(len(client.apify_opener.requests), 2)
        sleep.assert_called_once_with(4.5)

    def test_truncated_answer_is_retried(self, sleep):
        client = self.client([DAMI_ROW, NOT_SERVED], [DAMI_ROW, DAMI_SECOND_ROW])

        analysis = analyze_target(ym_target("103201447948"), client, max_pages=1)

        self.assertEqual(analysis.own_position, 2)
        self.assertFalse(analysis.incomplete)
        self.assertEqual(client.partial_reason("1с розница"), "")

    def test_gives_up_after_two_retries_and_does_not_cache_the_failure(self, sleep):
        client = self.client([NOT_SERVED], [NOT_SERVED], [NOT_SERVED], [DAMI_ROW])

        with self.assertRaisesRegex(YandexMarketError, "NOT_SERVED"):
            client.search("1с розница")

        self.assertEqual(len(client.apify_opener.requests), 3)
        self.assertEqual(client.search("1с розница")[0].external_id, "4641538586")

    def test_truncated_answer_is_not_cached_and_a_later_success_replaces_it(self, sleep):
        truncated = [DAMI_ROW, NOT_SERVED]
        client = self.client(truncated, [NOT_SERVED], [NOT_SERVED], [DAMI_ROW, DAMI_SECOND_ROW])

        first = analyze_target(ym_target("103201447948"), client, max_pages=1)
        second = analyze_target(ym_target("103201447948"), client, max_pages=1)
        third = analyze_target(ym_target("103201447948"), client, max_pages=1)

        self.assertTrue(first.incomplete)
        self.assertEqual(len(first.top_items), 1)  # the longest answer is kept
        self.assertEqual((second.own_position, third.own_position), (2, 2))
        self.assertEqual(len(client.apify_opener.requests), 4)

    def test_no_retry_when_the_check_is_almost_out_of_time(self, sleep):
        client = self.client([DAMI_ROW, NOT_SERVED])
        client.start_operation(20)

        self.assertEqual(len(client.search("1с розница")), 1)

        self.assertEqual(len(client.apify_opener.requests), 1)
        sleep.assert_not_called()

    def test_failed_retry_keeps_the_earlier_products(self, sleep):
        client = self.client([DAMI_ROW, NOT_SERVED], {"error": "boom"})

        analysis = analyze_target(ym_target("1"), client, max_pages=1)

        self.assertTrue(analysis.incomplete)
        self.assertEqual(len(analysis.top_items), 1)


class YandexMarketTest(unittest.TestCase):
    def test_apify_configuration_uses_one_batched_search(self):
        with patch.dict(
            os.environ,
            {
                "APIFY_API_TOKEN": "apify-test-key",
                "YM_MAX_SEARCH_PAGES": "20",
                "YM_APIFY_MAX_ITEMS": "50",
            },
            clear=True,
        ):
            config = get_config(require_telegram=False)

        self.assertEqual(config.apify_api_token, "apify-test-key")
        self.assertEqual(config.ym_max_search_pages, 1)
        self.assertEqual(config.ym_apify_max_items, 50)
        self.assertEqual(config.ym_check_timeout, 300.0)

    def test_parses_apify_rows_in_search_order_and_keeps_all_ids(self):
        items = parse_apify_search_items(APIFY_ROWS)

        self.assertEqual([item.name for item in items], ["Первая карточка", "Вторая карточка"])
        self.assertEqual(items[1].external_id, "4717385177")
        self.assertIn("900000002", items[1].alternate_ids)
        self.assertEqual(items[1].supplier_name, "Кодерлайн")
        self.assertEqual(items[1].price, 2590)

    def test_apify_search_is_cached_and_reports_position_limit(self):
        client = YandexMarketClient(
            apify_api_token="apify-test-key",
            apify_max_items=50,
        )
        target = ProductTarget(
            marketplace="ym",
            external_id="4717385177",
            search_query="1с бухгалтерия базовая",
        )
        with patch.object(client, "_post_apify_json", return_value=APIFY_ROWS) as request:
            analysis = analyze_target(target, client, max_pages=1)
            client.search(target.search_query, page=1)

        self.assertEqual(request.call_count, 1)
        self.assertEqual(analysis.own_position, 2)
        self.assertEqual(analysis.search_scope, "среди первых 2 позиций выдачи")

    def test_yandex_does_not_inherit_wildberries_proxy(self):
        with patch.dict(
            os.environ,
            {
                "WB_PROXY_URL": "https://unblock.example:60000",
                "WB_PROXY_AUTH_TOKEN": "wb-token",
            },
            clear=True,
        ):
            config = get_config(require_telegram=False)

        self.assertEqual(config.ym_proxy_url, "")
        self.assertEqual(config.ym_proxy_auth_token, "")
        self.assertEqual(config.ym_request_timeout, 20.0)
        self.assertEqual(config.ym_check_timeout, 120.0)
        self.assertFalse(config.ym_enrich_sellers)

    def test_yandex_operation_deadline_stops_long_check(self):
        client = YandexMarketClient(timeout=5, retries=1, enrich_sellers=False)
        client.start_operation(0.01)
        time.sleep(0.02)

        with self.assertRaisesRegex(YandexMarketError, "превысила допустимое время"):
            client._remaining_time()

        client.finish_operation()

    def test_reef_configuration_caps_wb_search_at_three_pages(self):
        with patch.dict(
            os.environ,
            {
                "REEF_API_KEY": "reef-test-key",
                "WB_MAX_SEARCH_PAGES": "20",
            },
            clear=True,
        ):
            config = get_config(require_telegram=False)

        self.assertEqual(config.reef_api_key, "reef-test-key")
        self.assertEqual(config.reef_country, "ru")
        self.assertEqual(config.wb_max_search_pages, 3)

    def test_parses_search_cards_and_sellers(self):
        items = parse_yandex_search_html(SEARCH_HTML)

        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].external_id, "103705469335")
        self.assertEqual(items[0].nm_id, 1172957405)
        self.assertEqual(items[0].supplier_name, "Магазин Тест")
        self.assertEqual(items[0].price, 4545)
        self.assertIn("/card/telefon-test/103705469335", items[0].url)
        self.assertEqual(items[1].supplier_name, "Второй продавец")
        self.assertEqual(items[1].price, 7990)

    def test_analyzer_matches_yandex_external_id(self):
        items = parse_yandex_search_html(SEARCH_HTML)
        target = ProductTarget(
            marketplace="ym",
            external_id="998877665544",
            search_query="телефон",
            own_supplier_name="Второй продавец",
        )

        analysis = analyze_target(target, StaticClient(items), max_pages=2)

        self.assertEqual(analysis.own_position, 2)
        self.assertEqual(analysis.match_reason, "external_id")

    def test_yandex_add_accepts_id_or_card_url(self):
        direct = parse_add_args("/addym 103705469335 | телефон | Магазин", marketplace="ym")
        linked = parse_add_args(
            "/addym https://market.yandex.ru/card/telefon/103705469335 | телефон | Магазин",
            marketplace="ym",
        )

        self.assertEqual(direct.external_id, "103705469335")
        self.assertEqual(linked.external_id, "103705469335")
        self.assertEqual(extract_yandex_product_id(linked.name), "103705469335")

    def test_old_wb_add_format_stays_supported(self):
        target = parse_add_args("/add бухгалтерия | Кодерлайн", marketplace="wb")

        self.assertEqual(target.marketplace, "wb")
        self.assertIsNone(target.nm_id)
        self.assertEqual(target.search_query, "бухгалтерия")

    def test_database_keeps_marketplaces_separate(self):
        conn = connect(":memory:")
        wb = upsert_target(conn, ProductTarget(marketplace="wb", nm_id=42, search_query="test"))
        ym = upsert_target(
            conn,
            ProductTarget(marketplace="ym", external_id="42", search_query="test", own_supplier_name="shop"),
        )

        self.assertNotEqual(wb.id, ym.id)
        self.assertEqual(get_target_by_nm_id(conn, 42).marketplace, "wb")
        self.assertEqual(get_target_by_external_id(conn, "ym", "42").marketplace, "ym")

    def test_same_wb_card_can_track_multiple_queries(self):
        conn = connect(":memory:")
        first = upsert_target(
            conn,
            ProductTarget(
                marketplace="wb",
                external_id="42",
                nm_id=42,
                sku="42",
                search_query="бухгалтерия",
                own_supplier_name="Кодерлайн",
            ),
        )
        second = upsert_target(
            conn,
            ProductTarget(
                marketplace="wb",
                external_id="42",
                nm_id=42,
                sku="42",
                search_query="1С для Казахстана",
                own_supplier_name="Кодерлайн",
            ),
        )

        self.assertNotEqual(first.id, second.id)
        self.assertEqual(conn.execute("select count(*) from tracked_products").fetchone()[0], 2)

    def test_same_yandex_card_can_track_multiple_queries(self):
        conn = connect(":memory:")
        first = upsert_target(
            conn,
            ProductTarget(
                marketplace="ym",
                external_id="998877",
                sku="998877",
                search_query="бухгалтерия",
                own_supplier_name="Кодерлайн",
            ),
        )
        second = upsert_target(
            conn,
            ProductTarget(
                marketplace="ym",
                external_id="998877",
                sku="998877",
                search_query="1С для Казахстана",
                own_supplier_name="Кодерлайн",
            ),
        )

        self.assertNotEqual(first.id, second.id)
        self.assertEqual(conn.execute("select count(*) from tracked_products").fetchone()[0], 2)

    def test_readding_same_card_and_query_updates_existing_row(self):
        conn = connect(":memory:")
        first = upsert_target(
            conn,
            ProductTarget(
                marketplace="wb",
                external_id="42",
                nm_id=42,
                sku="42",
                search_query="бухгалтерия",
                own_supplier_name="Старое имя",
            ),
        )
        updated = upsert_target(
            conn,
            ProductTarget(
                marketplace="wb",
                external_id="42",
                nm_id=42,
                sku="42",
                search_query="бухгалтерия",
                own_supplier_name="Кодерлайн",
            ),
        )

        self.assertEqual(first.id, updated.id)
        self.assertEqual(updated.own_supplier_name, "Кодерлайн")
        self.assertEqual(conn.execute("select count(*) from tracked_products").fetchone()[0], 1)

    def test_same_card_and_query_are_separate_for_each_user(self):
        conn = connect(":memory:")
        first = upsert_target(
            conn,
            ProductTarget(owner_chat_id=101, marketplace="wb", external_id="42", nm_id=42, search_query="test"),
        )
        second = upsert_target(
            conn,
            ProductTarget(owner_chat_id=202, marketplace="wb", external_id="42", nm_id=42, search_query="test"),
        )

        self.assertNotEqual(first.id, second.id)
        self.assertEqual([item.id for item in active_targets(conn, owner_chat_id=101)], [first.id])
        self.assertEqual([item.id for item in active_targets(conn, owner_chat_id=202)], [second.id])

    def test_transfer_preserves_target_ids_and_position_history(self):
        conn = connect(":memory:")
        first = upsert_target(
            conn,
            ProductTarget(owner_chat_id=202, marketplace="wb", external_id="42", nm_id=42, search_query="первый"),
        )
        second = upsert_target(
            conn,
            ProductTarget(
                owner_chat_id=202,
                marketplace="ym",
                external_id="103705469335",
                search_query="второй",
                active=False,
            ),
        )
        admin_target = upsert_target(
            conn,
            ProductTarget(owner_chat_id=101, marketplace="wb", external_id="99", nm_id=99, search_query="админ"),
        )
        conn.execute(
            "insert into position_checks(product_id, query, checked_at, top_json) values (?, ?, ?, ?)",
            (first.id, "первый", "2026-10-07T09:00:00+03:00", "[]"),
        )
        conn.commit()

        moved = transfer_targets_between_owners(conn, 202, 303)

        self.assertEqual(moved, 2)
        self.assertEqual(active_targets(conn, include_inactive=True, owner_chat_id=202), [])
        self.assertEqual(
            [target.id for target in active_targets(conn, include_inactive=True, owner_chat_id=303)],
            [first.id, second.id],
        )
        self.assertEqual(conn.execute("select product_id from position_checks").fetchone()[0], first.id)
        self.assertEqual(active_targets(conn, include_inactive=True, owner_chat_id=101)[0].id, admin_target.id)

    def test_transfer_rejects_destination_with_existing_targets(self):
        conn = connect(":memory:")
        upsert_target(conn, ProductTarget(owner_chat_id=202, marketplace="wb", nm_id=42, search_query="источник"))
        upsert_target(conn, ProductTarget(owner_chat_id=303, marketplace="wb", nm_id=43, search_query="получатель"))

        with self.assertRaisesRegex(ValueError, "У получателя уже есть запросы"):
            transfer_targets_between_owners(conn, 202, 303)

    def test_authorized_user_and_legacy_target_migration(self):
        conn = connect(":memory:")
        legacy = upsert_target(conn, ProductTarget(nm_id=42, search_query="test"))
        authorize_user(conn, 202, username="member", display_name="Member")
        claim_unowned_targets(conn, 101)

        self.assertEqual(active_targets(conn, owner_chat_id=101)[0].id, legacy.id)
        self.assertEqual(get_authorized_user(conn, 202)["username"], "member")
        self.assertEqual(len(active_authorized_users(conn)), 1)
        self.assertTrue(revoke_user(conn, 202))
        self.assertIsNone(get_authorized_user(conn, 202))

    def test_multiple_invites_are_independent_and_never_expire(self):
        conn = connect(":memory:")
        create_member_invite(conn, "first-invite")
        create_member_invite(conn, "second-invite")

        self.assertTrue(consume_member_invite(conn, "first-invite", 202))
        self.assertFalse(consume_member_invite(conn, "first-invite", 303))
        self.assertTrue(consume_member_invite(conn, "second-invite", 303))

    def test_invite_migration_preserves_existing_marketplace_data(self):
        conn = connect(":memory:")
        target = upsert_target(
            conn,
            ProductTarget(owner_chat_id=101, marketplace="wb", external_id="42", nm_id=42, search_query="test"),
        )
        authorize_user(conn, 202, username="member", display_name="Member")
        conn.execute(
            "insert into position_checks(product_id, query, checked_at, top_json) values (?, ?, ?, ?)",
            (target.id, "test", "2026-09-30T09:00:00+03:00", "[]"),
        )
        conn.commit()

        migrate(conn)

        self.assertEqual(conn.execute("select count(*) from tracked_products").fetchone()[0], 1)
        self.assertEqual(conn.execute("select count(*) from position_checks").fetchone()[0], 1)
        self.assertEqual(len(active_authorized_users(conn)), 1)
        self.assertEqual(conn.execute("select count(*) from member_invites").fetchone()[0], 0)

    def test_migrates_existing_wb_rows(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            create table tracked_products (
              id integer primary key autoincrement,
              nm_id integer,
              sku text not null default '',
              name text not null default '',
              search_query text not null,
              own_supplier_id integer,
              own_supplier_name text not null default '',
              note text not null default '',
              active integer not null default 1,
              created_at text not null default current_timestamp,
              updated_at text not null default current_timestamp
            );
            create unique index idx_tracked_products_nm_id on tracked_products(nm_id) where nm_id is not null;
            insert into tracked_products(nm_id, search_query) values(399568521, 'test');
            """
        )

        migrate(conn)
        row = conn.execute("select marketplace, external_id from tracked_products").fetchone()

        self.assertEqual(row["marketplace"], "wb")
        self.assertEqual(row["external_id"], "399568521")


if __name__ == "__main__":
    unittest.main()
