"""핵심 계산이 바뀌면 바로 알 수 있게 하는 테스트 (네트워크 없음, 임시 DB). 실행: python -m pytest -q"""
from datetime import date, datetime, timedelta, timezone

import pandas as pd

from src import btc_macro, btc_wave_gate, config, exits, macro_calendar, manual_tp, resume_watch, state_store, stock_scan, telegram_client, weekly_report
from src.scoring import first_touch_series, golden_cross_series
from src import watch_candidates

UTC = timezone.utc


def test_telegram_is_off_in_tests():
    assert not telegram_client.is_configured()
    assert "altcoin-test-" in str(state_store.DB_PATH)


# ---------------------------------------------------------------- 스토캐스틱 신호
def test_first_touch_only_on_crossing_into_oversold():
    k = pd.Series([50, 30, 19, 10, 25, 15])
    assert first_touch_series(k).tolist() == [False, False, True, False, False, True]


def test_golden_cross_needs_recent_oversold():
    # 앞에 평범한 봉을 깔아 둔다 (lookback 창이 찰 때까지는 판정하지 않는다)
    k = pd.Series([60, 55, 50, 30, 15, 12, 18, 40])
    d = pd.Series([62, 58, 52, 35, 20, 16, 16, 20])
    assert golden_cross_series(k, d, from_oversold_lookback=5).tolist()[6]  # 12<16 -> 18>16, 최근 저점권 있음
    assert golden_cross_series(k, d, from_oversold_lookback=1).tolist()[6]  # 돌파한 그 봉의 %K 18 <= 20
    k2 = pd.Series([60, 55, 50, 30, 15, 12, 40]); d2 = pd.Series([62, 58, 52, 35, 20, 16, 20])
    assert golden_cross_series(k2, d2, from_oversold_lookback=5).tolist()[6]  # 느슨한 기준: 최근 5봉에 저점권 있음
    assert not golden_cross_series(k2, d2, from_oversold_lookback=1).tolist()[6]  # 엄격 기준: 돌파 봉 %K 40 > 20


# ---------------------------------------------------------------- 종료 규칙
def _rec(entry=100.0, below=False, hours_ago=1):
    return {"entry_price": entry, "snaps": [], "entered_at": datetime.now(UTC) - timedelta(hours=hours_ago),
            "detail": {"btc_below_ma20": True} if below else {}}


def test_exit_rules():
    now = datetime.now(UTC)
    assert exits.check_exit(_rec(), 94.9, now) == "stop_loss"
    assert exits.check_exit(_rec(), 100 * (1 + config.EXIT_TAKE_PROFIT_PCT / 100) + 0.01, now) == "take_profit"
    assert exits.check_exit(_rec(), 101, now) is None
    assert exits.check_exit(_rec(hours_ago=73), 101, now) == "expired"
    assert exits.check_exit(_rec(), 101, now, btc_filter_on=False) == "btc_exit"
    assert exits.check_exit(_rec(below=True), 101, now, btc_filter_on=False) is None  # 경고 진입 추천은 BTC 이탈 정리 제외


# ---------------------------------------------------------------- BTC 게이트
def test_gate_blocked_modes():
    down = {"direction": "down", "bias": "bear"}
    rebound = {"direction": "down", "bias": "neutral"}
    invalid = {"direction": "down", "bias": "bull"}
    up = {"direction": "up", "bias": "bull"}
    assert btc_macro.gate_blocked(down, "down") and btc_macro.gate_blocked(rebound, "down")
    assert not btc_macro.gate_blocked(invalid, "down") and not btc_macro.gate_blocked(up, "down")
    assert btc_macro.gate_blocked(down, "bear") and not btc_macro.gate_blocked(rebound, "bear")
    assert not btc_macro.gate_blocked(down, "off")


def test_gate_notice_once_and_gap():
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    G = lambda b: {"blocked": b, "known": True, "mode": "down", "small": {"label": "x"}}  # noqa: E731
    assert btc_wave_gate.pending_notice(G(False), t0) is None  # 처음엔 기록만
    assert btc_wave_gate.pending_notice(G(True), t0 + timedelta(minutes=15))
    btc_wave_gate.mark_announced(G(True), t0 + timedelta(minutes=15))
    assert btc_wave_gate.pending_notice(G(False), t0 + timedelta(hours=1)) is None  # 4시간 안
    assert btc_wave_gate.pending_notice(G(False), t0 + timedelta(hours=5))


