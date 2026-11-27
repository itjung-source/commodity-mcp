"""
Commodity MCP Server
Provides commodity prices scraped from Trading Economics (single-commodity pages),
Drewry (WCI) and Yahoo Finance (BTC).

Commodities: Gold, BTC, Oil (WTI), Palm Oil, Sugar, Rubber, Coal,
             BDI (Baltic Dry Index), World Container Index, Containerized Freight Index
"""
from __future__ import annotations

import html
import re
import time
from datetime import datetime
from typing import Optional

import requests
import yfinance as yf
from bs4 import BeautifulSoup
from mcp.server.fastmcp import FastMCP

mcp = FastMCP(
    name="Commodity Prices",
    instructions=(
        "Get real-time commodity prices and shipping rates. "
        "Commodities: Gold, BTC, Oil (WTI), Palm Oil, Sugar, Rubber, Coal. "
        "Shipping: BDI (Baltic Dry Index), World Container Index (WCI), Containerized Freight Index (CCFI). "
        "Data sourced from Trading Economics (scraping), Drewry (WCI) and Yahoo Finance (BTC). "
        "Tools: get_commodity_prices (all), get_commodity_price (single by key)."
    ),
)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

COMMODITY_ORDER = [
    "gold", "btc", "oil", "palmoil", "sugar", "rubber", "coal",
    "bdi", "wci", "ccfi",
]

# แต่ละตัวดึงจากหน้าเดี่ยวของ Trading Economics (/commodity/<slug>)
# หมายเหตุ (27/11/2026): หน้ารวม /commodities ไม่มีตารางราคาใน HTML แล้ว
# (โหลดผ่าน JS ที่มี AWS WAF challenge) จึงเลิกใช้หน้ารวม
# หน้าเดี่ยวยังมีราคา/วันที่/day%/month% อยู่ใน meta description แต่ไม่มี week%
TE_COMMODITIES = {
    "gold":    {"slug": "gold",                        "name": "ทอง (Gold)"},
    "oil":     {"slug": "crude-oil",                   "name": "น้ำมัน WTI (Crude Oil)"},
    "sugar":   {"slug": "sugar",                       "name": "น้ำตาล (Sugar)"},
    "coal":    {"slug": "coal",                        "name": "ถ่านหิน (Coal)"},
    "palmoil": {"slug": "palm-oil",                    "name": "น้ำมันปาล์ม (Palm Oil)"},
    "rubber":  {"slug": "rubber",                      "name": "ยางพารา (Rubber)"},
    "bdi":     {"slug": "baltic",                      "name": "ค่าระวางเรือ BDI (Baltic Dry Index)"},
    "ccfi":    {"slug": "containerized-freight-index", "name": "ดัชนีระวางเรือ CCFI",  "unit": "Points"},
}

TE_PAGE_URL = "https://tradingeconomics.com/commodity/{slug}"
# Trading Economics ไม่มี WCI แล้ว -> ดึงจากหน้าประกาศรายสัปดาห์ของ Drewry (ผู้จัดทำดัชนี)
DREWRY_WCI_URL = (
    "https://www.drewry.co.uk/supply-chain-advisors/supply-chain-expertise/"
    "world-container-index-assessed-by-drewry"
)
TE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )
}
CACHE_TTL = 300  # 5 minutes

_cache: dict = {}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _is_fresh(key: str) -> bool:
    entry = _cache.get(key)
    return entry is not None and time.time() - entry["ts"] < CACHE_TTL


def _parse_unit(text: str) -> str:
    m = re.search(r"(USD\s+Cents\s*/\s*\S+|[A-Z]{2,3}[a-z]?/\S+)", text)
    return m.group(0).strip() if m else ""


def _pct(cells: list[str], idx: int) -> Optional[float]:
    try:
        return float(cells[idx].replace("%", "").replace("+", "").replace(",", ""))
    except (ValueError, IndexError):
        return None


def _parse_pct_str(s: str) -> Optional[float]:
    try:
        return float(s.replace("%", "").replace("+", "").replace(",", ""))
    except (ValueError, AttributeError):
        return None


# ---------------------------------------------------------------------------
# Data fetchers
# ---------------------------------------------------------------------------

_TE_DESC_RE = re.compile(
    r"\b(?:to|at)\s+([\d,]+(?:\.\d+)?)\s+(.+?)\s+on\s+([A-Z][a-z]+ \d{1,2}, \d{4})"
    # วันที่ราคาไม่เปลี่ยน TE เขียนว่า "traded flat at X on <date>." ไม่มีวลี % รายวัน
    r"(?:,\s+(up|down)\s+([\d.]+)%\s+from the previous day)?",
)
_TE_MONTH_RE = re.compile(
    r"Over the past month,.*?\bhas\s+(risen|fallen|increased|decreased|climbed|dropped|declined|gained|lost)"
    r"\s+([\d.]+)%",
)
_NEG_WORDS = ("fallen", "decreased", "dropped", "declined", "lost", "fell", "slipped")


