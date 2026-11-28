"""数据采集器 - 基于腾讯股票 HTTP API（稳定可靠，无 SSL 问题）"""
import logging
from abc import ABC, abstractmethod
from datetime import datetime

import httpx

from src.collectors.market_http import TTLCache, market_get
from src.core.cn_symbol import get_cn_prefix
from src.models.market import MarketCode, StockData, IndexData

logger = logging.getLogger(__name__)

# 腾讯股票行情 API（HTTP，GBK 编码）
TENCENT_QUOTE_URL = "http://qt.gtimg.cn/q="

# 东方财富场外基金历史净值 API（腾讯/东财 push2 不支持场外基金）
EASTMONEY_FUND_NAV_URL = "https://api.fund.eastmoney.com/f10/lsjz"
_FUND_NAV_HOST = "api.fund.eastmoney.com"
_FUND_NAV_MIN_INTERVAL_S = 0.05
_FUND_NAV_CACHE_TTL_SEC = 300.0
_FUND_NAV_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://fundf10.eastmoney.com/",
}

# 实时报价短 TTL 缓存 + 按 host 节流:平抑模拟盘/价格提醒每 60s 的批量并发突发。
_QUOTE_HOST = "qt.gtimg.cn"
_QUOTE_MIN_INTERVAL_S = 0.15
_QUOTE_CACHE = TTLCache(default_ttl_sec=5.0)

# 预定义指数
CN_INDICES = [
    ("000001", "上证指数", "sh"),
    ("399001", "深证成指", "sz"),
    ("399006", "创业板指", "sz"),
]


def _tencent_symbol(symbol: str, market: MarketCode = MarketCode.CN) -> str:
    """转换为腾讯 API 格式: sh600519 / sz000001 / hk00700 / usAAPL / bj430047

    规则：
    - 港股：hk{symbol}
      示例：00700（腾讯控股）、03690（美团-W）
    - 美股：us{symbol}
      示例：AAPL（Apple）、NVDA（NVIDIA）
    - A股：
      - 上交所（含 ETF/LOF/B 股 等）：5/6/900 开头 -> sh{symbol}
        示例：600519（贵州茅台）、510300（沪深300ETF）、900901（B股示例）
      - 深交所（主板/中小板/创业板/B 股/ETF 等）：0/1/2/3 开头 -> sz{symbol}
        示例：000001（平安银行）、300750（宁德时代）
      - 北交所：920 开头 或 83/87/88 开头 -> bj{symbol}
        示例：920001（贝特瑞）、836239（诺思兰德）
      - 其他未知前缀，默认归为深市 sz
    """
    if symbol.startswith("hf_"):
        # 外盘期货/商品（如 hf_GC 纽约黄金、hf_OIL 布伦特原油）已是腾讯完整代码，直接透传
        return symbol
    if market == MarketCode.HK:
        # 例如：00700（腾讯控股）→ hk00700，03690（美团-W）→ hk03690
        return f"hk{symbol}"
    if market == MarketCode.US:
        # 例如：AAPL（Apple）→ usAAPL，NVDA（NVIDIA）→ usNVDA
        return f"us{symbol}"
    # CN 市场代码前缀映射（统一函数）
    return get_cn_prefix(symbol) + symbol


