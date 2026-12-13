from __future__ import annotations

import html
import http.client
import json
import math
import random
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from typing import Any

from .models import SearchResultItem, normalize_query
from .wildberries import USER_AGENTS, build_opener


class YandexMarketError(RuntimeError):
    pass


# Extra attempts after a CAPTCHA page, each with another User-Agent.
CAPTCHA_RETRIES = 2

# dami_studio answers NOT_SERVED now and then; the same query usually works a bit later.
NOT_SERVED_RETRIES = 2
NOT_SERVED_PAUSE_SECONDS = 4.5
# A retry is a paid run: don't start one the check deadline is about to cut off.
NOT_SERVED_MIN_RUN_SECONDS = 30.0


APIFY_YANDEX_ENDPOINT = (
    "https://api.apify.com/v2/actors/dami_studio~yandex-market-scraper/"
    "run-sync-get-dataset-items"
)


TRANSIENT_NETWORK_ERRORS = (
    urllib.error.URLError,
    TimeoutError,
    socket.timeout,
    ConnectionError,
    http.client.BadStatusLine,
    http.client.IncompleteRead,
)


class YandexMarketClient:
    def __init__(
        self,
        region_id: int = 213,
        timeout: float = 60.0,
        request_delay_seconds: float = 2.0,
        request_delay_jitter_seconds: float = 3.0,
        retries: int = 4,
        proxy_url: str = "",
        proxy_auth_token: str = "",
        proxy_insecure_ssl: bool = False,
        enrich_sellers: bool = True,
        apify_api_token: str = "",
        apify_api_url: str = APIFY_YANDEX_ENDPOINT,
        apify_max_items: int = 50,
        apify_timeout: float = 240.0,
        apify_enrich_products: bool = True,
    ) -> None:
        self.region_id = int(region_id)
        self.timeout = float(timeout)
        self.request_delay_seconds = max(float(request_delay_seconds or 0), 0.0)
        self.request_delay_jitter_seconds = max(float(request_delay_jitter_seconds or 0), 0.0)
        self.retries = max(int(retries or 1), 1)
        self.proxy_url = str(proxy_url or "")
        self.enrich_sellers = bool(enrich_sellers)
        self.apify_api_token = str(apify_api_token or "").strip()
        self.apify_api_url = str(apify_api_url or APIFY_YANDEX_ENDPOINT).strip()
        self.apify_max_items = max(int(apify_max_items or 1), 1)
        self.apify_timeout = max(float(apify_timeout or 1), 1.0)
        self.apify_enrich_products = bool(apify_enrich_products)
        self.opener = build_opener(
            self.proxy_url,
            insecure_ssl=proxy_insecure_ssl,
            proxy_auth_token=proxy_auth_token,
        )
        self.apify_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._last_request_at = 0.0
        self._seller_cache: dict[int, str] = {}
        self._apify_cache: dict[str, list[SearchResultItem]] = {}
        self._html_cache: dict[tuple[str, int], list[SearchResultItem]] = {}
        self._partial_reasons: dict[str, str] = {}
        self._operation_deadline: float | None = None

    def start_operation(self, timeout_seconds: float) -> None:
        timeout = max(float(timeout_seconds or 0), 0.01)
        self._operation_deadline = time.monotonic() + timeout

    def finish_operation(self) -> None:
        self._operation_deadline = None

    def search(self, query: str, page: int = 1) -> list[SearchResultItem]:
        if self.apify_api_token:
            return self._search_apify(query, page)
        cache_key = (normalize_query(query), page)
        if cache_key in self._html_cache:
            return self._html_cache[cache_key]
        params = {
            "text": query,
            "lr": str(self.region_id),
        }
        if page > 1:
            params["page"] = str(page)
        url = "https://market.yandex.ru/search?" + urllib.parse.urlencode(params)
        raw = self._get_html(url)
        items = parse_yandex_search_html(raw)
        if page == 1 and self.enrich_sellers:
            items = self._enrich_top_sellers(items, limit=5)
        self._html_cache[cache_key] = items
        return items

    def not_found_scope(self, pages_checked: int, items_checked: int) -> str:
        if self.apify_api_token:
            return f"среди первых {items_checked} позиций выдачи"
        return f"за {pages_checked} стр. выдачи"

    def _search_apify(self, query: str, page: int) -> list[SearchResultItem]:
        if page > 1:
            return []
        query_key = normalize_query(query)
        if query_key in self._apify_cache:
            return self._apify_cache[query_key]

        items, codes = self._fetch_apify(query)
        failures = ", ".join(dict.fromkeys(code for code in codes if code and code != "NO_RESULTS"))
        # An empty or blocked run must not be stored as "card not found".
        if not items and (failures or "NO_RESULTS" not in codes):
            raise YandexMarketError(f"Apify не получил выдачу: {failures or 'ни одного товара в ответе'}")
        if failures and len(items) < self.apify_max_items:
            self._partial_reasons[query_key] = failures
            if "NOT_SERVED" in codes:
                return items  # not cached: the next record with this query asks again
        else:
            self._partial_reasons.pop(query_key, None)
        self._apify_cache[query_key] = items
        return items

    def _fetch_apify(self, query: str) -> tuple[list[SearchResultItem], list[str]]:
        """Products and row codes of the best answer, asking again after NOT_SERVED."""
        body = self._apify_request_body(query)
        best: tuple[list[SearchResultItem], list[str]] | None = None
        for attempt in range(NOT_SERVED_RETRIES + 1):
            if attempt:
                self._sleep(NOT_SERVED_PAUSE_SECONDS)
            try:
                payload = self._post_apify_json(body)
            except YandexMarketError:
                if best is None:
                    raise
                break  # keep what an earlier attempt returned
            codes = [apify_diagnostic_code(row) for row in payload]
            items = parse_apify_search_items([row for row, code in zip(payload, codes) if not code])
            clean = bool(items) and set(codes) <= {"", "NO_RESULTS"}
            if best is None or clean or len(items) >= len(best[0]):
                best = (items, codes)
            if "NOT_SERVED" not in codes or len(items) >= self.apify_max_items:
                break
            if not self._has_time_for_retry():
                break
        return best

    def _has_time_for_retry(self) -> bool:
        try:
            remaining = self._remaining_time()
        except YandexMarketError:
            return False
        return remaining is None or remaining > NOT_SERVED_PAUSE_SECONDS + NOT_SERVED_MIN_RUN_SECONDS

    def _apify_request_body(self, query: str) -> dict[str, Any]:
        if "zen-studio" in self.apify_api_url.lower():
            return {
                "query": query,
                "maxItems": self.apify_max_items,
                "enrichProducts": self.apify_enrich_products,
                "includeReviews": False,
                "region": str(self.region_id),
            }
        # dami_studio has no region option. maxItems here is what limits the cost:
        # one query per run keeps the cap per query.
        return {
            "searchQueries": [query],
            "maxItems": self.apify_max_items,
            "sortBy": "relevance",
            "proxyConfiguration": {"useApifyProxy": True},
        }

    def partial_reason(self, query: str) -> str:
        """Why the last Apify answer for this query is shorter than requested, if it is."""
        reason = self._partial_reasons.get(normalize_query(query), "")
        return f"Apify остановился раньше времени ({reason})" if reason else ""

    def _post_apify_json(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        params = urllib.parse.urlencode(
            {
                "timeout": min(max(int(self.apify_timeout), 1), 300),
                "maxChargedDatasetItems": self.apify_max_items,
            }
        )
        separator = "&" if "?" in self.apify_api_url else "?"
        url = f"{self.apify_api_url}{separator}{params}"
        request = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {self.apify_api_token}",
                "Content-Type": "application/json",
                "User-Agent": "marketplace-position-bot/1.0",
            },
        )
        remaining = self._remaining_time()
        timeout = min(self.apify_timeout, remaining) if remaining is not None else self.apify_timeout
        try:
            with self.apify_opener.open(request, timeout=max(timeout, 1.0)) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as error:
            details = error.read().decode("utf-8", errors="replace")
            raise YandexMarketError(
                f"Apify вернул HTTP {error.code}: {apify_error_preview(details)}"
            ) from error
        except TRANSIENT_NETWORK_ERRORS as error:
            raise YandexMarketError(
                "соединение с Apify прервалось; повтори проверку позже, чтобы не запустить платный запрос дважды"
            ) from error

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as error:
            raise YandexMarketError(
                f"Apify вернул ответ не в формате JSON: {apify_error_preview(raw)}"
            ) from error
        if not isinstance(payload, list):
            raise YandexMarketError(
                f"Apify не вернул список товаров: {apify_error_preview(payload)}"
            )
        return [item for item in payload if isinstance(item, dict)]

    def _enrich_top_sellers(self, items: list[SearchResultItem], limit: int) -> list[SearchResultItem]:
        enriched = list(items)
        for index, item in enumerate(enriched[:limit]):
            self._remaining_time()
            if item.supplier_name or not item.supplier_id:
                continue
            cached = self._seller_cache.get(item.supplier_id)
            if cached:
                enriched[index] = replace(item, supplier_name=cached)
                continue
            if not item.url:
                continue
            try:
                detail_html = self._get_html(item.url, captcha_retries=0)
            except YandexMarketError:
                continue
            seller_name = extract_seller_name(detail_html, item.supplier_id)
            if seller_name:
                self._seller_cache[item.supplier_id] = seller_name
                enriched[index] = replace(item, supplier_name=seller_name)
        return enriched

    def _get_html(self, url: str, captcha_retries: int = CAPTCHA_RETRIES) -> str:
        last_error: Exception | None = None
        attempt = 0
        captcha_hits = 0
        user_agent = random.choice(USER_AGENTS)
        while attempt < self.retries:
            attempt += 1
            self._wait_for_slot()
            remaining = self._remaining_time()
            request = urllib.request.Request(
                url,
                headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.7",
                    "Cache-Control": "no-cache",
                    "Referer": "https://market.yandex.ru/",
                    "User-Agent": user_agent,
                },
            )
            try:
                request_timeout = min(self.timeout, remaining) if remaining is not None else self.timeout
                with self.opener.open(request, timeout=max(request_timeout, 0.5)) as response:
                    raw = response.read().decode("utf-8", errors="replace")
                if is_blocked_page(raw):
                    if captcha_hits < captcha_retries:
                        captcha_hits += 1
                        attempt -= 1  # CAPTCHA retries are counted separately
                        user_agent = random.choice([value for value in USER_AGENTS if value != user_agent])
                        self._sleep(5.0 * captcha_hits)
                        continue
                    raise YandexMarketError("Яндекс Маркет вернул страницу проверки (CAPTCHA)")
                return raw
            except urllib.error.HTTPError as error:
                last_error = error
                if error.code in {403, 429, 500, 502, 503, 504} and attempt < self.retries:
                    self._sleep(min(3.0 * attempt, 15.0))
                    continue
                raise YandexMarketError(f"HTTP {error.code}") from error
            except TRANSIENT_NETWORK_ERRORS as error:
                last_error = error
                if attempt < self.retries:
                    self._sleep(min(2.5 * attempt, 10.0))
                    continue
                raise YandexMarketError(f"ошибка сети: {error}") from error
        raise YandexMarketError(str(last_error or "не удалось получить поисковую выдачу"))

    def _wait_for_slot(self) -> None:
        delay = self.request_delay_seconds
        if self.request_delay_jitter_seconds > 0:
            delay += random.uniform(0, self.request_delay_jitter_seconds)
        now = time.monotonic()
        wait_for = delay - (now - self._last_request_at)
        if wait_for > 0:
            self._sleep(wait_for)
        self._last_request_at = time.monotonic()

    def _remaining_time(self) -> float | None:
        if self._operation_deadline is None:
            return None
        remaining = self._operation_deadline - time.monotonic()
        if remaining <= 0:
            raise YandexMarketError("проверка превысила допустимое время и была остановлена")
        return remaining

    def _sleep(self, seconds: float) -> None:
        remaining = self._remaining_time()
        if remaining is None:
            time.sleep(seconds)
            return
        if seconds >= remaining:
            time.sleep(remaining)
            raise YandexMarketError("проверка превысила допустимое время и была остановлена")
        time.sleep(seconds)