def test_resume_alert_only_when_near_and_block_mode():
    macro = {"price": 100.0, "trend": {"favorable": False, "resume_close": 102.0}}
    assert (resume_watch.message(macro) is not None) == (config.BTC_FILTER_MODE == "block")
    far = {"price": 100.0, "trend": {"favorable": False, "resume_close": 110.0}}
    assert resume_watch.message(far) is None
    assert resume_watch.message({"price": 100.0, "trend": {"favorable": True, "resume_close": 101.0}}) is None


# ---------------------------------------------------------------- 주식 3주 분할
def test_split_plans_holidays_and_final():
    sig = "2026-09-28"  # 1주차 10-05(월 휴장)~10-09(금 휴장)
    days = pd.bdate_range("2026-10-05", "2026-11-20")
    bars = [[d.date().isoformat(), 100.0 + i] for i, d in enumerate(days) if d.date() not in (date(2026, 10, 5), date(2026, 10, 9))]
    sp = stock_scan.split_plans(bars, sig, date(2026, 11, 21))
    mon, fri = sp["plans"][0], sp["plans"][4]
    assert mon["buys"][0][0] == "2026-10-06"  # 월요일 휴장 -> 그 주 다음 거래일
    assert fri["buys"][0][0] == "2026-10-08"  # 금요일 휴장 -> 직전 거래일
    assert all(isinstance(b, list) for b in mon["buys"]) and mon["final"] is not None
    assert sp["final_at"] == "2026-11-20"


# ---------------------------------------------------------------- 참고 후보
def test_watch_candidate_signal():
    import numpy as np
    flat = [100.0] * 150
    dip = flat[:140] + [99.0, 98.5, 98.0, 97.8, 97.6, 97.5, 97.5, 97.6, 97.8, 104.0]  # 이평선이 붙어 있다가 마지막 날 급등
    assert not watch_candidates.signal(pd.Series(flat))[0]  # 교차 없음
    ok, spread = watch_candidates.signal(pd.Series(dip))
    assert spread is not None and spread <= 0.03
    assert watch_candidates.signal(pd.Series(np.linspace(50, 150, 150)))[0] is False  # 이평선 벌어진 상승 추세 = 수렴 아님
    assert watch_candidates.signal(pd.Series([100.0] * 50))[0] is False  # 이력 부족


# ---------------------------------------------------------------- 기타
def test_calendar_sorted_and_future_covered():
    ats = [e["at"] for e in macro_calendar.EVENTS]
    assert ats == sorted(ats)
    assert ats[-1] >= datetime(2027, 12, 1, tzinfo=macro_calendar.KST)


def test_manual_tp_callback_fits_telegram_limit():
    rec = {"market": "KRW-PIEVERSE", "entered_at": datetime.now(UTC)}
    assert len(manual_tp.callback_data(rec).encode()) <= 64


def test_weekly_report_due_once_per_week():
    sun = datetime(2026, 12, 13, 2, 0, tzinfo=UTC)  # 일요일 11시 KST
    assert weekly_report.due(sun)
    state_store.set_meta(weekly_report.SENT_KEY, "2026-50")
    assert not weekly_report.due(sun)
    assert not weekly_report.due(datetime(2026, 12, 12, 2, 0, tzinfo=UTC))  # 토요일


def test_market_breadth_counts_only_liquid_markets():
    from src import config, market_breadth
    days = pd.date_range("2026-01-01", periods=60).strftime("%Y-%m-%dT09:00:00")

    def df(closes, value):
        return pd.DataFrame({"time": days, "close": closes, "value": [value] * 60})
    big = config.MIN_DAILY_TRADE_VALUE_KRW * 2
    up, down = [100 + i for i in range(60)], [200 - i for i in range(60)]
    got = {f"U{i}": df(up, big) for i in range(6)} | {f"D{i}": df(down, big) for i in range(18)} | {f"X{i}": df(up, 1) for i in range(30)}
    b = market_breadth.from_candles(got)
    assert b["n"] == 24 and b["pct"] == 25.0 and b["tier"] == "mid"  # 거래대금 미달 30종목은 빠진다
    assert market_breadth.from_candles({k: got[k] for k in ("U0", "D0")}) is None  # 종목 수 부족
