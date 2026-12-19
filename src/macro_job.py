"""비트코인 매크로 분석의 조회/캐시/텔레그램 발송.

- 분석(btc_macro.analyse)은 config.MACRO_REFRESH_MINUTES(기본 4분)마다 새로 계산해 state.db(meta)에 JSON으로 저장한다. 대시보드는 이 저장본을 읽는다.
- run()은 pipeline(전체 스캔, 15분)과 tracker_job(추천 종목 추적, 5분) 양쪽에서 다 호출한다 — 알트코인 추천/추적과는
  독립이라 어느 쪽이 불러도 상관없고, 결과적으로 5분마다 갱신된다.
- 매일 config.MACRO_BRIEFING_HOUR(기본 오전 8시, 한국시간) 이후 첫 호출에서 브리핑을 텔레그램으로 한 번 보낸다.
  발송 직전에는 캔들이 오래되지 않게 분석을 새로 계산한다. pipeline/tracker_job이 같은 동시성 그룹이라 동시에
  안 돌기 때문에 이중 발송 걱정은 없다.
- 여기서 나는 오류는 알트코인 스캔을 막으면 안 되므로 run()이 삼킨다.
"""

import asyncio
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import aiohttp
import pandas as pd

from src import btc_context, btc_macro, btc_mvrv, btc_watch, coin_info, coinbase_premium, config, fear_greed, jsonutil, liquidations, macro_calendar, orderbook, state_store, telegram_client, upbit_extra, volume_profile
from src.exchanges import binance_client

KST = ZoneInfo("Asia/Seoul")
MACRO_KEY = "macro_json"
LAST_SENT_KEY = "macro_last_sent_date"
BRIEFING_REFRESH_MINUTES = 10  # 발송 직전에는 이보다 오래된 분석을 쓰지 않는다
WEEKDAY = "월화수목금토일"
STAR = {1: "★", 2: "★★", 3: "★★★", 4: "★★★★", 5: "★★★★★"}
STATE_ICON = {"golden": "🟢", "dead": "🔴", "up": "📈", "down": "📉"}
WAVE_ICON = {"bull": "🟢", "neutral": "🟡", "bear": "🔴"}


# ----------------------------------------------------------------------------- 조회/캐시
async def fetch_4h_long(session: aiohttp.ClientSession, bars: int) -> pd.DataFrame:
    """4시간봉을 bars개(최대 2회 요청) 받는다. 바이낸스는 한 번에 1000개까지라 부족분은 더 과거를 이어서 받는다."""
    recent = await binance_client.fetch_ohlcv(session, config.BINANCE_SYMBOL, "4h", min(bars, 1000))
    if len(recent) >= bars or recent.empty:
        return recent.tail(bars).reset_index(drop=True)
    first_open_ms = int((recent["time"].iloc[0] + pd.Timedelta(milliseconds=1) - pd.Timedelta(hours=4)).timestamp() * 1000)
    older = await binance_client.fetch_ohlcv(
        session, config.BINANCE_SYMBOL, "4h", bars - len(recent), end_time_ms=first_open_ms - 1
    )
    both = pd.concat([older, recent]).drop_duplicates(subset="time").sort_values("time")
    return both.tail(bars).reset_index(drop=True)


async def fetch_weekly(session: aiohttp.ClientSession) -> pd.DataFrame | None:
    """주봉 3년치. 실패해도 나머지 분석은 그대로 돌도록 None으로 돌려준다."""
    try:
        return await binance_client.fetch_ohlcv(session, config.BINANCE_SYMBOL, "1w", btc_macro.WEEKLY_CANDLES + 20)
    except Exception as exc:
        print(f"[매크로] 주봉 조회 실패(주봉 3년 분석만 건너뜀): {type(exc).__name__}: {exc}")
        return None


