"""백테스트 공통 도구 (2026-12-12): 신호 모집단 재생과 주(週) 블록 부트스트랩.

예전에는 시험할 때마다 임시 폴더에 스크립트·캔들 캐시를 만들었다가 지워져서 매번 30분씩 다시 받았다.
이제 캔들은 사용자 홈의 캐시 폴더(CACHE_DIR, 저장소 밖·git 제외)에 두고, 모집단 정의는 여기 한 곳에서만 고친다.

모집단 = 라이브 규칙의 일봉+4시간 부분을 업비트 4시간봉 마감 T(한국시간)마다 재생:
  일봉 게이트(마지막 마감 일봉 스토RSI 최초 도달/골든크로스), 4시간 게이트(최근 4봉), 일 거래대금 >= config 최소,
  4시간 MA20/50/100/200 중 3% 이내, 최근 18개 4시간 종가 최대 상승 <= 15%, 종목당 3일 쉬기.
  결과: r3 = 이후 18개 4시간봉 종가 수익률(%), stop = 3일 안 저가 -5% 터치, up = 3일 안 고가 +5% 터치. 현재 상장 종목만이라 생존 편향이 있다.
1시간·15분·5분 게이트는 재생하지 않는다(근사).
"""
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import aiohttp  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from aiolimiter import AsyncLimiter  # noqa: E402

from src import config  # noqa: E402
from src.exchanges import binance_client, upbit_client  # noqa: E402
from src.indicators.stoch_rsi import stoch_rsi_all_periods  # noqa: E402
from src.scoring import first_touch_series, golden_cross_series  # noqa: E402

CACHE_DIR = Path(os.environ.get("RESEARCH_CACHE") or (Path.home() / ".altcoin-research-cache"))
UPBIT_DIR = CACHE_DIR / "upbit"
H = 18


async def _fetch(max_age_days: float = 3.0) -> tuple[list[str], pd.DataFrame]:
    """업비트 KRW 알트 일봉 1000개·4시간봉 6200개(약 2.8년)를 캐시에 받아 둔다. max_age_days보다 오래된 파일만 새로 받는다."""
    UPBIT_DIR.mkdir(parents=True, exist_ok=True)
    import time
    async with aiohttp.ClientSession() as s:
        markets = [m for m in await upbit_client.fetch_markets(s) if m != "KRW-BTC" and m not in config.EXCLUDED_MARKETS]
        lim, sem = AsyncLimiter(8, 1), asyncio.Semaphore(4)

        async def one(m):
            fd, f4 = UPBIT_DIR / f"{m}_d.pkl", UPBIT_DIR / f"{m}_4h.pkl"
            fresh = fd.exists() and f4.exists() and time.time() - f4.stat().st_mtime < max_age_days * 86400
            if fresh:
                return
            try:
                async with sem, lim:
                    d = await upbit_client.fetch_candles(s, m, "day", count=1000)
                async with sem, lim:
                    h4 = await upbit_client.fetch_candles(s, m, "4h", count=6200)
                d.to_pickle(fd); h4.to_pickle(f4)
            except Exception as exc:
                print("캔들 받기 실패", m, repr(exc)[:80])
        await asyncio.gather(*(one(m) for m in markets))
        btc = await binance_client.fetch_ohlcv(s, "BTCUSDT", "1d", 1000)
    return markets, btc


def load_daily(market: str) -> pd.DataFrame | None:
    f = UPBIT_DIR / f"{market}_d.pkl"
    if not f.exists():
        return None
    d = pd.read_pickle(f).copy()
    d["t"] = pd.to_datetime(d["time"])
    return d.drop_duplicates("t").sort_values("t").reset_index(drop=True)


