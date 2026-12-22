"""대시보드용 JSON(dashboard/dashboard.json)을 만든다.
state.db(후보 상태, 가격 추적, 스캔 기록)와 바이낸스 BTC 일봉을 읽어 dashboard/index.html이 그릴 데이터를 정리한다.

사용법: python scripts/export_dashboard.py [--out 경로]
"""

import argparse
import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiohttp
import pandas as pd

from src import btc_wave_gate, coin_info, coinbase_premium, funnel, watch_candidates, manual_tp, config, cycle, fear_greed, jsonutil, liquidations, macro_calendar, macro_job, market_breadth, orderbook, paper_limit, price_tracker, scan_log, shadow, stock_scan, upbit_extra
from src.btc_trend import days_above_ma, is_trend_favorable
from src.exchanges import binance_client

KST = ZoneInfo("Asia/Seoul")
HORIZONS_HOURS = (1, 4, 24, 72)
MAX_RECOMMENDATIONS = 400  # 성과 집계에 쓰는 전체 추천 수 (오래된 것은 가격 경로를 뺀다)
SERIES_KEPT = 60  # 가격 경로(차트용)를 담는 최근 추천 수
BTC_DAYS_SHOWN = 45
DEFAULT_OUT = Path(__file__).resolve().parent.parent / "dashboard" / "dashboard.json"


async def build_btc(session: aiohttp.ClientSession) -> dict:
    try:
        df = await binance_client.fetch_klines(session, config.BINANCE_SYMBOL, "1d", 260)  # MA120을 표시 기간(45일) 내내 그리려면 165일 이상 필요
        weekly = await binance_client.fetch_klines(session, config.BINANCE_SYMBOL, "1w", 60)  # 주봉 20주 이평 계산용
    except Exception as exc:  # 바이낸스 조회가 실패해도 나머지 화면은 그려야 한다
        return {"error": f"{type(exc).__name__}: {exc}"}

    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    ma20 = df["close"].rolling(20).mean()
    ma20w_all = weekly["close"].rolling(20).mean()
    # 주봉 MA20은 그 주가 마감돼야 값이 나오므로, 일봉 각 날짜 시점에는 '그날까지 마감된 가장 최근 주봉'의
    # 값을 그대로 이어 쓴다(asof) — 미래 정보가 안 섞이게. 한 주 동안은 계단처럼 같은 값이 유지된다.
    weekly_ma = pd.DataFrame({"time": weekly["time"], "ma20w": ma20w_all}).dropna().sort_values("time")
    # 알림·추천 필터는 MA20 기준이고, MA5/MA60/MA120·주봉 MA20은 차트에 참고로만 같이 그린다
    shown = df.assign(
        ma5=df["close"].rolling(5).mean(), ma20=ma20, ma60=df["close"].rolling(60).mean(), ma120=df["close"].rolling(120).mean(),
    ).dropna().tail(BTC_DAYS_SHOWN)
    if not weekly_ma.empty:
        merged = pd.merge_asof(shown[["time"]].sort_values("time"), weekly_ma, on="time", direction="backward")
        shown = shown.assign(ma20w=merged["ma20w"].to_numpy())
    else:
        shown = shown.assign(ma20w=float("nan"))
    return {
        "symbol": config.BINANCE_SYMBOL,
        "favorable": is_trend_favorable(df["close"]),
        "days_above": days_above_ma(df["close"]),
        "hold_days_required": config.BTC_HOLD_DAYS,
        "close": round(float(df["close"].iloc[-1]), 2),
        "prev_close": round(float(df["close"].iloc[-2]), 2),
        "ma20": round(float(ma20.iloc[-1]), 2),
        # 다음 일봉 종가가 이 값(마감된 최근 19일 종가 평균)보다 높으면 MA20 위로 마감한다 = 추천 재개선 (차트 표시용)
        "resume_close": round(float(df["close"].tail(19).mean()), 2),
        "ma20_weekly": round(float(weekly_ma["ma20w"].iloc[-1]), 2) if not weekly_ma.empty else None,
        "last_candle_open": bool(df["time"].iloc[-1] > now),
        "series": [
            {"date": (row.time - pd.Timedelta(seconds=1)).strftime("%Y-%m-%d"), "close": round(float(row.close), 2),
             "ma5": round(float(row.ma5), 2), "ma20": round(float(row.ma20), 2),
             "ma60": round(float(row.ma60), 2), "ma120": round(float(row.ma120), 2),
             "ma20w": None if pd.isna(row.ma20w) else round(float(row.ma20w), 2)}
            for row in shown.itertuples()
        ],
    }


def _nearest_within(snaps: list[tuple[datetime, float]], target: datetime, tolerance: timedelta) -> float | None:
    best = min(snaps, key=lambda s: abs(s[0] - target), default=None)
    if best is None or abs(best[0] - target) > tolerance:
        return None
    return best[1]