async def build_macro(session: aiohttp.ClientSession) -> dict:
    day, h4_long, h1, price, week = await asyncio.gather(
        binance_client.fetch_ohlcv(session, config.BINANCE_SYMBOL, "1d", btc_macro.DAILY_CANDLES + 35),  # 1년치 + MA 계산 여유
        fetch_4h_long(session, btc_macro.CANDLES_4H),
        binance_client.fetch_ohlcv(session, config.BINANCE_SYMBOL, "1h", 400),
        binance_client.fetch_price(session, config.BINANCE_SYMBOL),
        fetch_weekly(session),
    )
    macro = btc_macro.analyse(day, h4_long, h1, price, week=week)  # 분석과 차트 모두 최근 6개월 4시간봉
    macro["generated_at"] = datetime.now(timezone.utc).isoformat()
    try:  # 추천 순간 기록용 BTC 지표 상태(일목·MACD·볼린저·파동). 기록 전용이라 계산 문제로 매크로 분석 전체가 실패하면 안 된다
        macro["ctx"] = btc_context.build(day, h4_long, (macro.get("fib") or {}).get("waves"))
    except Exception as exc:
        print(f"[BTC 컨텍스트] 계산 실패(건너뜀): {type(exc).__name__}: {exc}")
    try:  # 거래 매물대(체결 기반)는 참고 표시라 계산 문제로 매크로 분석 전체가 실패하면 안 된다
        macro["profile"] = volume_profile.build(h4_long, price)
    except Exception as exc:
        print(f"[매물대] 계산 실패(건너뜀): {type(exc).__name__}: {exc}")
    try:
        macro["watch"] = btc_watch.analyse(day, h4_long)
    except Exception as exc:  # 관찰 알림 계산 문제로 매크로 분석 전체가 실패하면 안 된다
        print(f"[BTC 관찰] 계산 실패(건너뜀): {type(exc).__name__}: {exc}")
    return macro


def load_cached() -> dict | None:
    raw = state_store.get_meta(MACRO_KEY)
    return json.loads(raw) if raw else None


def _age_minutes(macro: dict, now: datetime) -> float:
    return (now - datetime.fromisoformat(macro["generated_at"])).total_seconds() / 60


async def refresh(session: aiohttp.ClientSession, max_age_minutes: float) -> dict:
    """저장본이 max_age_minutes보다 오래됐거나 없으면 새로 계산해 저장하고, 아니면 저장본을 그대로 돌려준다."""
    now = datetime.now(timezone.utc)
    cached = load_cached()
    if cached and _age_minutes(cached, now) < max_age_minutes:
        return cached
    macro = await build_macro(session)
    state_store.set_meta(MACRO_KEY, jsonutil.dumps(macro, ensure_ascii=False, separators=(",", ":")))
    print(f"[매크로] 분석 갱신: BTC {macro['price']:,.0f} · 지지 {len(macro['fib']['supports'])}구간 · "
          f"저항 {len(macro['fib']['resistances'])}구간")
    return macro


# ----------------------------------------------------------------------------- 텔레그램 메시지
def _fmt(price: float) -> str:
    return f"{price:,.0f}"


def _pivot_day(iso: str) -> str:
    """4시간봉 마감 시각(UTC) -> 그 캔들이 시작된 한국시간 '월-일'."""
    start = pd.Timestamp(iso) - pd.Timedelta(hours=4) + pd.Timedelta(hours=9)
    return start.strftime("%m-%d")


def _members_text(zone: dict) -> str:
    parts = []
    for m in zone["members"]:
        if m["kind"] == "swing":
            continue
        tag = {"large": "큰", "long": "장기"}.get(m["wave"], "작") + (f"{m['ratio']}" if m["kind"] == "ret" else f"확장{m['ratio']}")
        if tag not in parts:
            parts.append(tag)
    if zone.get("swing_count"):
        parts.append(f"반응{zone['swing_count']}회")
    return "·".join(parts)


def _range_text(zone: dict) -> str:
    """겹친 구간은 범위로(79,154~79,499), 근거가 하나뿐이거나 범위가 없으면 한 가격으로."""
    if round(zone["low"]) != round(zone["high"]):
        return f"{_fmt(zone['low'])}~{_fmt(zone['high'])}"
    return _fmt(zone["price"])


def pick_zones(zones: list[dict], limit: int = 4) -> list[dict]:
    """보여줄 구간: 현재가에서 가까운 순으로 겹침 2개 이상(강도 2 이상)을 우선하고, 모자라면 가까운 것으로 최소 2개를 채운다."""
    strong = [z for z in zones if z["strength"] >= 2][:limit]
    if len(strong) >= 2:
        return sorted(strong, key=lambda z: abs(z["distance_pct"]))
    return zones[:max(2, len(strong))]


def _zone_line(z: dict, icon: str) -> str:
    stars = STAR[z["strength"]]
    diamond = " ◆" if z.get("confluence") else ""
    return f"{icon} {_range_text(z)} ({z['distance_pct']:+.1f}%) {stars} {z['strength_label']}{diamond} · {_members_text(z)}"