def apify_diagnostic_code(row: dict[str, Any]) -> str:
    """Error code of a service row (not a product); empty for product rows."""
    code = str(row.get("errorCode") or "").strip()
    if code:
        return code
    return "UNEXPECTED_ERROR" if row.get("ok") is False else ""


def parse_apify_search_items(rows: list[dict[str, Any]]) -> list[SearchResultItem]:
    positioned: list[tuple[int, int, SearchResultItem]] = []
    seen: set[str] = set()
    for index, row in enumerate(rows):
        id_candidates = unique_text_values(
            row,
            "oskuId",
            "articleNumber",
            "marketSku",
            "sku",
            "modelId",
            "productId",
        )
        url = first_text(row, "productUrl", "canonicalUrl", "url")
        url_id = yandex_id_from_url(url)
        if url_id:
            id_candidates = [url_id, *(value for value in id_candidates if value != url_id)]
        # A card with an unfamiliar URL still occupies its place in the results.
        if not id_candidates and not url:
            continue

        external_id = id_candidates[0] if id_candidates else ""
        identity = external_id or url
        if identity in seen:
            continue
        seen.add(identity)

        seller = first_dict(row, "seller", "shop", "business", "merchant")
        sale_price = parse_market_price(row.get("price"), allow_scaled_units=True)
        old_price = parse_market_price(row.get("oldPrice"), allow_scaled_units=True)
        position = first_int(row, "searchPosition", "position") or index + 1
        item = SearchResultItem(
            rank=position,
            nm_id=first_int(row, "modelId") or 0,
            external_id=external_id,
            alternate_ids=tuple(value for value in id_candidates if value != external_id),
            name=first_text(row, "title", "name", "modelName"),
            brand=first_text(row, "brand"),
            supplier_id=(
                first_int(row, "businessId", "shopId", "supplierId", "vendorId", "sellerId")
                or first_int(seller, "id", "businessId", "shopId")
            ),
            supplier_name=(
                first_text(row, "sellerName", "shopName", "supplierName", "businessName", "merchantName")
                or first_text(seller, "name", "businessName", "shopName")
            ),
            price=old_price or sale_price,
            sale_price=sale_price,
            rating=parse_float(row.get("rating")),
            feedbacks=first_int(row, "reviewCount", "ratingCount"),
            url=url or f"https://market.yandex.ru/card/-/{external_id}",
        )
        positioned.append((position, index, item))

    positioned.sort(key=lambda value: (value[0], value[1]))
    return [item for _, _, item in positioned]