def build_recommendations(now: datetime) -> list[dict]:
    """price_history의 진입 기록(is_entry=1) 하나가 '추천' 하나. 이후 스냅샷을 붙여 수익률을 계산한다."""
    out = []
    hz = manual_tp.signals()  # 일봉 고점권 안내가 나간 추천 (수동 익절 추천 표시용)
    for rec in price_tracker.load_recommendations():
        entry_at, entry_price = rec["entered_at"], rec["entry_price"]
        snaps = rec["snaps"]
        last_at, last_price = (snaps[-1] if snaps else (entry_at, entry_price))
        pct = lambda p: round((p / entry_price - 1) * 100, 2) if entry_price else None  # noqa: E731
        # 추천 후 기록된 가격 중 최고·최저 수익률 (카드의 '최고 +N%' 표시용; 오래된 추천은 가격 경로를 덜어내기 전에 여기서 계산한다)
        snap_rets = [v for v in (pct(p) for _, p in snaps) if v is not None]
        peak_pct, trough_pct = (max(snap_rets + [0.0]), min(snap_rets + [0.0])) if snap_rets else (0.0, 0.0)
        horizons = {}
        for hours in HORIZONS_HOURS:
            target = entry_at + timedelta(hours=hours)
            value = None
            if target <= now:
                # 스캔 간격이 들쭉날쭉할 수 있어 허용 오차를 목표 시각의 25%(최소 30분)로 둔다
                tolerance = timedelta(hours=max(0.5, hours * 0.25))
                near = _nearest_within(snaps, target, tolerance)
                value = pct(near) if near is not None else None
            horizons[f"{hours}h"] = value
        age_hours = (now - entry_at).total_seconds() / 3600
        ended = rec["exit"]
        out.append({
            "exit": None if ended is None else {
                "reason": ended["reason"],
                "ended_at": ended["ended_at"].isoformat(),
                "exit_price": ended["exit_price"],
                "return_pct": round(ended["return_pct"], 2),
            },
            "market": rec["market"],
            "entered_at": entry_at.isoformat(),
            "entry_price": entry_price,
            "grade": rec["grade"],
            "score": rec["score"],
            "detail": rec.get("detail"),
            "last_price": last_price,
            "last_at": last_at.isoformat(),
            "return_pct": pct(last_price),
            "peak_pct": peak_pct,
            "trough_pct": trough_pct,
            "strategy": rec["strategy"],
            "high_zone": hz.get((rec["market"], entry_at.isoformat())),  # 일봉 고점권 안내(수동 익절 추천)가 나간 추천
            "horizons": horizons,
            "active": ended is None and age_hours < price_tracker.TRACK_DAYS * 24,
            "series": [[0, 0.0]] + [
                [round((t - entry_at).total_seconds() / 3600, 2), pct(p)] for t, p in snaps
            ],
        })
    out.sort(key=lambda r: r["entered_at"], reverse=True)
    out = out[:MAX_RECOMMENDATIONS]
    for rec in out[SERIES_KEPT:]:  # 오래된 추천은 차트에 안 쓰므로 가격 경로를 덜어 파일을 작게 유지한다
        rec["series"] = []
    return out


TP_SIM_LEVELS = (2, 3, 4, 5, 6, 7, 8, 9, 10)