def _wave_block(name: str, w: dict) -> str:
    arrow = "↗" if w["direction"] == "up" else "↘"
    end_tag = "(진행 중)" if w["end"]["provisional"] else ""
    lo_hi = (f"{_fmt(w['start']['price'])}({_pivot_day(w['start']['time'])}) → "
             f"{_fmt(w['end']['price'])}({_pivot_day(w['end']['time'])}){end_tag}")
    lines = w["lines"]
    return (
        f"{WAVE_ICON[w['bias']]} {name} {arrow} {w['label']}\n"
        f"   {lo_hi}\n"
        f"   0.618 라인 {_fmt(lines['0.618'])} · 0.382 라인 {_fmt(lines['0.382'])}"
    )


def format_briefing(macro: dict, now: datetime) -> str:
    """아침 브리핑 (2026-12-12 정리): 결론(지금 추천이 나오는가·언제 재개되나) -> BTC 핵심 가격대 -> 일정 순으로 짧게.
    자세한 피보나치·스토RSI 표는 대시보드 '비트코인 분석' 탭에 있다."""
    from src import btc_wave_gate, price_tracker  # btc_wave_gate가 macro_job을 import해서 함수 안에서 불러온다
    kst = now.astimezone(KST)
    trend, fib, stoch = macro["trend"], macro["fib"], macro["stoch"]
    lines = [f"🌅 아침 브리핑 · {kst:%m-%d}({WEEKDAY[kst.weekday()]}) {kst:%H:%M}", ""]

    # 1) 오늘의 상태
    lines.append("■ 오늘의 상태")
    gate = btc_wave_gate.load() or {}
    if trend["favorable"]:
        if gate.get("blocked"):
            lines.append(f"🟡 알트 추천 보류 — BTC 작은 파동 {(gate.get('small') or {}).get('label', '하락')}")
            line = btc_wave_gate.unblock_text(gate)
            if line:
                lines.append(f"📍 {line}")
        else:
            lines.append(f"🟢 알트 추천 가능 — BTC 일봉이 MA20 위 {trend['days_above']}일째")
    elif config.BTC_FILTER_MODE == "warn":
        lines.append("⚠️ 알트 추천 경고 모드 — BTC 일봉이 MA20 아래지만 추천은 계속")
    else:
        lines.append("🔴 알트 추천 멈춤 — BTC 일봉이 MA20 아래")
        resume = btc_wave_gate.ma20_resume_text(macro)
        if resume:
            lines.append(f"📍 {resume.replace('BTC 일봉 종가(오전 9시 마감)가 ', '재개: 일봉 종가 ')}")
    active = price_tracker.active_tracked_markets()
    lines.append(f"📋 진행 중 추천 {len(active)}건" + (f" ({', '.join(m.replace('KRW-', '') for m in active[:6])}{' 외' if len(active) > 6 else ''})" if active else ""))
    lines.append("")

    # 2) BTC 핵심
    change = macro.get("change_24h_pct")
    lines.append("■ 비트코인")
    lines.append(f"₿ ${_fmt(macro['price'])}" + (f" (24시간 {change:+.2f}%)" if change is not None else "") + f" · MA20 ${_fmt(trend['ma20'])}")
    sup = pick_zones(fib["supports"], limit=2)[:2]
    res = pick_zones(fib["resistances"], limit=2)[:2]
    if sup:
        lines.append("🟢 가까운 지지 " + " · ".join(f"{_range_text(z)}({z['distance_pct']:+.1f}%){' ' + STAR[z['strength']] if z['strength'] >= 3 else ''}" for z in sup))
    if res:
        lines.append("🔴 가까운 저항 " + " · ".join(f"{_range_text(z)}({z['distance_pct']:+.1f}%){' ' + STAR[z['strength']] if z['strength'] >= 3 else ''}" for z in res))
    waves = fib["waves"]
    lg, sm = waves.get("large"), waves.get("small")
    if lg and sm and lg["start"]["price"] == sm["start"]["price"] and lg["end"]["price"] == sm["end"]["price"]:
        lines.append(f"📐 파동: 큰·작은 모두 {sm['label']} ({_fmt(sm['start']['price'])} → {_fmt(sm['end']['price'])}) · 0.618선 {_fmt(sm['lines']['0.618'])}")
    else:
        for key, name in (("large", "큰"), ("small", "작은")):
            w = waves.get(key)
            if w:
                lines.append(f"📐 {name} 파동: {w['label']} ({_fmt(w['start']['price'])} → {_fmt(w['end']['price'])}) · 0.618선 {_fmt(w['lines']['0.618'])}")
    short = []
    for frame, label in (("day", "일봉"), ("4h", "4시간"), ("1h", "1시간")):
        cell = (stoch["frames"][frame]["cells"] or {}).get("short")
        if cell:
            short.append(f"{label} {STATE_ICON[cell['state']]}{cell['text'].split('(')[0].strip()}")
    if short:
        lines.append("📊 스토RSI 단기: " + " · ".join(short))
    lines.append(f"   {stoch['overall']}")
    lines.append("")

    # 3) 일정
    cal = [l for l in macro_calendar.briefing_lines(now) if l.startswith(("🔔", "▫️"))][:3]
    if cal:
        lines.append("■ 다가오는 미국 일정 (한국시간)")
        lines += cal
        lines.append("")
    lines.append("※ 참고용 정보이고 투자 권유가 아니에요. 피보나치·스토RSI 전체 표는 대시보드 '비트코인 분석' 탭에 있어요.")
    return "\n".join(lines)


