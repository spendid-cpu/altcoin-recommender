"""참고 후보 기록 (2026-12-19, 사용자 결정): '이평선 수렴 후 골든크로스' 종목을 매일 일봉 마감 뒤 기록하고 7일 뒤 결과를 시장 평균과 비교해 쌓는다.
추천·알림에는 쓰지 않는다. 백테스트(research/exp_breakout.py C3, 107건)에서 7일 초과수익 +1.71%p였지만 구간 [-1.17,+6.11]이 0을 포함해 근거 없음 —
드문 신호라(최근 1년 약 24건, 한 달 2건꼴) 라이브 TARGET건(약 2년)이 쌓이면 백테스트 107건과 합쳐(약 150건) 같은 기준으로 다시 판정한다.

조건(백테스트 C3와 같음): 마지막 마감 일봉 D에서 (1) 최근 5일 중 하루라도 MA20·60·120 간격(최대/최소-1) <= 3%, (2) D에 MA20이 MA60을 상향 돌파,
(3) 종가 > MA20, 그날 거래대금 >= config.MIN_DAILY_TRADE_VALUE_KRW, 일봉 120개 이상. 같은 종목은 7일 안에 다시 기록하지 않는다.
결과: ret7 = D+7 종가 / D 종가 - 1, base7 = 같은 D에 유동성을 통과한 전 종목의 같은 값 평균(초과수익 = ret7 - base7)."""

import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiohttp
import pandas as pd
from aiolimiter import AsyncLimiter

from src import config, market_breadth, state_store
from src.exchanges import upbit_client

KST = ZoneInfo("Asia/Seoul")
KIND = "ma_conv_gc"
LAST_KEY = "watch_cands_day"
TARGET = 50
COOLDOWN_DAYS = 7
DDL = ("CREATE TABLE IF NOT EXISTS watch_cands (market TEXT NOT NULL, day TEXT NOT NULL, kind TEXT NOT NULL, close REAL, value REAL, "
       "spread REAL, btc_above INTEGER, ret7 REAL, base7 REAL, PRIMARY KEY (market, day, kind))")


def _connect():
    conn = state_store.connect_db()
    conn.execute(DDL)
    return conn


def signal(close: pd.Series) -> tuple[bool, float | None]:
    """마지막 봉에서 조건을 만족하는지와 최근 5일 최소 이평선 간격. close는 오래된 순 일봉 종가."""
    c = close.astype(float).reset_index(drop=True)
    if len(c) < 125:
        return False, None
    ma20, ma60, ma120 = c.rolling(20).mean(), c.rolling(60).mean(), c.rolling(120).mean()
    mas = pd.concat([ma20, ma60, ma120], axis=1)
    spread = (mas.max(axis=1) / mas.min(axis=1) - 1).tail(5).min()
    ok = bool(spread <= 0.03 and ma20.iloc[-1] > ma60.iloc[-1] and ma20.iloc[-2] <= ma60.iloc[-2] and c.iloc[-1] > ma20.iloc[-1])
    return ok, float(spread)


def due(now: datetime) -> bool:
    """한국시간 오전 9시 10분 이후(그날 일봉 마감 직후) 하루 한 번."""
    k = now.astimezone(KST)
    return (k.hour, k.minute) >= (9, 10) and (state_store.get_meta(LAST_KEY) != k.date().isoformat() or market_breadth.export() is None)