def build_tp_sim() -> dict:
    """익절선을 X%로 했다면 결과가 어땠을지를 기록된 가격 경로로 다시 계산한다 (성과 탭 '최고 수익별 최종 결과 · 익절선 시뮬레이션').
    종료된 추천(제외 정리 빼고)마다 경로를 시간순으로 따라가서, +X%가 -손절선(config.EXIT_STOP_LOSS_PCT)보다 먼저 오면 X%로 익절, 손절선이 먼저면 손절, 둘 다 안 오고
    기간 만료로 끝났으면 실제 만료 수익률을 쓴다. 가격은 5~15분 간격 기록이라 순간 고점·저점은 빠지고 수수료·슬리피지는 반영하지 않는다.
    추천은 실제 종료 시점까지만 추적되므로, 실제로 익절(예전 +5% 규칙)·수동 익절·BTC 이탈로 끝난 추천은 그 뒤의 경로를 모른다 — 기록된 경로에서 +X%에 닿은 적이 없으면
    X%에서 어떻게 됐을지 알 수 없어 그 X에서는 뺀다(censored 건수로 같이 보여준다)."""
    sl = config.EXIT_STOP_LOSS_PCT if config.EXIT_STOP_LOSS_PCT is not None else 5.0
    recs = [r for r in price_tracker.load_recommendations() if r["exit"] is not None and r["exit"]["reason"] != "excluded" and r["entry_price"]]
    levels = {x: {"n": 0, "censored": 0, "sum": 0.0, "actual_sum": 0.0, "tp": 0, "sl": 0, "exp": 0} for x in TP_SIM_LEVELS}
    for r in recs:
        entry = r["entry_price"]
        path = [(t, (p / entry - 1) * 100) for t, p in sorted(r["snaps"], key=lambda s: s[0])]
        end = r["exit"]["return_pct"]
        t_sl = next((t for t, v in path if v <= -sl), None)
        reason = r["exit"]["reason"]
        for x, acc in levels.items():
            t_tp = next((t for t, v in path if v >= x), None)
            if t_tp is not None and (t_sl is None or t_tp < t_sl):
                res, kind = float(x), "tp"
            elif t_sl is not None or reason == "stop_loss":
                res, kind = -float(sl), "sl"
            elif reason == "expired":
                res, kind = end, "exp"
            else:  # 실제 익절·수동 익절·BTC 이탈 등으로 일찍 끝나 그 뒤 경로를 모른다
                acc["censored"] += 1
                continue
            acc["n"] += 1
            acc["sum"] += res
            acc["actual_sum"] += end
            acc[kind] += 1
    out = []
    for x, a in levels.items():
        n = a["n"]
        out.append({"tp": x, "n": n, "censored": a["censored"], "mean": round(a["sum"] / n, 2) if n else None, "actual_mean": round(a["actual_sum"] / n, 2) if n else None,
                    "tp_n": a["tp"], "sl_n": a["sl"], "exp_n": a["exp"]})
    return {"sl": sl, "closed": len(recs), "levels": out}


def build_summary(recs: list[dict]) -> dict:
    """알트매크로 추천의 요약."""
    recs = [r for r in recs if r["strategy"] == "legacy"]
    summary = {"total": len(recs)}
    for key, label in (("24h", "1d"), ("72h", "3d")):
        values = [r["horizons"][key] for r in recs if r["horizons"].get(key) is not None]
        summary[f"n_{label}"] = len(values)
        summary[f"win_rate_{label}"] = round(sum(1 for v in values if v > 0) / len(values) * 100, 1) if values else None
        summary[f"avg_{label}"] = round(sum(values) / len(values), 2) if values else None
    return summary


def build_candidates(latest_by_market: dict[str, dict]) -> tuple[list[dict], str | None]:
    conn = price_tracker.connect()
    try:
        rows = conn.execute("SELECT market, state_json, updated_at FROM market_state").fetchall()
    finally:
        conn.close()

    candidates = []
    for market, state_json, updated_at in rows:
        state = json.loads(state_json)
        if not state.get("cleared_frames"):
            continue
        rec = latest_by_market.get(market)
        candidates.append({
            "market": market,
            "grade": state.get("grade", "-"),
            "score": state.get("score"),
            "frames": state["cleared_frames"],
            "entry_ready": bool(state.get("entry_ready")),
            "low_15m": bool(state.get("low_15m")),
            "recommendable": bool(state.get("recommendable")),
            "gated": bool(state.get("gated")),
            "low_confirmed": state.get("low_confirmed") or {},  # 일봉·4시간 RSI 저점 확인(골든크로스) 여부
            "low_excluded": bool(state.get("low_excluded")),  # 저점 미확인이라 추천에서 빠진 후보(config.LOW_CONFIRM_MODE)
            "support_price": state.get("support_price"),
            "runup_excluded": bool(state.get("runup_excluded")),
            "recent_runup_pct": state.get("recent_runup_pct"),
            "ma20": state.get("ma20"),
            "above_ma20": bool(state.get("above_ma20")),
            "ma_confluence_excluded": bool(state.get("ma_confluence_excluded")),
            "ma_confluence_gap_pct": state.get("ma_confluence_gap_pct"),
            "current_price": state.get("current_price"),
            "entry_price": rec["entry_price"] if rec else None,
            "entered_at": rec["entered_at"] if rec else None,
            "return_pct": rec["return_pct"] if rec else None,
            "rec_exit": rec["exit"]["reason"] if rec and rec.get("exit") else None,  # 이미 추천한 종목이면 종료 사유(익절 등)
        })
    candidates.sort(key=lambda c: (c["score"] is None, -(c["score"] or 0)))
    last_update = max((r[2] for r in rows), default=None)
    return candidates, last_update


def load_unlocks() -> dict | None:
    """data/unlocks.json(scripts/build_unlocks.py가 만든 토큰 언락 표, 주 1회 갱신). 없거나 깨져 있으면 None."""
    try:
        return json.loads((Path(__file__).resolve().parent.parent / "data" / "unlocks.json").read_text(encoding="utf-8"))
    except Exception:
        return None