def _long_lines(fib_long: dict | None) -> list[str]:
    """장기(일봉 1년) 구간 중 눈에 띄는 것: 현재가에서 가까운 순으로 저항 3곳, 지지 2곳 (강도 3 이상)."""
    if not fib_long:
        return []
    res = [z for z in fib_long["resistances"] if z["strength"] >= 3][:3]
    sup = [z for z in fib_long["supports"] if z["strength"] >= 3][:2]
    if not res and not sup:
        return []
    out = ["🔭 장기 구간 (일봉 1년 · 강도 3 이상 가까운 순)"]
    out += [_zone_line(z, "🔴") for z in res] or ["🔴 (위쪽 강한 저항 없음)"]
    out += [_zone_line(z, "🟢") for z in sup]
    return out


# ----------------------------------------------------------------------------- 관찰 알림
WATCH_MODE_KEY = "btc_watch_mode"
WATCH_OBS_ALERT_KEY = "btc_watch_obs_alert_at"
WATCH_EVENT_KEY = "btc_watch_event_time"
WATCH_OBS_COOLDOWN_HOURS = 24  # %K가 저점권 경계를 오르내려도 관찰 시작 알림이 잦지 않게

WATCH_DISCLAIMER = ("※ 매수 신호가 아니에요. 7년 백테스트에서 투매 직후 매수는 이후 7일 평균 -1.6%, 14일 안 추가 하락이 평균 "
                    "-12.9%로 대체로 바닥이 아니라 하락 중간이었어요. 알트코인 신규 매수는 신중하게 보세요.")


def watch_messages(macro: dict, now: datetime) -> list[str]:
    """상태가 바뀌었을 때만 보낼 관찰 알림 문구들. 마지막으로 알린 상태는 meta에 저장한다."""
    watch = macro.get("watch")
    if not watch:
        return []
    out = []
    ev = watch.get("last_event")
    if ev and watch["mode"] == "capitulation" and state_store.get_meta(WATCH_EVENT_KEY) != ev["time"]:
        frame = "4시간봉" if ev["frame"] == "4h" else "일봉"
        out.append("\n".join([
            "⚠️ 비트코인 투매 관찰 알림",
            f"{frame} {ev['drop_pct']:+.1f}% 급락 · 거래량 평균의 {ev['volume_x']}배 (저점권 관찰 중 발생)",
            f"투매 봉 저가 {_fmt(ev['low'])} · 종가 {_fmt(ev['close'])}",
            WATCH_DISCLAIMER,
        ]))
        state_store.set_meta(WATCH_EVENT_KEY, ev["time"])
    prev = state_store.get_meta(WATCH_MODE_KEY)
    if watch["mode"] == "observing" and prev in (None, "normal"):
        last = state_store.get_meta(WATCH_OBS_ALERT_KEY)
        if not last or (now - datetime.fromisoformat(last)).total_seconds() >= WATCH_OBS_COOLDOWN_HOURS * 3600:
            out.append("\n".join([
                "👀 비트코인 저점권 관찰 시작",
                f"일봉 %K {watch['day_k']} · 4시간 %K {watch['h4_k']} (기준 {watch['threshold']} 이하)",
                "추가 하락이 나올 수 있는 구간이에요. 투매(급락+거래량 급증)가 나오면 다시 알려드려요.",
                WATCH_DISCLAIMER,
            ]))
            state_store.set_meta(WATCH_OBS_ALERT_KEY, now.isoformat())
    state_store.set_meta(WATCH_MODE_KEY, watch["mode"])
    return out


# ----------------------------------------------------------------------------- 스캔에서 호출
def briefing_due(now: datetime) -> bool:
    hour = config.MACRO_BRIEFING_HOUR
    if hour is None:
        return False
    kst = now.astimezone(KST)
    return kst.hour >= hour and state_store.get_meta(LAST_SENT_KEY) != kst.date().isoformat()