async def maybe_run(session: aiohttp.ClientSession, btc_above: bool | None, now: datetime | None = None) -> int:
    """오늘 처리하지 않았으면 전 종목 일봉을 받아 새 후보를 기록하고, 7일이 지난 후보의 결과를 채운다. 새로 기록한 수를 돌려준다."""
    now = now or datetime.now(timezone.utc)
    if not due(now):
        return 0
    markets = [m for m in await upbit_client.fetch_markets(session) if m != "KRW-BTC" and m not in config.EXCLUDED_MARKETS]
    lim, sem = AsyncLimiter(config.UPBIT_RATE_LIMIT_PER_SEC, 1), asyncio.Semaphore(config.UPBIT_CONCURRENCY)

    async def one(m):
        try:
            async with sem, lim:
                return m, await upbit_client.fetch_candles(session, m, "day", count=200)
        except Exception:
            return m, None
    got = {m: d for m, d in await asyncio.gather(*(one(m) for m in markets)) if d is not None and len(d)}
    if len(got) < len(markets) * 0.7:
        print(f"[참고 후보] 일봉 수집 {len(got)}/{len(markets)}종목이라 이번엔 건너뜀")
        return 0
    try:  # 같은 일봉으로 시장 폭도 계산해 둔다 (참고 표시·추천 순간 기록용)
        market_breadth.save(got)
    except Exception as exc:
        print(f"[시장 폭] 계산 실패(건너뜀): {exc!r}")
    conn = _connect()
    added = 0
    try:
        recent = {(m, d) for m, d in conn.execute("SELECT market, day FROM watch_cands WHERE kind = ?", (KIND,))}
        for m, d in got.items():
            day = str(d["time"].iloc[-1])[:10]
            if d["value"].iloc[-1] < config.MIN_DAILY_TRADE_VALUE_KRW:
                continue
            ok, spread = signal(d["close"])
            if not ok or any(mm == m and 0 <= (datetime.fromisoformat(day) - datetime.fromisoformat(dd)).days < COOLDOWN_DAYS for mm, dd in recent):
                continue
            conn.execute("INSERT OR IGNORE INTO watch_cands (market, day, kind, close, value, spread, btc_above) VALUES (?,?,?,?,?,?,?)",
                         (m, day, KIND, float(d["close"].iloc[-1]), float(d["value"].iloc[-1]), spread, None if btc_above is None else int(btc_above)))
            added += 1
        # 7일 결과 채우기: 후보 종목 수익과, 같은 날 유동성 통과 전 종목 평균
        closes = {m: dict(zip((str(t)[:10] for t in d["time"]), d["close"].astype(float))) for m, d in got.items()}
        values = {m: dict(zip((str(t)[:10] for t in d["time"]), d["value"].astype(float))) for m, d in got.items()}
        base_cache: dict[str, float | None] = {}
        for m, day in conn.execute("SELECT market, day FROM watch_cands WHERE kind = ? AND ret7 IS NULL", (KIND,)).fetchall():
            d7 = (datetime.fromisoformat(day) + timedelta(days=7)).date().isoformat()
            c0, c7 = closes.get(m, {}).get(day), closes.get(m, {}).get(d7)
            if c0 is None or c7 is None:
                continue
            if day not in base_cache:
                rets = [cl[d7] / cl[day] - 1 for mm, cl in closes.items()
                        if day in cl and d7 in cl and values[mm].get(day, 0) >= config.MIN_DAILY_TRADE_VALUE_KRW]
                base_cache[day] = sum(rets) / len(rets) if len(rets) >= 30 else None
            conn.execute("UPDATE watch_cands SET ret7 = ?, base7 = ? WHERE market = ? AND day = ? AND kind = ?", (c7 / c0 - 1, base_cache[day], m, day, KIND))
        conn.commit()
    finally:
        conn.close()
    state_store.set_meta(LAST_KEY, now.astimezone(KST).date().isoformat())
    print(f"[참고 후보] 이평선 수렴 골든크로스 새 기록 {added}종목")
    return added


def export(limit: int = 60) -> dict | None:
    conn = state_store.connect_db()
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='watch_cands'").fetchone():
            return None
        rows = conn.execute("SELECT market, day, close, spread, btc_above, ret7, base7 FROM watch_cands WHERE kind = ? ORDER BY day DESC, market", (KIND,)).fetchall()
    finally:
        conn.close()
    recs = [{"market": m, "day": d, "close": c, "spread": s, "btc_above": None if b is None else bool(b), "ret7": r, "base7": bs} for m, d, c, s, b, r, bs in rows]
    done = [r for r in recs if r["ret7"] is not None]
    ex = [r["ret7"] - r["base7"] for r in done if r["base7"] is not None]
    stats = {"n": len(done), "target": TARGET, "mean7": sum(r["ret7"] for r in done) / len(done) if done else None,
             "excess7": sum(ex) / len(ex) if ex else None, "win": sum(r["ret7"] > 0 for r in done) / len(done) if done else None}
    return {"recs": recs[:limit], "total": len(recs), "stats": stats, "backtest": {"n": 107, "excess7": 1.71, "lo": -1.17, "hi": 6.11}}