def load_sectors() -> dict | None:
    """data/sectors.json(scripts/build_sectors.py가 만든 섹터 분류표). 없거나 깨져 있으면 None."""
    try:
        return json.loads((Path(__file__).resolve().parent.parent / "data" / "sectors.json").read_text(encoding="utf-8"))
    except Exception:
        return None


async def main(out_path: Path) -> None:
    now = datetime.now(timezone.utc)
    async with aiohttp.ClientSession() as session:
        btc = await build_btc(session)

    recs = build_recommendations(now)
    latest_by_market: dict[str, dict] = {}
    for rec in recs:  # recs는 최신순이라 종목별 첫 항목이 가장 최근 추천 (후보 목록은 알트매크로 추천 기준)
        if rec["strategy"] == "legacy":
            latest_by_market.setdefault(rec["market"], rec)
    candidates, state_updated_at = build_candidates(latest_by_market)

    scans = scan_log.recent(30)
    data = {
        "generated_at": now.astimezone(KST).isoformat(),
        "last_scan_at": scans[0]["ran_at"] if scans else state_updated_at,
        "btc": btc,
        "macro": macro_job.load_cached(),  # 비트코인 분석 탭 (스캔이 시간당 한 번 갱신해 둔 저장본)
        "liquidations": liquidations.export((macro_job.load_cached() or {}).get("price")),  # 비트코인 탭 청산 화면(OKX 실제 청산 기록, 참고용)
        "stock": stock_scan.export(),  # 주식 탭(코스피·코스닥 주봉 RSI 과매도 후보 기록, 실험)
        "btc_wave_gate": btc_wave_gate.export(),  # 알트매크로 신규 추천 보류 게이트(BTC 작은 파동 하락) 상태
        "low_confirm_mode": config.LOW_CONFIRM_MODE,  # RSI 저점 확인 규칙: day(일봉만) / both(일봉·4시간) / off
        "btc_filter_mode": config.BTC_FILTER_MODE,  # warn = BTC가 MA20 아래여도 알트매크로 추천 계속(경고만), block = 추천 중단
        "tp_sim": build_tp_sim(),  # 익절선 시뮬레이션(성과 탭): 종료된 추천의 기록된 가격 경로로 다시 계산
        "funnel": funnel.export(),  # 추천 퍼널(단계별 통과 수·제외 사유), 표시 전용
        "shadow": shadow.export(),  # 규칙에 막힌 추천의 그림자 진입과 이후 성과
        "fear_greed": fear_greed.export(),  # 오늘 화면의 공포·탐욕 지수 타일 (참고용)
        "coinbase_premium": coinbase_premium.export(),  # 비트코인 탭 코인베이스 프리미엄 타일 (참고용, 추천 판단에는 안 씀)
        "market_breadth": market_breadth.export(),  # 오늘 탭 '매매 참고 지표'의 시장 폭 (참고용)
        "watch_cands": watch_candidates.export(),  # 참고 후보(이평선 수렴 후 골든크로스) 기록과 7일 결과, 추천에는 안 씀
        "coin_info": coin_info.export(),  # 코인 카드 팝업(주봉 종가·거래대금·RSI)과 시가총액 (참고용)
        "upbit_extra": upbit_extra.export(),  # 체결강도·시장 경고 신호·BTC 김프 (업비트 공개 API, 참고용)
        "orderbook": orderbook.export(),  # 호가창 스냅샷(BTC 벽·바이낸스 근접 호가·추적 종목 쏠림, 참고용)
        "calendar": macro_calendar.export(now),  # 거시경제 일정(참고용, 추천에는 안 씀)
        "candidates": candidates,
        "recommendations": recs,
        "summary": build_summary(recs),
        "scans": scans,
        "track_days": price_tracker.TRACK_DAYS,
        "exit_rules": {
            "take_profit_pct": config.EXIT_TAKE_PROFIT_PCT,
            "stop_loss_pct": config.EXIT_STOP_LOSS_PCT,
            "trail_arm_pct": config.EXIT_TRAIL_ARM_PCT,
            "trail_dd_pct": config.EXIT_TRAIL_DD_PCT,
            "btc_exit": config.BTC_EXIT_ENABLED,
            "track_days": price_tracker.TRACK_DAYS,
        },
        "grade_thresholds": config.SCORE_GRADE_THRESHOLDS,
        "paper_limit": paper_limit.export_rows(),
        "cycle": cycle.load_cached(),
        "sectors": load_sectors(),  # 섹터 탭(코인 테마 분류, 참고용)
        "unlocks": load_unlocks(),  # 사이클·섹터 표와 추천 카드의 토큰 언락(유통량 증가 시점, 참고용)
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(jsonutil.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"대시보드 데이터 저장: {out_path} (후보 {len(candidates)}개, 추천 기록 {len(recs)}건, 스캔 기록 {len(scans)}건)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    asyncio.run(main(args.out))