def unique_text_values(item: dict[str, Any], *keys: str) -> list[str]:
    values: list[str] = []
    for key in keys:
        value = first_text(item, key)
        if value and value not in values:
            values.append(value)
    return values


def yandex_id_from_url(url: str) -> str:
    match = re.search(r"/(?:card/[^/?#]+|product--[^/?#]+)/(?P<id>\d+)(?:[/?#]|$)", str(url or ""))
    return match.group("id") if match else ""


def apify_error_preview(value: Any, limit: int = 240) -> str:
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False)
    else:
        text = str(value or "")
    return re.sub(r"\s+", " ", text).strip()[:limit] or "пустой ответ"


def parse_yandex_search_html(raw: str) -> list[SearchResultItem]:
    text = html.unescape(str(raw or "")).replace("\\/", "/")
    if '"pendingCartItem":' not in text and '\\"pendingCartItem\\"' in text:
        text = text.replace('\\"', '"')
    offer_to_osku = extract_offer_to_osku(text)
    seller_names = extract_seller_names(text)
    parsed: list[SearchResultItem] = []
    seen: set[str] = set()

    for item in json_objects_after_marker(text, '"pendingCartItem":'):
        offer_id = first_text(item, "offerId", "wareId")
        product_id = first_int(item, "productId", "modelId")
        sku_id = first_text(item, "skuId", "marketSku")
        external_id = offer_to_osku.get(offer_id) or sku_id or str(product_id or "")
        id_candidates = [
            offer_to_osku.get(offer_id, ""),
            *(first_text(item, key) for key in ("oskuId", "skuId", "marketSku", "productId", "modelId")),
        ]
        alternate_ids = tuple(
            dict.fromkeys(value for value in id_candidates if value and value != external_id)
        )
        identity = offer_id or external_id
        if not identity or identity in seen:
            continue
        seen.add(identity)

        business_id = first_int(item, "businessId", "shopId", "supplierId")
        supplier_name = first_text(
            item,
            "businessName",
            "shopName",
            "sellerName",
            "supplierName",
            "vendorName",
        )
        if not supplier_name:
            for key in ("businessId", "shopId", "supplierId"):
                supplier_name = seller_names.get(first_int(item, key) or 0, "")
                if supplier_name:
                    break

        price = parse_market_price(item.get("price"), allow_scaled_units=True)
        url = find_product_url(text, external_id, offer_id)
        parsed.append(
            SearchResultItem(
                rank=0,
                nm_id=product_id or 0,
                external_id=external_id,
                alternate_ids=alternate_ids,
                name=first_text(item, "name", "title", "productName"),
                brand=first_text(item, "brand", "vendor"),
                supplier_id=business_id,
                supplier_name=supplier_name,
                price=price,
                sale_price=price,
                rating=parse_float(item.get("rating") or item.get("ratingValue")),
                feedbacks=first_int(item, "reviewCount", "opinions", "ratingCount"),
                url=url,
            )
        )
    return parsed