async def run(session: aiohttp.ClientSession) -> None:
    """스캔 사이클 앞머리에서 호출: 분석을 갱신하고, 브리핑 시각이 지났으면 텔레그램으로 보낸다."""
    try:  # 실제 청산 기록 수집은 매크로 분석과 별개라 따로 감싼다 (실패해도 나머지는 그대로)
        await liquidations.refresh(session)
    except Exception as exc:
        print(f"[청산] 수집 실패(이번 사이클은 건너뜀): {type(exc).__name__}: {exc}")
    try:  # 호가창(현재 걸려 있는 주문) 스냅샷도 매크로 분석과 별개
        await orderbook.refresh(session)
    except Exception as exc:
        print(f"[호가] 수집 실패(이번 사이클은 건너뜀): {type(exc).__name__}: {exc}")
    try:  # 체결강도·시장 경고·BTC 김프 (업비트 공개 API 참고 정보)
        await upbit_extra.refresh(session)
    except Exception as exc:
        print(f"[업비트 참고] 수집 실패(이번 사이클은 건너뜀): {type(exc).__name__}: {exc}")
    try:  # 공포·탐욕 지수 (오늘 화면 표시와 추천 순간 기록용, 하루 한 번 바뀜)
        await fear_greed.refresh(session)
    except Exception as exc:
        print(f"[공포·탐욕] 수집 실패(이번 사이클은 건너뜀): {type(exc).__name__}: {exc}")
    try:  # 비트코인 MVRV Z-score (추천 순간 기록용, 하루 두 번만 받음)
        await btc_mvrv.refresh(session)
    except Exception as exc:
        print(f"[MVRV] 수집 실패(이번 사이클은 건너뜀): {type(exc).__name__}: {exc}")
    try:  # 코인베이스 프리미엄 (미국 현물 BTC 수요 참고, 추천 순간 기록용·비트코인 탭 표시, 15분에 한 번)
        await coinbase_premium.refresh(session)
    except Exception as exc:
        print(f"[코인베이스 프리미엄] 수집 실패(이번 사이클은 건너뜀): {type(exc).__name__}: {exc}")
    try:  # BTC가 MA20 재개선 3% 안으로 들어오면 하루 한 번 미리 알림
        from src import resume_watch
        await resume_watch.maybe_alert(session, load_cached())
    except Exception as exc:
        print(f"[재개 임박] 실패(무시): {type(exc).__name__}: {exc}")
    try:  # 참고 후보(이평선 수렴 후 골든크로스) 기록 — 하루 한 번 일봉 마감 뒤, 추천·알림에는 안 씀
        from src import watch_candidates
        await watch_candidates.maybe_run(session, ((load_cached() or {}).get("trend") or {}).get("favorable"))
    except Exception as exc:
        print(f"[참고 후보] 실패(다음 실행에 다시 시도): {type(exc).__name__}: {exc}")
    try:  # 주간 요약 텔레그램 (일요일 10시 이후 첫 실행에서 한 번)
        from src import weekly_report
        await weekly_report.maybe_send(session)
    except Exception as exc:
        print(f"[주간 요약] 실패(다음 실행에 다시 시도): {type(exc).__name__}: {exc}")
    try:  # 코인 카드의 주봉 이력·시가총액 (1시간에 한 번, 새 추천 종목은 바로)
        await coin_info.refresh(session)
    except Exception as exc:
        print(f"[코인 참고] 수집 실패(이번 사이클은 건너뜀): {type(exc).__name__}: {exc}")
    try:
        now = datetime.now(timezone.utc)
        due = briefing_due(now)
        macro = await refresh(session, BRIEFING_REFRESH_MINUTES if due else config.MACRO_REFRESH_MINUTES)
        for text in watch_messages(macro, now):
            print(text)
            if telegram_client.is_configured():
                await telegram_client.send_message(session, text)
        if not due:
            return
        text = format_briefing(macro, now)
        print(text)
        if telegram_client.is_configured():
            await telegram_client.send_message(session, text)
            state_store.set_meta(LAST_SENT_KEY, now.astimezone(KST).date().isoformat())
            print("[매크로] 브리핑 발송 완료")
        else:
            print("(텔레그램 미설정 -> 콘솔에만 출력)")
    except Exception as exc:  # 매크로 쪽 문제로 알트코인 스캔이 멈추면 안 된다
        print(f"[매크로] 분석/발송 실패(이번 사이클은 건너뜀): {type(exc).__name__}: {exc}")
