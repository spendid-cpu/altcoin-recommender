"""'추천 재개 임박' 알림 (2026-12-12): BTC 필터가 꺼져 있는 동안(멈춤 모드), 현재가가 MA20 재개선(다음 일봉 종가가 넘어야 할 값)의
NEAR_PCT% 안으로 들어오면 한국 날짜당 한 번 텔레그램으로 미리 알린다. 재개 자체는 일봉 종가(오전 9시 마감)로 판단하므로 장중에 넘어도 아직 재개가 아니다."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import aiohttp

from src import config, state_store, telegram_client

KST = ZoneInfo("Asia/Seoul")
SENT_KEY = "resume_near_alert_day"
NEAR_PCT = 3.0


def message(macro: dict | None) -> str | None:
    """보낼 문구(조건이 아니면 None)."""
    from src import btc_wave_gate  # btc_wave_gate가 macro_job을 import해서 함수 안에서 불러온다
    t = (macro or {}).get("trend") or {}
    price, x = (macro or {}).get("price"), t.get("resume_close")
    if config.BTC_FILTER_MODE != "block" or t.get("favorable") or not price or not x:
        return None
    gap = (x / price - 1) * 100
    if gap > NEAR_PCT:
        return None
    where = "이미 재개선 위예요 — 오전 9시 일봉 종가가 이 위에서 마감하면 추천이 다시 나와요" if gap <= 0 else f"재개선까지 {gap:.1f}% 남았어요"
    return (f"⏳ 알트 추천 재개 임박\nBTC ${price:,.0f} · 재개선 ${x:,.0f} {btc_wave_gate.krw_text(x)}— {where}.\n"
            "장중에 넘어도 일봉 종가로 판단해요. 재개되면 따로 알려드려요.")


async def maybe_alert(session: aiohttp.ClientSession, macro: dict | None, now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    text = message(macro)
    day = now.astimezone(KST).date().isoformat()
    if not text or state_store.get_meta(SENT_KEY) == day:
        return False
    print(text)
    if telegram_client.is_configured():
        await telegram_client.send_message(session, text)
    state_store.set_meta(SENT_KEY, day)
    return True
