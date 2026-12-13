from __future__ import annotations

import logging
from dataclasses import replace
from typing import Protocol

from .models import PositionAnalysis, ProductTarget, SearchResultItem, utc_now_iso
from .wildberries import WildberriesError
from .yandex_market import YandexMarketError


log = logging.getLogger(__name__)


class SearchClient(Protocol):
    def search(self, query: str, page: int = 1) -> list[SearchResultItem]:
        ...


def normalize_name(value: str) -> str:
    return " ".join(str(value or "").casefold().replace("ё", "е").split())


def target_identity_warning(target: ProductTarget) -> str | None:
    if target.external_id:
        return None
    if target.nm_id:
        return None
    if target.own_supplier_id:
        return "Карточка ищется по ID продавца, а не по ID товара. Если у магазина несколько карточек, позиция может быть неточной."
    if target.own_supplier_name:
        return "Карточка ищется по названию магазина, а не по ID товара. Лучше добавить точный ID карточки."
    return "Не задан ID карточки, ID продавца или название магазина. Свою карточку невозможно надежно найти."


def match_target(item: SearchResultItem, target: ProductTarget) -> tuple[bool, str]:
    if target.external_id or target.nm_id:
        # A known card is matched by its ID only: the same seller (or a similarly
        # named one) has other cards that must not be reported as this one.
        item_ids = {item.external_id, str(item.nm_id or ""), *item.alternate_ids}
        if target.external_id and target.external_id in item_ids:
            return True, "external_id"
        if target.nm_id and item.nm_id == target.nm_id:
            return True, "nm_id"
        return False, ""
    if target.own_supplier_id and item.supplier_id == target.own_supplier_id:
        return True, "supplier_id"
    if target.own_supplier_name:
        left = normalize_name(item.supplier_name)
        right = normalize_name(target.own_supplier_name)
        if left and right and (left == right or right in left or left in right):
            return True, "supplier_name"
    return False, ""


def analyze_target(
    target: ProductTarget,
    client: SearchClient,
    max_pages: int = 10,
    top_limit: int = 5,
) -> PositionAnalysis:
    query = (target.search_query or target.name or str(target.nm_id or "")).strip()
    if not query:
        raise ValueError("У карточки нет поискового запроса.")

    warnings: list[str] = []
    identity_warning = target_identity_warning(target)
    if identity_warning:
        warnings.append(identity_warning)

    top_items: list[SearchResultItem] = []
    own_item: SearchResultItem | None = None
    match_reason = ""
    rank = 0
    seen_items: set[str] = set()
    pages_checked = 0
    page_error = ""

    for page in range(1, max(max_pages, 1) + 1):
        try:
            products = client.search(query, page=page)
        except (WildberriesError, YandexMarketError) as error:
            if page == 1:
                raise
            # Keep the top-5 we already have instead of losing the whole check.
            log.warning("Search page %s failed for target id=%s: %s", page, target.id, error)
            page_error = f"страница {page} не загрузилась ({error})"
            break
        pages_checked = page
        if not products:
            if page > 1:
                pages_checked = page - 1
            break

        for product in products:
            identity = product.identity_key()
            if identity in seen_items:
                continue
            seen_items.add(identity)
            rank += 1
            ranked = replace(product, rank=rank)
            if len(top_items) < top_limit:
                top_items.append(ranked)
            if own_item is None:
                matched, reason = match_target(ranked, target)
                if matched:
                    own_item = ranked
                    match_reason = reason

        if own_item is not None and len(top_items) >= top_limit:
            break

    partial_reason = getattr(client, "partial_reason", None)
    if not page_error and callable(partial_reason):
        page_error = partial_reason(query)

    search_scope = f"за {pages_checked} стр. выдачи"
    scope_formatter = getattr(client, "not_found_scope", None)
    if callable(scope_formatter):
        search_scope = str(scope_formatter(pages_checked, rank))
    incomplete = bool(page_error) and own_item is None
    if incomplete:
        warnings.append(
            f"Выдача проверена не полностью: {page_error}. "
            "Позиция не определена и в историю не записана."
        )
    elif own_item is None:
        warnings.append(f"Своя карточка не найдена {search_scope}.")

    return PositionAnalysis(
        target=target,
        query=query,
        checked_at=utc_now_iso(),
        top_items=top_items,
        own_item=own_item,
        own_position=own_item.rank if own_item else None,
        match_reason=match_reason,
        pages_checked=pages_checked,
        warnings=warnings,
        search_scope=search_scope,
        incomplete=incomplete,
    )