def _fetch_te_page(key: str) -> dict:
    """ดึงราคา 1 ตัวจากหน้า tradingeconomics.com/commodity/<slug> (อ่านจาก meta description)."""
    cfg = TE_COMMODITIES[key]
    cache_key = f"te:{key}"
    if _is_fresh(cache_key):
        return _cache[cache_key]["data"]

    try:
        r = requests.get(TE_PAGE_URL.format(slug=cfg["slug"]), headers=TE_HEADERS, timeout=20)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        meta = soup.find("meta", attrs={"name": "description"})
        desc = html.unescape(meta.get("content", "")) if meta else ""

        m = _TE_DESC_RE.search(desc)
        if not m:
            raise ValueError(f"รูปแบบหน้าเว็บเปลี่ยน อ่าน description ไม่ได้: {desc[:120]!r}")

        price = float(m.group(1).replace(",", ""))
        if m.group(4):
            day_pct = float(m.group(5)) * (-1 if m.group(4) == "down" else 1)
        elif re.search(r"\b(?:flat|unchanged|steady)\b", desc[: m.start() + 1], re.I):
            day_pct = 0.0
        else:
            day_pct = None
        try:
            date_str = datetime.strptime(m.group(3), "%B %d, %Y").strftime("%b/%d")
        except ValueError:
            date_str = m.group(3)

        mm = _TE_MONTH_RE.search(desc)
        month_pct = None
        if mm:
            month_pct = float(mm.group(2)) * (-1 if mm.group(1) in _NEG_WORDS else 1)

        data = {
            "key": key,
            "name": cfg["name"],
            "price": price,
            "change_day_pct": day_pct,
            "change_week_pct": None,  # หน้าเดี่ยวของ TE ไม่มี week%
            "change_month_pct": month_pct,
            "unit": cfg.get("unit") or m.group(2).strip(),
            "date": date_str,
            "source": "Trading Economics",
            "updated_at": datetime.utcnow().isoformat() + "Z",
        }
    except Exception as e:
        data = {"key": key, "name": cfg["name"], "error": str(e), "source": "Trading Economics"}

    _cache[cache_key] = {"ts": time.time(), "data": data}
    return data


def _fetch_te() -> dict[str, dict]:
    """ดึงทุกตัวใน TE_COMMODITIES ทีละหน้า (เว้น 1 วินาทีระหว่างหน้า ไม่ยิงถี่)."""
    result: dict[str, dict] = {}
    fetched = False
    for key in TE_COMMODITIES:
        if not _is_fresh(f"te:{key}"):
            if fetched:
                time.sleep(1)
            fetched = True
        result[key] = _fetch_te_page(key)
    return result


_WCI_RE = re.compile(
    r"World Container Index \(WCI\).{0,120}?\b"
    r"(increased|decreased|rose|fell|declined|dropped|climbed|jumped|surged|slipped|grew)\s+"
    r"(?:by\s+)?([\d.]+)%\s+to\s+(?:US)?\$([\d,]+(?:\.\d+)?)\s+per 40ft",
    re.S,
)
_WCI_FLAT_RE = re.compile(
    r"World Container Index \(WCI\).{0,160}?\b(?:remained|was)\s+(?:stable|unchanged|flat|steady)"
    r"\s+at\s+(?:US)?\$([\d,]+(?:\.\d+)?)\s+per 40ft",
    re.S,
)
_WCI_DATE_RE = re.compile(r"assessment for \w+,\s+(\d{1,2} [A-Z][a-z]{2,8} \d{4})")


def _fetch_wci() -> dict:
    """Drewry World Container Index (รายสัปดาห์ ประกาศทุกวันพฤหัส) จากหน้าเว็บของ Drewry."""
    if _is_fresh("wci"):
        return _cache["wci"]["data"]

    name = "ค่าระวาง Container WCI"
    try:
        r = requests.get(DREWRY_WCI_URL, headers=TE_HEADERS, timeout=20)
        r.raise_for_status()
        text = BeautifulSoup(r.text, "html.parser").get_text(" ", strip=True)

        m = _WCI_RE.search(text)
        if m:
            price = float(m.group(3).replace(",", ""))
            week_pct = float(m.group(2)) * (-1 if m.group(1) in _NEG_WORDS else 1)
        else:
            mf = _WCI_FLAT_RE.search(text)
            if not mf:
                raise ValueError("รูปแบบหน้า Drewry เปลี่ยน หาประโยคค่า WCI ไม่เจอ")
            price = float(mf.group(1).replace(",", ""))
            week_pct = 0.0

        date_str = None
        md = _WCI_DATE_RE.search(text)
        if md:
            for fmt in ("%d %b %Y", "%d %B %Y"):
                try:
                    date_str = datetime.strptime(md.group(1), fmt).strftime("%b/%d")
                    break
                except ValueError:
                    pass
            date_str = date_str or md.group(1)

        data = {
            "key": "wci",
            "name": name,
            "price": price,
            "change_day_pct": None,   # WCI เป็นดัชนีรายสัปดาห์
            "change_week_pct": week_pct,
            "change_month_pct": None,
            "unit": "USD/40ft",
            "date": date_str,
            "source": "Drewry",
            "updated_at": datetime.utcnow().isoformat() + "Z",
        }
    except Exception as e:
        data = {"key": "wci", "name": name, "error": str(e), "source": "Drewry"}

    _cache["wci"] = {"ts": time.time(), "data": data}
    return data


