"""시장 폭: 업비트 KRW 알트 중 일봉 종가가 자기 20일선 위인 종목 비율(%)과 알트 7일 수익률 중앙값 (2026-12-22).
오늘 탭 '매매 참고 지표' 카드와 추천 순간 기록(detail.breadth)에만 쓴다. 추천 규칙·점수에는 쓰지 않는다 —
백테스트(research/exp_market_state.py, 4,721건)에서 손절률 차이가 우연과 구분되지 않았다(-7.7%p [-26.5,+11.2]).
정의는 백테스트 B1·B3과 같다: 마감된 일봉만, 그날 거래대금 >= config.MIN_DAILY_TRADE_VALUE_KRW, 상장 20일 이상.
일봉은 watch_candidates가 하루 한 번(오전 9시 10분 이후) 전 종목을 받을 때 같이 계산한다."""

import json

import pandas as pd

from src import config, jsonutil, state_store

META_KEY = "market_breadth_json"
HIST_DAYS = 60
MIN_MARKETS = 20
Q_LOW, Q_HIGH = 12.3, 30.2  # 백테스트 신호 시각 기준 3분위 경계


def from_candles(candles: dict[str, pd.DataFrame]) -> dict | None:
    """종목 -> 마감 일봉(오래된 순) 으로 최근 HIST_DAYS일의 시장 폭을 계산한다. 자료가 모자라면 None."""
    parts = []
    for d in candles.values():
        c = d["close"].astype(float).reset_index(drop=True)
        x = pd.DataFrame({"day": d["time"].astype(str).str[:10].to_numpy(), "up": (c > c.rolling(20).mean()).astype(float), "r7": c / c.shift(7) - 1})
        ok = (x.index >= 20) & (d["value"].astype(float).to_numpy() >= config.MIN_DAILY_TRADE_VALUE_KRW)
        parts.append(x[ok])
    if not parts:
        return None
    g = pd.concat(parts).groupby("day")
    t = pd.DataFrame({"pct": g["up"].mean() * 100, "med7": g["r7"].median() * 100, "n": g.size()})
    t = t[t["n"] >= MIN_MARKETS].tail(HIST_DAYS)
    if t.empty:
        return None
    last = t.iloc[-1]
    return {"day": str(t.index[-1]), "pct": round(float(last["pct"]), 1), "med7": round(float(last["med7"]), 2), "n": int(last["n"]),
            "tier": "low" if last["pct"] <= Q_LOW else "high" if last["pct"] >= Q_HIGH else "mid",
            "hist": [[str(day), round(float(v), 1)] for day, v in t["pct"].items()]}


def save(candles: dict[str, pd.DataFrame]) -> dict | None:
    b = from_candles(candles)
    if b:
        state_store.set_meta(META_KEY, jsonutil.dumps(b, ensure_ascii=False, separators=(",", ":")))
        print(f"[시장 폭] {b['day']} 20일선 위 알트 {b['pct']}% ({b['n']}종목)")
    return b


def export() -> dict | None:
    raw = state_store.get_meta(META_KEY)
    return json.loads(raw) if raw else None


def entry_value() -> dict | None:
    """추천 순간에 남길 값(자료가 없으면 None)."""
    b = export()
    return {k: b[k] for k in ("day", "pct", "med7", "tier")} if b else None
