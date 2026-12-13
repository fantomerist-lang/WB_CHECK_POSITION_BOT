"""Single place that turns Config into marketplace clients (used by the bot and the CLI)."""

from __future__ import annotations

from .config import Config
from .wildberries import WildberriesClient
from .yandex_market import YandexMarketClient


def build_wb_client(config: Config) -> WildberriesClient:
    return WildberriesClient(
        dest=config.wb_dest,
        currency=config.wb_currency,
        locale=config.wb_locale,
        timeout=config.request_timeout,
        request_delay_seconds=config.wb_request_delay_seconds,
        request_delay_jitter_seconds=config.wb_request_delay_jitter_seconds,
        retries=config.wb_request_retries,
        rate_limit_cooldown_seconds=config.wb_429_cooldown_seconds,
        proxy_url=config.wb_proxy_url,
        proxy_auth_token=config.wb_proxy_auth_token,
        proxy_insecure_ssl=config.wb_proxy_insecure_ssl,
        reef_api_key=config.reef_api_key,
        reef_api_url=config.reef_api_url,
        reef_country=config.reef_country,
    )


def build_ym_client(config: Config) -> YandexMarketClient:
    return YandexMarketClient(
        region_id=config.ym_region_id,
        timeout=config.ym_request_timeout,
        request_delay_seconds=config.ym_request_delay_seconds,
        request_delay_jitter_seconds=config.ym_request_delay_jitter_seconds,
        retries=config.ym_request_retries,
        proxy_url=config.ym_proxy_url,
        proxy_auth_token=config.ym_proxy_auth_token,
        proxy_insecure_ssl=config.ym_proxy_insecure_ssl,
        enrich_sellers=config.ym_enrich_sellers,
        apify_api_token=config.apify_api_token,
        apify_api_url=config.ym_apify_api_url,
        apify_max_items=config.ym_apify_max_items,
        apify_timeout=config.ym_apify_timeout,
        apify_enrich_products=config.ym_apify_enrich_products,
    )


def uses_position_limit(config: Config, marketplace: str) -> bool:
    """True when search depth is counted in positions (Apify), not in result pages."""
    return marketplace == "ym" and bool(config.apify_api_token)


def search_depth(config: Config, marketplace: str) -> int:
    """The number shown in "not found among the first N ..." captions."""
    if uses_position_limit(config, marketplace):
        return config.ym_apify_max_items
    return config.ym_max_search_pages if marketplace == "ym" else config.wb_max_search_pages
