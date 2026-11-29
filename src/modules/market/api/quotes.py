import asyncio
import logging

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from src.platform.marketdata.marketdata_client import md_fund_quote_rows, md_quote_rows
from src.platform.marketdata.models import MarketCode
from src.platform.marketdata.quote_display import daily_quote_fields
from src.platform.persistence.database import get_db
from src.platform.persistence.models import Stock
from sqlalchemy.orm import Session
from src.web.errors import api_error

router = APIRouter()
logger = logging.getLogger(__name__)


class QuoteItem(BaseModel):
    symbol: str = Field(..., description="股票代码")
    market: str = Field(..., description="市场: CN/HK/US")


class QuoteBatchRequest(BaseModel):
    items: list[QuoteItem] = Field(default_factory=list, max_length=500)




def _fund_symbols(db: Session, symbols: list[str]) -> set[str]:
    """从 stocks 表识别场外基金(asset_type=fund)。"""
    if not symbols:
        return set()
    rows = db.query(Stock.symbol).filter(Stock.symbol.in_(symbols), Stock.asset_type == "fund").all()
    return {row[0] for row in rows}


def _parse_market(market: str) -> MarketCode:
    try:
        return MarketCode(market)
    except ValueError:
        raise api_error(400, "market_unsupported", f"不支持的市场: {market}")


def _quote_to_response(symbol: str, market: MarketCode, quote: dict | None) -> dict:
    if not quote:
        return {
            "symbol": symbol,
            "market": market.value,
            "name": None,
            "current_price": None,
            "change_pct": None,
            "change_amount": None,
            "prev_close": None,
            "open_price": None,
            "high_price": None,
            "low_price": None,
            "volume": None,
            "turnover": None,
            "turnover_rate": None,
            "pe_ratio": None,
            "total_market_value": None,
            "circulating_market_value": None,
            **daily_quote_fields(market.value, quote),
        }

    return {
        "symbol": symbol,
        "market": market.value,
        "name": quote.get("name"),
        "current_price": quote.get("current_price"),
        "change_pct": quote.get("change_pct"),
        "change_amount": quote.get("change_amount"),
        "prev_close": quote.get("prev_close"),
        "open_price": quote.get("open_price"),
        "high_price": quote.get("high_price"),
        "low_price": quote.get("low_price"),
        "volume": quote.get("volume"),
        "turnover": quote.get("turnover"),
        "turnover_rate": quote.get("turnover_rate"),
        "pe_ratio": quote.get("pe_ratio"),
        "total_market_value": quote.get("total_market_value"),
        "circulating_market_value": quote.get("circulating_market_value"),
        **daily_quote_fields(market.value, quote),
    }


@router.get("/{symbol}")
async def get_quote(symbol: str, market: str = "CN", db: Session = Depends(get_db)):
    """获取单只股票实时行情"""
    market_code = _parse_market(market)
    if market_code == MarketCode.CN and symbol in _fund_symbols(db, [symbol]):
        rows = await asyncio.to_thread(md_fund_quote_rows, [symbol])
    else:
        rows = await asyncio.to_thread(md_quote_rows, [symbol], market_code.value)
        if market_code == MarketCode.CN and not any((item.get("current_price") or 0) for item in rows):
            try:
                rows = await asyncio.to_thread(md_fund_quote_rows, [symbol]) or rows
            except Exception:
                logger.warning("Fund NAV fallback unavailable", exc_info=True)
    if not rows:
        raise api_error(404, "quote_not_found", "行情不存在")
    quote_map = {item.get("symbol"): item for item in rows}
    quote = quote_map.get(symbol)
    if not quote:
        raise api_error(404, "quote_not_found", "行情不存在")
    return _quote_to_response(symbol, market_code, quote)


@router.post("/batch")
async def get_quotes_batch(payload: QuoteBatchRequest, db: Session = Depends(get_db)):
    """批量获取股票实时行情"""
    if not payload.items:
        return []

    market_items: dict[MarketCode, list[str]] = {}
    for item in payload.items:
        market_code = _parse_market(item.market)
        market_items.setdefault(market_code, []).append(item.symbol)

    quotes_by_market: dict[MarketCode, dict[str, dict]] = {}
    cn_symbols = market_items.get(MarketCode.CN, [])
    fund_symbols = _fund_symbols(db, list(dict.fromkeys(cn_symbols)))
    if fund_symbols:
        market_items[MarketCode.CN] = [s for s in cn_symbols if s not in fund_symbols]
    async def load(market_code, symbols):
        try:
            return market_code, await asyncio.wait_for(
                asyncio.to_thread(md_quote_rows, list(dict.fromkeys(symbols)), market_code.value),
                timeout=15,
            )
        except Exception:
            logger.warning("Batch quotes unavailable for market %s", market_code.value, exc_info=True)
            return market_code, []

    async def load_funds(symbols):
        try:
            return MarketCode.CN, await asyncio.wait_for(
                asyncio.to_thread(md_fund_quote_rows, list(dict.fromkeys(symbols))),
                timeout=15,
            )
        except Exception:
            logger.warning("Fund NAV quotes unavailable", exc_info=True)
            return MarketCode.CN, []

    load_tasks = [load(market, symbols) for market, symbols in market_items.items() if symbols]
    if fund_symbols:
        load_tasks.append(load_funds(list(fund_symbols)))
    for market_code, rows in await asyncio.gather(*load_tasks):
        quotes_by_market.setdefault(market_code, {}).update({item.get("symbol"): item for item in rows})

    # 交易所查不到价的 CN 标的（典型：ETF 联接基金被登记成 etf，实际是场外申购）再走场外基金净值兜底。
    cn_quotes = quotes_by_market.setdefault(MarketCode.CN, {})
    cn_all = list(dict.fromkeys(cn_symbols))
    missing_cn = [
        s for s in cn_all
        if not cn_quotes.get(s) or cn_quotes[s].get("current_price") in (None, 0)
    ]
    if missing_cn:
        try:
            rows = await asyncio.wait_for(
                asyncio.to_thread(md_fund_quote_rows, missing_cn),
                timeout=20,
            )
            for item in rows:
                if item.get("current_price"):
                    cn_quotes[item.get("symbol")] = item
        except Exception:
            logger.warning("Fund NAV fallback unavailable", exc_info=True)

    results = []
    for item in payload.items:
        market_code = _parse_market(item.market)
        quote = quotes_by_market.get(market_code, {}).get(item.symbol)
        results.append(_quote_to_response(item.symbol, market_code, quote))

    return results