def _parse_tencent_line(line: str) -> dict | None:
    """解析腾讯 API 单行响应"""
    if "=\"\"" in line or not line.strip():
        return None
    try:
        _, value = line.split('="', 1)
        value = value.rstrip('";')
        parts = value.split("~")
        if len(parts) < 35:
            return None

        # 解析成交额: parts[35] 格式为 "price/vol/turnover"
        turnover = 0.0
        if "/" in str(parts[35]):
            turnover_parts = parts[35].split("/")
            if len(turnover_parts) >= 3:
                try:
                    turnover = float(turnover_parts[2])
                except (ValueError, IndexError):
                    pass

        def _to_float(value: str | None) -> float | None:
            if value is None:
                return None
            v = str(value).strip()
            if not v:
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        # 处理美股 symbol（如 AAPL.OQ -> AAPL）
        # 注意：指数 symbol 以 . 开头（如 .IXIC, .DJI），需要保留
        symbol = parts[2]
        if "." in symbol and not symbol.startswith("."):
            symbol = symbol.split(".")[0]

        # 腾讯常见字段：
        # - 38=换手率(%)
        # - 39=市盈率(常见为静态/TTM，视市场而定)
        # - 44=流通市值
        # - 45=总市值
        turnover_rate = None
        pe_ratio = None
        if len(parts) > 39:
            turnover_rate = _to_float(parts[38])
            pe_ratio = _to_float(parts[39])

        circulating_market_value = None
        total_market_value = None
        if len(parts) > 45:
            circulating_market_value = _to_float(parts[44])
            total_market_value = _to_float(parts[45])

        # 量比在 parts[49](腾讯行情字段)。价格提醒直接用它,免再拉 K线算 5 日均量。
        volume_ratio = _to_float(parts[49]) if len(parts) > 49 else None

        return {
            "name": parts[1],
            "symbol": symbol,
            "current_price": float(parts[3] or 0),
            "prev_close": float(parts[4] or 0),
            "open_price": float(parts[5] or 0),
            "volume": float(parts[6] or 0),
            "change_amount": float(parts[31] or 0),
            "change_pct": float(parts[32] or 0),
            "high_price": float(parts[33] or 0),
            "low_price": float(parts[34] or 0),
            "turnover": turnover,
            "turnover_rate": turnover_rate,
            "volume_ratio": volume_ratio,
            "pe_ratio": pe_ratio,
            "circulating_market_value": circulating_market_value,
            "total_market_value": total_market_value,
        }
    except (ValueError, IndexError) as e:
        logger.debug(f"解析腾讯行情失败: {e}")
        return None