def build_population(start: str = "2024-03-15 09:00", end: str | None = None, refresh: bool = True, max_age_days: float = 3.0) -> pd.DataFrame:
    """신호 모집단 DataFrame: T(한국시간), m, day_c(일봉 골든크로스 = 지금 규칙), r3, stop, up, btc_above(신호 시각 BTC 일봉 MA20 위), week(ISO 주)."""
    markets, btc = asyncio.run(_fetch(max_age_days)) if refresh else (sorted({p.name.rsplit("_", 1)[0] for p in UPBIT_DIR.glob("*_4h.pkl")}), None)
    START = pd.Timestamp(start)
    END = pd.Timestamp(end) if end else pd.Timestamp.now().normalize() - pd.Timedelta(days=4)
    rows = []
    for m in markets:
        fd, f4 = UPBIT_DIR / f"{m}_d.pkl", UPBIT_DIR / f"{m}_4h.pkl"
        if not (fd.exists() and f4.exists()):
            continue
        dd, d4 = pd.read_pickle(fd).copy(), pd.read_pickle(f4).copy()
        if len(dd) < 60 or len(d4) < 300:
            continue
        dd["t"] = pd.to_datetime(dd["time"]); d4["t"] = pd.to_datetime(d4["time"])
        dd = dd.drop_duplicates("t").sort_values("t").reset_index(drop=True)
        d4 = d4.drop_duplicates("t").sort_values("t").reset_index(drop=True)
        pdd = stoch_rsi_all_periods(dd["close"])["short"]
        ft_d, gc_d = first_touch_series(pdd["k"]).to_numpy(), golden_cross_series(pdd["k"], pdd["d"]).to_numpy()
        day_close_t = (dd["t"] + pd.Timedelta(days=1)).to_numpy()
        day_val = dd["value"].to_numpy(float)
        p4 = stoch_rsi_all_periods(d4["close"])["short"]
        ft4, gc4 = first_touch_series(p4["k"]).to_numpy(), golden_cross_series(p4["k"], p4["d"]).to_numpy()
        gate4 = pd.Series(ft4 | gc4).astype(float).rolling(4, min_periods=1).max().to_numpy().astype(bool)
        c4, l4, h4 = d4["close"].to_numpy(float), d4["low"].to_numpy(float), d4["high"].to_numpy(float)
        close_t = (d4["t"] + pd.Timedelta(hours=4)).to_numpy()
        gaps = np.full(len(c4), np.nan)
        for p in config.MA_CONFLUENCE_PERIODS:
            ma = pd.Series(c4).rolling(p).mean().to_numpy()
            with np.errstate(invalid="ignore", divide="ignore"):
                gaps = np.fmin(gaps, np.abs(c4 / ma - 1) * 100)
        di = np.searchsorted(day_close_t, close_t, side="right") - 1
        last = pd.Timestamp("1970-01-01")
        for j in range(len(c4)):
            T = pd.Timestamp(close_t[j])
            if T < START or T > END or j + H >= len(c4) or di[j] < 30:
                continue
            i = di[j]
            if not (gate4[j] and (ft_d[i] or gc_d[i])) or day_val[i] < config.MIN_DAILY_TRADE_VALUE_KRW:
                continue
            if np.isnan(gaps[j]) or gaps[j] > config.MA_CONFLUENCE_MAX_GAP_PCT:
                continue
            w = c4[max(0, j - 17): j + 1]
            if w.size >= 2 and (w / np.minimum.accumulate(w)).max() - 1 > config.RUNUP_MAX_PCT / 100:
                continue
            if T - last < pd.Timedelta(days=3):
                continue
            last = T
            e = c4[j]
            rows.append({"T": T, "m": m, "day_c": bool(gc_d[i]), "r3": (c4[j + H] / e - 1) * 100,
                         "stop": float(l4[j + 1: j + H + 1].min() / e - 1 <= -0.05), "up": float(h4[j + 1: j + H + 1].max() / e - 1 >= 0.05)})
    S = pd.DataFrame(rows)
    if btc is not None and len(S):
        S["btc_above"] = btc_above_at(btc, S["T"])
    S["week"] = S["T"].dt.strftime("%G-%V") if len(S) else []
    return S


def btc_above_at(btc: pd.DataFrame, t_kst: pd.Series) -> list[bool]:
    """각 한국시간 시각에 마지막으로 마감된 BTC 일봉 종가가 MA20 위였는지."""
    b = btc.copy()
    b["ma"] = b.close.rolling(20).mean()
    b["above"] = b.close > b.ma
    b["ct"] = b.time + pd.Timedelta(milliseconds=1)
    b = b.dropna(subset=["ma"])
    idx = np.searchsorted(b.ct.to_numpy(), (t_kst - pd.Timedelta(hours=9)).to_numpy(), side="right") - 1
    return [bool(b.above.iloc[k]) if k >= 0 else False for k in idx]


def week_block_ci(df: pd.DataFrame, stat, level: float = 0.95, B: int = 5000, seed: int = 0, week_col: str = "week") -> tuple[float, float]:
    """주(ISO) 블록 부트스트랩 구간. stat(df) -> 숫자."""
    G = {w: g for w, g in df.groupby(week_col)}
    ks = list(G)
    rng = np.random.default_rng(seed)
    vals = [stat(pd.concat([G[ks[p]] for p in rng.choice(len(ks), len(ks))])) for _ in range(B)]
    a = (1 - level) / 2 * 100
    return tuple(np.nanpercentile(vals, [a, 100 - a]))