def _fetch_btc() -> dict:
    """Get BTC price from Yahoo Finance (not available on TE commodities page)."""
    if _is_fresh("btc"):
        return _cache["btc"]["data"]

    try:
        t = yf.Ticker("BTC-USD")
        hist = t.history(period="1mo")
        if hist.empty:
            raise ValueError("No price data")

        price = round(float(hist["Close"].iloc[-1]), 2)

        def _chg(idx_back: int) -> Optional[float]:
            if len(hist) > idx_back:
                p = float(hist["Close"].iloc[-idx_back - 1])
                return round((price - p) / p * 100, 2) if p else None
            return None

        data = {
            "key": "btc",
            "name": "Bitcoin (BTC)",
            "price": price,
            "change_day_pct": _chg(1),
            "change_week_pct": _chg(5),
            "change_month_pct": round(
                (price - float(hist["Close"].iloc[0])) / float(hist["Close"].iloc[0]) * 100, 2
            ),
            "unit": "USD",
            "date": datetime.utcnow().strftime("%b/%d"),
            "source": "Yahoo Finance",
            "updated_at": datetime.utcnow().isoformat() + "Z",
        }
    except Exception as e:
        data = {"key": "btc", "name": "Bitcoin (BTC)", "error": str(e), "source": "Yahoo Finance"}

    _cache["btc"] = {"ts": time.time(), "data": data}
    return data


def _get_all() -> list[dict]:
    te = _fetch_te()
    result = []
    for key in COMMODITY_ORDER:
        if key == "btc":
            result.append(_fetch_btc())
        elif key == "wci":
            result.append(_fetch_wci())
        else:
            result.append(te.get(key, {"key": key, "error": "not found"}))
    return result


# ---------------------------------------------------------------------------
# MCP Tools
# ---------------------------------------------------------------------------

@mcp.tool()
def get_commodity_prices() -> str:
    """Get real-time prices for all commodities and shipping rates.

    Commodities: Gold, BTC, Oil (WTI), Palm Oil, Sugar, Rubber, Coal
    Shipping: BDI (Baltic Dry Index), WCI (World Container Index), CCFI (Containerized Freight Index)

    Returns price, day%, week%, month% change for each item.
    Cache TTL: 5 minutes.
    """
    items = _get_all()
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"Commodity & Shipping Prices  [{now}]", "=" * 55]

    sections = {
        "Commodities": ["gold", "btc", "oil", "palmoil", "sugar", "rubber", "coal"],
        "Shipping Rates": ["bdi", "wci", "ccfi"],
    }

    item_map = {d["key"]: d for d in items if "key" in d}

    def fmt(v):
        if v is None:
            return "  N/A "
        sign = "+" if v >= 0 else ""
        return f"{sign}{v:.1f}%"

    for section, keys in sections.items():
        lines.append(f"\n[{section}]")
        for key in keys:
            d = item_map.get(key, {"key": key, "error": "not found", "name": key})
            if "error" in d:
                lines.append(f"  {d.get('name', key)}: ERROR")
                continue
            lines.append(
                f"  {d['name']}\n"
                f"    {d['price']:,} {d.get('unit','')}  ({d.get('date','')})\n"
                f"    Day:{fmt(d.get('change_day_pct'))}  "
                f"Week:{fmt(d.get('change_week_pct'))}  "
                f"Month:{fmt(d.get('change_month_pct'))}"
            )

    return "\n".join(lines)


@mcp.tool()
def get_commodity_price(key: str) -> str:
    """Get real-time price for a single commodity or shipping index.

    Args:
        key: One of: gold, btc, oil, palmoil, sugar, rubber, coal, bdi, wci, ccfi

    Returns price, day%, week%, month% change with source and timestamp.
    """
    key = key.lower().strip()

    if key == "btc":
        d = _fetch_btc()
    elif key == "wci":
        d = _fetch_wci()
    elif key in TE_COMMODITIES:
        d = _fetch_te().get(key, {"key": key, "error": "not found"})
    else:
        return f"Unknown key '{key}'. Valid: {', '.join(COMMODITY_ORDER)}"

    if "error" in d:
        return f"ERROR {d.get('name', key)}: {d['error']}"

    def fmt(v):
        if v is None:
            return "N/A"
        sign = "+" if v >= 0 else ""
        return f"{sign}{v:.2f}%"

    return (
        f"{d['name']}\n"
        f"Price:  {d['price']:,} {d.get('unit','')}\n"
        f"Date:   {d.get('date','')}\n"
        f"Day:    {fmt(d.get('change_day_pct'))}\n"
        f"Week:   {fmt(d.get('change_week_pct'))}\n"
        f"Month:  {fmt(d.get('change_month_pct'))}\n"
        f"Source: {d.get('source','')}  |  {d.get('updated_at','')}"
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