def _parse_tencent_hf_line(line: str) -> dict | None:
    """解析腾讯外盘期货/商品行情（hf_ 前缀，逗号分隔）。

    字段(逗号分隔): 最新价,涨跌幅%,买价,卖价,最高,最低,时间,昨结,今开,量,持仓,?,日期,名称
    """
    if "=\"\"" in line or not line.strip():
        return None
    try:
        var, value = line.split('="', 1)
        value = value.rstrip('";')
        parts = value.split(",")
        if len(parts) < 9:
            return None

        def _f(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return 0.0

        symbol = var.strip().replace("v_", "", 1)  # v_hf_GC -> hf_GC
        current_price = _f(parts[0])
        prev_close = _f(parts[7])
        return {
            "name": parts[13] if len(parts) > 13 else "",
            "symbol": symbol,
            "current_price": current_price,
            "prev_close": prev_close,
            "open_price": _f(parts[8]),
            "volume": 0.0,
            "change_amount": current_price - prev_close,
            "change_pct": _f(parts[1]),
            "high_price": _f(parts[4]),
            "low_price": _f(parts[5]),
            "turnover": 0.0,
            "turnover_rate": None,
            "volume_ratio": None,
            "pe_ratio": None,
            "circulating_market_value": None,
            "total_market_value": None,
        }
    except (ValueError, IndexError) as e:
        logger.debug(f"解析腾讯外盘行情失败: {e}")
        return None


def _fetch_tencent_quotes(symbols: list[str]) -> list[dict]:
    """批量获取腾讯实时行情(直连 + 按 host 节流 + 退避重试 + 短TTL缓存)。"""
    if not symbols:
        return []
    cache_key = ",".join(symbols)
    cached = _QUOTE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    content = market_get(
        TENCENT_QUOTE_URL + cache_key,
        host_key=_QUOTE_HOST,
        min_interval_s=_QUOTE_MIN_INTERVAL_S,
        timeout=10,
        retries=2,
        parse="content",  # GBK,手动解码
        log_label="腾讯报价",
    )
    if not content:
        return []
    text = (
        content.decode("gbk", errors="ignore")
        if isinstance(content, (bytes, bytearray))
        else str(content)
    )

    results = []
    for line in text.strip().split(";"):
        if not line.strip():
            continue
        if "hf_" in line.split('="', 1)[0]:
            parsed = _parse_tencent_hf_line(line)
        else:
            parsed = _parse_tencent_line(line)
        if parsed and parsed["current_price"] > 0:
            results.append(parsed)
    if results:
        _QUOTE_CACHE.set(cache_key, results)
    return results


def _parse_eastmoney_fund_nav_payload(code: str, payload: dict | None) -> dict | None:
    """把东方财富最新两期单位净值转换为统一行情结构。"""
    if not isinstance(payload, dict) or payload.get("ErrCode") not in (None, 0):
        return None

    data = payload.get("Data") or {}
    raw_rows = data.get("LSJZList") or []
    nav_rows: list[tuple[float, str, float | None]] = []
    for row in raw_rows:
        try:
            nav = float(row.get("DWJZ") or 0)
        except (TypeError, ValueError):
            continue
        if nav <= 0:
            continue
        try:
            change_pct = float(row.get("JZZZL"))
        except (TypeError, ValueError):
            change_pct = None
        nav_rows.append((nav, str(row.get("FSRQ") or ""), change_pct))

    if not nav_rows:
        return None

    current, quote_date, reported_change_pct = nav_rows[0]
    previous = nav_rows[1][0] if len(nav_rows) > 1 else current
    change_amount = current - previous
    change_pct = reported_change_pct
    if change_pct is None:
        change_pct = change_amount / previous * 100 if previous else 0.0

    return {
        "name": "",
        "symbol": code,
        "current_price": round(current, 4),
        "prev_close": round(previous, 4),
        "open_price": round(current, 4),
        "high_price": round(current, 4),
        "low_price": round(current, 4),
        "volume": 0,
        "turnover": 0,
        "change_amount": round(change_amount, 4),
        "change_pct": round(change_pct, 2),
        "turnover_rate": None,
        "volume_ratio": None,
        "pe_ratio": None,
        "circulating_market_value": None,
        "total_market_value": None,
        "quote_date": quote_date,
        "asset_type": "fund",
    }


def _fetch_eastmoney_fund_quotes(symbols: list[str]) -> list[dict]:
    """批量获取场外开放式基金最新单位净值。"""
    if not symbols:
        return []
    normalized_symbols = list(
        dict.fromkeys(str(symbol).strip() for symbol in symbols)
    )
    cache_key = "fund:" + ",".join(sorted(normalized_symbols))
    cached = _QUOTE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    import concurrent.futures

    def _fetch_one(code: str) -> dict | None:
        payload = market_get(
            EASTMONEY_FUND_NAV_URL,
            host_key=_FUND_NAV_HOST,
            params={"fundCode": code, "pageIndex": 1, "pageSize": 2},
            headers=_FUND_NAV_HEADERS,
            min_interval_s=_FUND_NAV_MIN_INTERVAL_S,
            timeout=8,
            retries=1,
            parse="json",
            symbol=code,
            log_label="东方财富基金净值",
        )
        return _parse_eastmoney_fund_nav_payload(code, payload)

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        futures = {
            pool.submit(_fetch_one, symbol): symbol
            for symbol in normalized_symbols
        }
        for future in concurrent.futures.as_completed(futures):
            try:
                item = future.result()
            except Exception as exc:
                logger.debug(
                    "东方财富基金净值获取失败 %s: %s",
                    futures[future],
                    exc,
                )
                item = None
            if item:
                results.append(item)

    if results:
        _QUOTE_CACHE.set(cache_key, results, ttl_sec=_FUND_NAV_CACHE_TTL_SEC)
    return results


class BaseCollector(ABC):
    """数据采集器抽象基类"""

    market: MarketCode

    @abstractmethod
    async def get_index_data(self) -> list[IndexData]:
        ...

    @abstractmethod
    async def get_stock_data(self, symbols: list[str]) -> list[StockData]:
        ...


class AkshareCollector(BaseCollector):
    """基于腾讯 HTTP API 的数据采集器"""

    def __init__(self, market: MarketCode):
        self.market = market

    async def get_index_data(self) -> list[IndexData]:
        if self.market == MarketCode.CN:
            return self._get_cn_index()
        return []

    async def get_stock_data(self, symbols: list[str]) -> list[StockData]:
        if self.market == MarketCode.CN:
            return self._get_cn_stocks(symbols)
        elif self.market == MarketCode.HK:
            return self._get_hk_stocks(symbols)
        elif self.market == MarketCode.US:
            return self._get_us_stocks(symbols)
        return []

    def _get_cn_index(self) -> list[IndexData]:
        tencent_symbols = [f"{prefix}{symbol}" for symbol, _, prefix in CN_INDICES]
        try:
            items = _fetch_tencent_quotes(tencent_symbols)
        except Exception as e:
            logger.error(f"获取 A 股指数失败: {e}")
            return []

        return [
            IndexData(
                symbol=item["symbol"],
                name=item["name"],
                market=MarketCode.CN,
                current_price=item["current_price"],
                change_pct=item["change_pct"],
                change_amount=item["change_amount"],
                volume=item["volume"],
                turnover=item["turnover"],
                timestamp=datetime.now(),
            )
            for item in items
        ]

    def _get_cn_stocks(self, symbols: list[str]) -> list[StockData]:
        tencent_symbols = [_tencent_symbol(s, MarketCode.CN) for s in symbols]
        stock_items = []
        try:
            stock_items = _fetch_tencent_quotes(tencent_symbols)
        except Exception as e:
            logger.error(f"获取 A 股行情失败: {e}")

        # 找出腾讯未返回的 symbol（场外基金腾讯不支持，走东财）
        returned_symbols = {item["symbol"] for item in stock_items}
        missing = [s for s in symbols if s not in returned_symbols]
        fund_items = []
        if missing:
            try:
                fund_items = _fetch_eastmoney_fund_quotes(missing)
                if fund_items:
                    logger.debug(f"东财基金净值获取成功: {len(fund_items)} 只")
            except Exception as e:
                logger.debug(f"东财基金净值获取失败: {e}")

        all_items = stock_items + fund_items
        return [
            StockData(
                symbol=item["symbol"],
                name=item["name"],
                market=MarketCode.CN,
                current_price=item["current_price"],
                change_pct=item["change_pct"],
                change_amount=item["change_amount"],
                volume=item["volume"],
                turnover=item["turnover"],
                open_price=item["open_price"],
                high_price=item["high_price"],
                low_price=item["low_price"],
                prev_close=item["prev_close"],
                timestamp=datetime.now(),
            )
            for item in all_items
        ]

    def _get_hk_stocks(self, symbols: list[str]) -> list[StockData]:
        tencent_symbols = [_tencent_symbol(s, MarketCode.HK) for s in symbols]
        try:
            items = _fetch_tencent_quotes(tencent_symbols)
        except Exception as e:
            logger.error(f"获取港股行情失败: {e}")
            return []

        return [
            StockData(
                symbol=item["symbol"],
                name=item["name"],
                market=MarketCode.HK,
                current_price=item["current_price"],
                change_pct=item["change_pct"],
                change_amount=item["change_amount"],
                volume=item["volume"],
                turnover=item["turnover"],
                open_price=item["open_price"],
                high_price=item["high_price"],
                low_price=item["low_price"],
                prev_close=item["prev_close"],
                timestamp=datetime.now(),
            )
            for item in items
        ]

    def _get_us_stocks(self, symbols: list[str]) -> list[StockData]:
        tencent_symbols = [_tencent_symbol(s, MarketCode.US) for s in symbols]
        try:
            items = _fetch_tencent_quotes(tencent_symbols)
        except Exception as e:
            logger.error(f"获取美股行情失败: {e}")
            return []

        return [
            StockData(
                symbol=item["symbol"],
                name=item["name"],
                market=MarketCode.US,
                current_price=item["current_price"],
                change_pct=item["change_pct"],
                change_amount=item["change_amount"],
                volume=item["volume"],
                turnover=item["turnover"],
                open_price=item["open_price"],
                high_price=item["high_price"],
                low_price=item["low_price"],
                prev_close=item["prev_close"],
                timestamp=datetime.now(),
            )
            for item in items
        ]
