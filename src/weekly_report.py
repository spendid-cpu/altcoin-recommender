"""주간 요약 텔레그램 (2026-12-06): 매주 일요일 오전 10시(KST) 이후 첫 실행에서 한 번 보낸다.
추천이 멈춰 있는 동안에도(BTC MA20 아래) 지금 상태·재개 조건·이번 주 결과·주식 기록·검증 진행을 한 통으로 본다. 매수 권유가 아니라 기록 요약이다."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiohttp

from src import btc_wave_gate, macro_job, price_tracker, shadow, state_store, stock_scan, telegram_client

KST = ZoneInfo("Asia/Seoul")
SENT_KEY = "weekly_report_week"
SEND_WEEKDAY, SEND_HOUR = 6, 10  # 일요일 10시 이후


def due(now: datetime) -> bool:
    k = now.astimezone(KST)
    return k.weekday() == SEND_WEEKDAY and k.hour >= SEND_HOUR and state_store.get_meta(SENT_KEY) != k.strftime("%G-%V")


def _stop_pct(rows: list[dict]) -> str:
    return f"{sum(1 for r in rows if r['exit']['reason'] == 'stop_loss') / len(rows) * 100:.0f}%" if rows else "—"


def build(now: datetime) -> str:
    k = now.astimezone(KST)
    week_ago = now - timedelta(days=7)
    lines = [f"🗓 주간 요약 · {k:%m-%d}(일) · 알트매크로 추천 + 주식 기록"]
    macro = macro_job.load_cached() or {}
    t = macro.get("trend") or {}
    gate = btc_wave_gate.load() or {}
    if t:
        state = "🟢 추천 가능" if t.get("favorable") else "🔴 신규 추천 멈춤(BTC 일봉 MA20 아래)"
        lines.append(f"\n₿ BTC ${macro.get('price', 0):,.0f} · MA20 ${t.get('ma20', 0):,.0f} · {state}")
        resume = btc_wave_gate.ma20_resume_text(macro)
        if resume:
            lines.append(f"📍 {resume}")
        if gate.get("known"):
            lines.append(f"🌊 작은 파동: {(gate.get('small') or {}).get('label', '-')}" + (" · 신규 추천 보류" if gate.get("blocked") else ""))
    recs = price_tracker.load_recommendations()
    new = [r for r in recs if r["entered_at"] >= week_ago]
    closed = [r for r in recs if r["exit"] and r["exit"]["reason"] != "excluded" and r["exit"]["ended_at"] >= week_ago]
    lines.append(f"\n🪙 이번 주 알트 추천 {len(new)}건 · 종료 {len(closed)}건"
                 + (f" (익절 {sum(1 for r in closed if r['exit']['reason'] in ('take_profit', 'manual_tp'))} · 손절 {sum(1 for r in closed if r['exit']['reason'] == 'stop_loss')}"
                    f" · 평균 {sum(r['exit']['return_pct'] for r in closed) / len(closed):+.1f}%)" if closed else ""))
    since = [r for r in recs if r["exit"] and r["exit"]["reason"] != "excluded" and r["entered_at"] >= datetime(2026, 10, 12, 14, 26, tzinfo=timezone.utc)]
    if since:
        lines.append(f"   지금 규칙(10-12~) 누적 종료 {len(since)}건 · 손절 비율 {_stop_pct(since)} · 평균 {sum(r['exit']['return_pct'] for r in since) / len(since):+.1f}%")
    sh = [s for s in shadow.export() if s["status"] == "closed" and s.get("closed_at") and s["closed_at"] >= week_ago.isoformat()]
    if sh:
        lines.append(f"   막은 추천(그림자) 이번 주 종료 {len(sh)}건 · 손절 {sum(1 for s in sh if s['exit'] == 'stop_loss')}건")
    try:
        ex = stock_scan.export()
    except Exception:
        ex = None
    if ex:
        cur = [r for r in ex["recs"] if r["signal_week"] == ex["week"]]
        st = (ex.get("stats") or {}).get("all") or {}
        lines.append(f"\n🇰🇷 주식 이번 주 후보 {len(cur)}종목" + (f" · 4주 누적 {st['n']}종목 평균 {st['mean'] * 100:+.1f}%" + (f"(시장 대비 {st['excess'] * 100:+.1f}%p)" if st.get("excess") is not None else "") if st.get("n") else ""))
        nxt = (k + timedelta(days=1)).date()  # 다음 주 월요일
        due_rows = []
        for r in ex["recs"]:
            wk = (nxt - datetime.fromisoformat(r["signal_week"]).date()).days // 7
            if 1 <= wk <= stock_scan.SPLIT_WEEKS:
                due_rows.append((wk, r["name"]))
        if due_rows:
            by = {w: [n for ww, n in due_rows if ww == w] for w in sorted({w for w, _ in due_rows})}
            lines.append("   다음 주 3주 분할 매수 대상(가상 기록): " + " · ".join(f"{w}차 {len(ns)}종목({', '.join(ns[:3])}{' 외' if len(ns) > 3 else ''})" for w, ns in by.items()))
        sp = ex.get("split") or {}
        fin = [d for d in sp.get("days", []) if d.get("n_final")]
        if fin:
            lines.append("   3주 분할 7주차 확정: " + " · ".join(f"{'월화수목금'[d['dow']]} {d['final'] * 100:+.1f}%" for d in fin)
                         + (f" · 일시 매수 {sp['lump']['final'] * 100:+.1f}%" if (sp.get("lump") or {}).get("final") is not None else "") + f" ({fin[0]['n_final']}종목)")
    rec_detail = [r for r in recs if r["exit"] and r["exit"]["reason"] != "excluded" and r.get("detail")]
    prog = [("호가·체결", "ob", 100), ("코인베이스", "cbp", 100), ("BTC 지표", "btc_ctx", 100)]
    lines.append("\n🔬 검증 진행: " + " · ".join(f"{name} {sum(1 for r in rec_detail if r['detail'].get(key) is not None)}/{target}" for name, key, target in prog)
                 + f" · 익절 +10% 규칙 {len(since)}/100")
    lines.append("\n대시보드에서 자세히 볼 수 있어요. 매수 권유가 아니라 기록 요약이에요.")
    return "\n".join(lines)


async def maybe_send(session: aiohttp.ClientSession, now: datetime | None = None) -> bool:
    now = now or datetime.now(timezone.utc)
    if not due(now):
        return False
    text = build(now)
    print(text)
    if telegram_client.is_configured():
        await telegram_client.send_message(session, text)
    state_store.set_meta(SENT_KEY, now.astimezone(KST).strftime("%G-%V"))
    return True
