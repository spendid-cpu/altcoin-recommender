"""시장 상태 지표 5가지가 추천 신호의 손절률을 가르나 — 사전 등록 단일 실행 (2026-12-22, 사용자 요청: 매매에 참고할 만한 지표 추천).
기각된 것(BTC 추세·과열 신호, 종목 변동폭·거래대금·상대 강도, 펀딩비·미결제약정·프리미엄·DVOL, 공포탐욕, 돌파 조건)은 다시 시험하지 않는다.

[모집단] population.build_population의 일봉 골든크로스(day_c) 신호, 2024-04-15 이후.
[지표] 신호 시각에 이미 마감된 마지막 일봉(한국시간 9시)까지만 쓴다. 알트 = 캐시의 업비트 KRW 알트 중 그날 거래대금 >= config.MIN_DAILY_TRADE_VALUE_KRW, 상장 20일 이상.
  B1 시장 폭: 종가가 자기 20일선 위인 알트 비율(%).   B2 시장 폭 변화: B1 - 5일 전 B1(%p).
  B3 알트 7일 수익률 중앙값(%).   B4 BTC 14일 실현 변동성(일간 로그수익 표준편차, 바이낸스).   B5 ETH/BTC 14일 변화율(%, 바이낸스).
[결과] 주 = 손절률(3일 안 저가 -5% 터치) 차이, 보조 = 3일 수익률 r3 차이. 지표 3분위 상위 - 하위.
[판정] 가설 5개, 방향 양쪽, ISO 주 블록 부트스트랩 99%(5개 보정).
  '통과' = 손절률 차이 구간이 0을 포함하지 않고, 앞/뒤 절반 부호가 같고, r3 차이가 반대편(손절이 적은 쪽이 수익도 높음)이며, 상·하위 각각 200건·25주 이상.
  '참고 표시' 자격 = 통과. 통과해도 추천 규칙은 바꾸지 않고 화면 표시와 추천 순간 기록만 한다.
[설명용] 통과한 지표가 BTC 일봉 MA20 위/아래 안에서도 같은 방향인지(이미 아는 필터의 되풀이인지).
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import aiohttp  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import population as P  # noqa: E402
from src import config  # noqa: E402
from src.exchanges import binance_client  # noqa: E402


async def _bn():
    async with aiohttp.ClientSession() as s:
        return await asyncio.gather(*(binance_client.fetch_ohlcv(s, x, "1d", 1000) for x in ("BTCUSDT", "ETHUSDT")))


def state_table(btc, eth) -> pd.DataFrame:
    """일봉 마감 시각(한국시간) 색인의 지표 표."""
    parts = []
    for f in P.UPBIT_DIR.glob("*_d.pkl"):
        d = P.load_daily(f.name[:-6])
        c = d["close"].astype(float)
        x = pd.DataFrame({"T": d["t"] + pd.Timedelta(days=1), "up": (c > c.rolling(20).mean()).astype(float), "r7": (c / c.shift(7) - 1) * 100})
        parts.append(x[(np.arange(len(d)) >= 20) & (d["value"].astype(float) >= config.MIN_DAILY_TRADE_VALUE_KRW)])
    g = pd.concat(parts).groupby("T")
    t = pd.DataFrame({"B1": g.up.mean() * 100, "B3": g.r7.median(), "n": g.size()})
    t = t[t.n >= 20]
    t["B2"] = t.B1 - t.B1.shift(5)
    kst = lambda b: b.time + pd.Timedelta(milliseconds=1) + pd.Timedelta(hours=9)  # noqa: E731
    b = pd.Series(btc.close.to_numpy(float), index=kst(btc)); e = pd.Series(eth.close.to_numpy(float), index=kst(eth))
    ext = pd.DataFrame({"B4": np.log(b).diff().rolling(14).std() * 100, "B5": ((e / b) / (e / b).shift(14) - 1) * 100})
    ext.index = ext.index.round("h")
    return t.join(ext, how="left")


def diff_ci(s, hi, lo, col, seed, B=10000, level=0.99):
    wk, inv = np.unique(s.week.to_numpy(), return_inverse=True)
    y = s[col].to_numpy(float)
    agg = lambda mask, v: np.bincount(inv[mask], v[mask], minlength=len(wk))  # noqa: E731
    one = np.ones(len(s))
    M = np.column_stack([agg(hi, y), agg(hi, one), agg(lo, y), agg(lo, one)])
    pick = np.random.default_rng(seed).integers(0, len(wk), (B, len(wk)))
    a = M[pick].sum(axis=1)
    v = a[:, 0] / a[:, 1] - a[:, 2] / a[:, 3]
    return y[hi].mean() - y[lo].mean(), *np.nanpercentile(v, [(1 - level) * 50, 100 - (1 - level) * 50])


NAMES = {"B1": "시장 폭(20일선 위 알트 비율)", "B2": "시장 폭 5일 변화", "B3": "알트 7일 수익률 중앙값", "B4": "BTC 14일 변동성", "B5": "ETH/BTC 14일 변화"}

if __name__ == "__main__":
    btc, eth = asyncio.run(_bn())
    S = P.build_population(refresh=False)
    S["btc_above"] = P.btc_above_at(btc, S["T"])
    S = S[S.day_c & (S["T"] >= "2024-04-15")].sort_values("T")
    S = pd.merge_asof(S, state_table(btc, eth).reset_index().sort_values("T"), on="T", tolerance=pd.Timedelta(days=1))
    S["stop"] *= 100
    S.to_pickle(P.CACHE_DIR / "market_state_pop.pkl")
    weeks = sorted(S.week.unique()); half = weeks[len(weeks) // 2]
    print(f"신호 {len(S):,}건 {len(weeks)}주 {S['T'].min():%Y-%m-%d}~{S['T'].max():%Y-%m-%d} · 손절 {S.stop.mean():.1f}% · r3 {S.r3.mean():+.2f}%")
    for i, (k, name) in enumerate(NAMES.items()):
        s = S[S[k].notna()]
        q1, q2 = s[k].quantile([1 / 3, 2 / 3])
        hi, lo = (s[k] >= q2).to_numpy(), (s[k] <= q1).to_numpy()
        d, a, b = diff_ci(s, hi, lo, "stop", 100 + i)
        r, ra, rb = diff_ci(s, hi, lo, "r3", 200 + i)
        f = (s.week < half).to_numpy()
        h = [s.stop[hi & m].mean() - s.stop[lo & m].mean() for m in (f, ~f)]
        enough = min(hi.sum(), lo.sum()) >= 200 and min(s.week[hi].nunique(), s.week[lo].nunique()) >= 25
        ok = (a > 0 or b < 0) and h[0] * h[1] > 0 and h[0] * d > 0 and r * d < 0 and enough
        print(f"{k} {name}: 경계 {q1:.2f}/{q2:.2f} 손절 하위 {s.stop[lo].mean():.1f}% 중간 {s.stop[~hi & ~lo].mean():.1f}% 상위 {s.stop[hi].mean():.1f}% "
              f"차이 {d:+.1f}%p [{a:+.1f},{b:+.1f}] 앞/뒤 {h[0]:+.1f}/{h[1]:+.1f} · r3 {s.r3[lo].mean():+.2f}/{s.r3[hi].mean():+.2f} 차이 {r:+.2f}%p [{ra:+.2f},{rb:+.2f}] -> {'통과' if ok else '근거 없음'}")
        for nm, m in (("BTC MA20 위", s.btc_above.to_numpy()), ("아래", ~s.btc_above.to_numpy())):
            print(f"     {nm}: 하위 {(lo & m).sum()}건 {s.stop[lo & m].mean():.1f}% · 상위 {(hi & m).sum()}건 {s.stop[hi & m].mean():.1f}%")