def json_objects_after_marker(text: str, marker: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    values: list[dict[str, Any]] = []
    cursor = 0
    while True:
        marker_pos = text.find(marker, cursor)
        if marker_pos < 0:
            break
        start = text.find("{", marker_pos + len(marker))
        if start < 0:
            break
        try:
            value, end = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            cursor = start + 1
            continue
        if isinstance(value, dict):
            values.append(value)
        cursor = start + max(end, 1)
    return values


def extract_offer_to_osku(text: str) -> dict[str, str]:
    """Pair each oskuId with the closest offerId before or after it.

    The window now overlaps neighbouring cards, so an offerId from the same JSON
    object always beats one separated by a brace, and then distance decides.
    """
    best: dict[str, tuple[tuple[bool, int], str]] = {}
    for match in re.finditer(r'"oskuId"\s*:\s*"?(\d+)"?', text):
        start = max(match.start() - 900, 0)
        window = text[start : match.start() + 900]
        anchor = match.start() - start
        candidates = []
        for offer in re.finditer(r'"offerId"\s*:\s*"([^"\\]+)"', window):
            between = window[min(anchor, offer.start()) : max(anchor, offer.start())]
            crosses_object = "{" in between or "}" in between
            candidates.append(((crosses_object, abs(offer.start() - anchor)), offer.group(1)))
        if not candidates:
            continue
        score, offer_id = min(candidates)
        if offer_id not in best or score < best[offer_id][0]:
            best[offer_id] = (score, match.group(1))
    return {offer_id: osku for offer_id, (_, osku) in best.items()}


def extract_seller_names(text: str) -> dict[int, str]:
    result: dict[int, str] = {}
    name_keys = r'(?:businessName|shopName|sellerName|supplierName|shopTitle)'
    direct_pattern = re.compile(
        rf'"businessId"\s*:\s*"?(\d+)"?[^{{}}]{{0,700}}?"{name_keys}"\s*:\s*"((?:\\.|[^"\\])*)"'
    )
    reverse_pattern = re.compile(
        rf'"{name_keys}"\s*:\s*"((?:\\.|[^"\\])*)"[^{{}}]{{0,700}}?"businessId"\s*:\s*"?(\d+)"?'
    )
    for match in direct_pattern.finditer(text):
        result[int(match.group(1))] = decode_json_text(match.group(2))
    for match in reverse_pattern.finditer(text):
        result[int(match.group(2))] = decode_json_text(match.group(1))

    for seller_id, name in extract_seller_blocks(text).items():
        result.setdefault(seller_id, name)

    for match in re.finditer(r'"businessId"\s*:\s*"?(\d+)"?', text):
        business_id = int(match.group(1))
        if business_id in result:
            continue
        window = text[match.start() : match.start() + 900]
        name = extract_name_from_window(window)
        if name:
            result[business_id] = name
    return result


def extract_seller_blocks(text: str) -> dict[int, str]:
    """Read shop names from standalone shop/business JSON blocks and collections.

    A bare "id" + "name" pair is trusted only inside such a block: elsewhere it is
    usually a product or a category.
    """
    result: dict[int, str] = {}

    def remember(value: dict[str, Any], key_id: str = "") -> None:
        name = first_text_value(value, "name", "shopName", "businessName")
        if not name:
            return
        ids = [first_int(value, key) for key in ("id", "businessId", "shopId")]
        if key_id.isdigit():
            ids.append(int(key_id))
        for seller_id in ids:
            if seller_id:
                result.setdefault(seller_id, name)

    container = r'"(?:shop|shops|business|businesses|seller|supplier)"\s*:\s*(?=\{)'
    decoder = json.JSONDecoder()
    for match in re.finditer(container, text):
        try:
            value, _ = decoder.raw_decode(text, match.end())
        except json.JSONDecodeError:
            continue
        if not isinstance(value, dict):
            continue
        remember(value)
        for key, nested in value.items():
            if isinstance(nested, dict):
                remember(nested, str(key))

    entity = r'\{[^{}]*"entity"\s*:\s*"(?:shop|business|supplier)"[^{}]*\}'
    for match in re.finditer(entity, text):
        try:
            remember(json.loads(match.group(0)))
        except json.JSONDecodeError:
            continue
    return result


def first_text_value(item: dict[str, Any], *keys: str) -> str:
    """Like first_text, but ignores nested objects instead of stringifying them."""
    for key in keys:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return clean_text(value)
    return ""


def first_dict(item: dict[str, Any], *keys: str) -> dict[str, Any]:
    for key in keys:
        value = item.get(key)
        if isinstance(value, dict):
            return value
    return {}


def extract_seller_name(text: str, business_id: int) -> str:
    names = extract_seller_names(html.unescape(text).replace("\\/", "/"))
    if business_id in names:
        return names[business_id]
    visible = re.search(r'Продавец.{0,800}?>([^<>]{2,100})<', text, flags=re.IGNORECASE | re.DOTALL)
    return clean_text(visible.group(1)) if visible else ""


def extract_name_from_window(window: str) -> str:
    keys = ("businessName", "shopName", "sellerName", "supplierName", "shopTitle")
    for key in keys:
        match = re.search(rf'"{key}"\s*:\s*"((?:\\.|[^"\\])*)"', window)
        if not match:
            continue
        cleaned = decode_json_text(match.group(1))
        if cleaned:
            return cleaned
    return ""


def decode_json_text(value: str) -> str:
    try:
        decoded = json.loads(f'"{value}"')
    except json.JSONDecodeError:
        decoded = value
    return clean_text(decoded)


def find_product_url(text: str, external_id: str, offer_id: str) -> str:
    if external_id:
        pattern = rf'((?:https://market\.yandex\.ru)?/card/[^"\s<>]+/{re.escape(external_id)}[^"\s<>]*)'
        match = re.search(pattern, text)
        if match:
            url = match.group(1).replace("&amp;", "&")
            return url if url.startswith("http") else "https://market.yandex.ru" + url
    if external_id:
        params = {"do-waremd5": offer_id} if offer_id else {}
        suffix = "?" + urllib.parse.urlencode(params) if params else ""
        return f"https://market.yandex.ru/product--/{external_id}{suffix}"
    return "https://market.yandex.ru/"


# pendingCartItem reports rubles * 10_000_000 (30390000000 is 3 039 ₽). The
# threshold is 10 ₽ in those units and far above any real price in rubles.
SCALED_PRICE_DIVISOR = 10_000_000
SCALED_PRICE_THRESHOLD = 100_000_000


def parse_market_price(raw: Any, allow_scaled_units: bool = False) -> float | None:
    """Return a price in rubles from a number, a "10 470 ₽" string or a price dict."""
    if isinstance(raw, dict):
        for key in ("value", "current", "discount", "price", "amount"):
            parsed = parse_market_price(raw.get(key), allow_scaled_units)
            if parsed is not None:
                return parsed
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        raw = _number_from_price_text(raw)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    if allow_scaled_units and value >= SCALED_PRICE_THRESHOLD:
        value /= SCALED_PRICE_DIVISOR
    return value


def _number_from_price_text(text: str) -> str | None:
    compact = re.sub(r"\s+", "", text)  # \s also matches non-breaking and thin spaces
    if not compact or "%" in compact or compact.startswith(("-", "−")):
        return None
    match = re.search(r"\d+(?:[.,]\d+)*(?:[eE]\+?\d+)?", compact)
    if not match:
        return None
    number = match.group(0)
    if "," in number and "." in number:
        thousands = "," if number.rfind(".") > number.rfind(",") else "."
        number = number.replace(thousands, "")
    elif re.fullmatch(r"\d{1,3}(?:,\d{3})+", number):
        number = number.replace(",", "")
    return number.replace(",", ".")


def first_text(item: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = item.get(key)
        if value not in (None, ""):
            return clean_text(value)
    return ""


def first_int(item: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        try:
            value = int(item.get(key))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def parse_float(raw: Any) -> float | None:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", html.unescape(str(value or ""))).strip()


def is_blocked_page(raw: str) -> bool:
    lower = str(raw or "").lower()
    markers = (
        "showcaptcha",
        "smart-captcha",
        "подтвердите, что запросы отправляли вы",
        "<title>ой!</title>",
    )
    return any(marker in lower for marker in markers)
