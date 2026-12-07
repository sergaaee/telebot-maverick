"""Тикеры инструментов TradFi на биржах, где по ним можно торговать автоматически.

Данные и сигналы режима TradFi идут по рынкам HIP-3 Hyperliquid (dex «xyz»), а торговать можно и на самом Hyperliquid, и на Bybit, Upscale, BloFin и RISEx — там те же активы называются
по-своему. Таблица ниже (подтверждена владельцем, в боевых списках бирж не сверялась: проверка — «Проверить тикеры» на странице, она спрашивает рынки у подключённых счетов):

    инструмент  Hyperliquid     Bybit (linear USDT)   Upscale     BloFin       RISEx
    GOLD        xyz:GOLD        XAUUSDT               XAU         XAU-USDT     XAU/USDC
    SILVER      xyz:SILVER      XAGUSDT               XAG         XAG-USDT     XAG/USDC
    CL (WTI)    xyz:CL          CLUSDT                WTI         CL-USDT      CL/USDC
    SP500       xyz:SP500       SPYUSDT               SP500       SPY-USDT     SPY/USDC (ETF, ≈ 1/10 индекса)
    XYZ100      xyz:XYZ100      — (нет)               NAS100      QQQ-USDT     QQQ/USDC (ETF Nasdaq-100)

Адаптеры биржи принимают символ в виде «БАЗА/USDT:USDT» и сами переводят его в свой: Hyperliquid — «БАЗА/USDC:USDC» (у HIP-3 база — «XYZ-GOLD»: так ccxt называет рынок xyz:GOLD),
Bybit — как есть («XAU/USDT:USDT» — linear-контракт XAUUSDT), Upscale — по базовому активу, BloFin — контракт «БАЗА-USDT» (XAU-USDT; SPY и QQQ — ETF), RISEx — рынок «БАЗА/USDC» (XAU/USDC). Поэтому здесь хранится база. Другое имя можно задать в TRADFI_TICKERS
(«gold:bybit=XAU,upscale=XAU;cl:upscale=WTI»; пустое значение — на этой бирже не торговать: «xyz100:bybit=»)."""
import os

from ..db import is_hl

DEFAULT = {
    "gold": {"hyperliquid": "XYZ-GOLD", "bybit": "XAU", "upscale": "XAU", "blofin": "XAU", "risex": "XAU"},
    "silver": {"hyperliquid": "XYZ-SILVER", "bybit": "XAG", "upscale": "XAG", "blofin": "XAG", "risex": "XAG"},
    "cl": {"hyperliquid": "XYZ-CL", "bybit": "CL", "upscale": "WTI", "blofin": "CL", "risex": "CL"},
    "sp500": {"hyperliquid": "XYZ-SP500", "bybit": "SPY", "upscale": "SP500", "blofin": "SPY", "risex": "SPY"},
    "xyz100": {"hyperliquid": "XYZ-XYZ100", "bybit": None, "upscale": "NAS100", "blofin": "QQQ", "risex": "QQQ"},
}
FAMILIES = ("hyperliquid", "bybit", "upscale", "blofin", "risex")
BYBIT_NAMES = {"XAU": "XAUUSDT", "XAG": "XAGUSDT", "CL": "CLUSDT", "SPY": "SPYUSDT"}


# Где цена контракта того же масштаба, что у Hyperliquid xyz (их можно сравнивать): золото, серебро, нефть — везде; SP500 — на HL и Upscale (у Bybit, BloFin и RISEx SPY — ETF, примерно 1/10 индекса);
# XYZ100 — только на HL (масштаб NAS100 на Upscale не подтверждён, у BloFin и RISEx QQQ — ETF). Там, где сравнивать нельзя, проверка расхождения цен перед входом не делается.
SAME_SCALE = {"gold": FAMILIES, "silver": FAMILIES, "cl": FAMILIES, "sp500": ("hyperliquid", "upscale"), "xyz100": ("hyperliquid",)}


class NoTicker(ValueError):
    """На этой бирже у инструмента нет тикера."""


def family(exchange):
    """Счета Hyperliquid (hyperliquid, hyperliquid2 …) торгуют одни и те же рынки."""
    return "hyperliquid" if is_hl(exchange) else exchange


def parse_overrides(text):
    """«gold:bybit=XAU,upscale=XAU;cl:upscale=WTI» -> {"gold": {"bybit": "XAU", "upscale": "XAU"}, "cl": {...}}; пустое значение — «нет тикера». Непонятные куски пропускаются."""
    out = {}
    for part in (text or "").split(";"):
        name, _, rest = part.partition(":")
        name = name.strip().lower()
        if not name or not rest:
            continue
        for item in rest.split(","):
            ex, eq, base = item.partition("=")
            ex = ex.strip().lower()
            if ex in FAMILIES and eq:
                base = base.strip().upper()
                out.setdefault(name, {})[ex] = base or None
    return out


def table(overrides=None):
    """Полная таблица {инструмент: {семейство биржи: база | None}} с поправками из TRADFI_TICKERS."""
    extra = parse_overrides(os.getenv("TRADFI_TICKERS") if overrides is None else overrides)
    return {name: {**row, **extra.get(name, {})} for name, row in DEFAULT.items()}


def base_of(instrument, exchange, overrides=None):
    row = table(overrides).get(instrument)
    if row is None:
        raise NoTicker(f"для инструмента «{instrument}» нет тикеров на биржах")
    base = row.get(family(exchange))
    if not base:
        raise NoTicker(f"у {instrument.upper()} нет тикера на этой бирже")
    return base


def trade_symbol(instrument, exchange, overrides=None):
    """Символ для адаптера биржи: «XAU/USDT:USDT» (адаптер сам переведёт его в имя рынка биржи)."""
    return f"{base_of(instrument, exchange, overrides)}/USDT:USDT"


def label(instrument, exchange, overrides=None):
    """Тикер так, как его видно на самой бирже (для сообщений и страницы)."""
    base = base_of(instrument, exchange, overrides)
    fam = family(exchange)
    if fam == "hyperliquid":
        return base.replace("XYZ-", "xyz:", 1)
    if fam == "bybit":
        return BYBIT_NAMES.get(base, f"{base}USDT")
    if fam == "blofin":
        return f"{base}-USDT"
    if fam == "risex":
        return f"{base}/USDC"
    return base


def comparable(instrument, exchange):
    """Можно ли сравнивать цену контракта на бирже с ценой Hyperliquid xyz (один масштаб)."""
    return family(exchange) in SAME_SCALE.get(instrument, ())
