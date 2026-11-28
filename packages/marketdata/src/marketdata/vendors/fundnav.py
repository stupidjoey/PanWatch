"""东方财富场外基金净值 vendor(本地扩展)。

端点: https://api.fund.eastmoney.com/f10/lsjz 返回最近两期单位净值。
用于 ETF 联接等场外基金,腾讯/新浪行情不支持这类代码。
"""

from __future__ import annotations

import concurrent.futures
import logging
from datetime import date, datetime

from marketdata.http import market_get
from marketdata.symbol import Market, Symbol
from marketdata.types import Quote
from marketdata.vendors.base import QuoteVendor

logger = logging.getLogger(__name__)

_URL = "https://api.fund.eastmoney.com/f10/lsjz"
_HOST = "api.fund.eastmoney.com"
_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://fundf10.eastmoney.com/",
}


def _to_float(value) -> float | None:
    try:
        if value in (None, "", "-"):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_date(value) -> date | None:
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _fetch_one(code: str) -> Quote | None:
    payload = market_get(
        _URL,
        host_key=_HOST,
        params={"fundCode": code, "pageIndex": 1, "pageSize": 2},
        headers=_HEADERS,
        min_interval_s=0.05,
        timeout=8,
        retries=1,
        parse="json",
        symbol=code,
        log_label="东方财富基金净值",
    )
    if not isinstance(payload, dict) or payload.get("ErrCode") not in (None, 0):
        return None
    rows = (payload.get("Data") or {}).get("LSJZList") or []
    nav = None
    prev = None
    quote_date = None
    change_pct = None
    for row in rows:
        value = _to_float(row.get("DWJZ"))
        if value is None or value <= 0:
            continue
        if nav is None:
            nav = value
            change_pct = _to_float(row.get("JZZZL"))
            quote_date = _parse_date(row.get("FSRQ"))
        elif prev is None:
            prev = value
            break
    if nav is None:
        return None
    return Quote(
        symbol=code,
        market=Market.CN,
        current_price=nav,
        prev_close=prev,
        change_pct=change_pct,
        quote_date=quote_date,
    )


class EastmoneyFundNavVendor(QuoteVendor):
    name = "fundnav"
    supports_markets = {Market.CN}

    def fetch(self, symbols: list[Symbol], config: dict) -> list[Quote]:
        codes = list(dict.fromkeys(str(s.code).strip() for s in symbols if str(s.code).strip()))
        if not codes:
            return []
        results: list[Quote] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            futures = [pool.submit(_fetch_one, code) for code in codes]
            for future in concurrent.futures.as_completed(futures):
                try:
                    item = future.result()
                except Exception as exc:  # noqa: BLE001 - vendor 内部逐只容错
                    logger.debug("基金净值获取失败: %s", exc)
                    continue
                if item is not None:
                    results.append(item)
        return results
