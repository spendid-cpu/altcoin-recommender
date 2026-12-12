"""단기 반전 전략: '전날 크게 약했고 RSI가 낮고 정배열이 아닌 알트를 일봉 마감에 사서 하루 보유' — 사전 등록 단일 실행(2026-12-12, 사용자 결정: 전체 업그레이드 B4).
배경: 2.7년 일봉 서술 분석에서 전날 약세·RSI 낮음·정배열 아님 종목이 다음 날 더 올랐다(IC -0.08, 메모리 alt-short-term-reversal). 판정용으로는 처음 시험한다.

[유니버스] 업비트 KRW 알트(캐시, 현재 상장 종목 = 생존 편향), 그날 일봉 거래대금 >= config.MIN_DAILY_TRADE_VALUE_KRW, 상장 60일 이상.
[신호] 일봉 D 마감(한국시간 오전 9시) 기준: (1) 그날 수익률이 유니버스 하위 10%, (2) 일봉 RSI(14) < 40, (3) 정배열 아님(종가 > MA5 > MA20 > MA60이 아님).
[매매] D 마감가에 사서 D+1 마감가에 판다(하루 보유). r1 = D+1 종가 / D 종가 - 1. 시장 = 같은 날 유니버스 전 종목 r1 평균. 기간 2024-03-15 ~ 캐시 끝.
[가설 2개, 97.5% 양쪽(2개 보정), ISO 주 블록 부트스트랩 5,000회]
  H1 초과수익: 신호의 (r1 - 시장 r1) 평균 > 0. '통과' = 구간 하한 > 0, 앞/뒤 절반 평균 모두 > 0, 신호 500건 이상 & 60주 이상.
  H2 실전 수익: BTC 일봉 MA20 위인 날의 신호 r1 - 0.1%(왕복 수수료) 평균 > 0. '통과' = 구간 하한 > 0, 앞/뒤 절반 모두 > 0, 신호 200건 이상 & 30주 이상.
  둘 다 통과해야 '기록용 두 번째 추천'으로 라이브 기록을 시작할 근거로 본다. 정의는 결과를 보고 바꾸지 않는다.
[설명용] BTC MA20 아래 날의 성과, 하루 신호 수, 승률, 분기별 방향.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import population as P  # noqa: E402
from src import config  # noqa: E402
from src.indicators.stoch_rsi import rsi  # noqa: E402

markets, btc = __import__("asyncio").run(P._fetch())
frames = []
for m in markets:
    d = P.load_daily(m)
    if d is None or len(d) < 120:
        continue
    c = d["close"].astype(float)
    d = d.assign(m=m, ret=c.pct_change(), rsi=rsi(c, 14), ma5=c.rolling(5).mean(), ma20=c.rolling(20).mean(), ma60=c.rolling(60).mean(),
                 r1=c.shift(-1) / c - 1, age=np.arange(len(d)))
    d["aligned"] = (c > d.ma5) & (d.ma5 > d.ma20) & (d.ma20 > d.ma60)
    frames.append(d[["t", "m", "ret", "rsi", "aligned", "r1", "value", "age"]])
A = pd.concat(frames)
A = A[(A.t >= "2024-03-15") & A.r1.notna() & A.ret.notna() & (A.age >= 60) & (A.value >= config.MIN_DAILY_TRADE_VALUE_KRW)].copy()
A["mkt"] = A.groupby("t").r1.transform("mean")
A["q10"] = A.groupby("t").ret.transform(lambda s: s.quantile(0.10))
S = A[(A.ret <= A.q10) & (A.rsi < 40) & ~A.aligned].copy()
S["excess"] = S.r1 - S.mkt
S["net"] = S.r1 - 0.001
S["T"] = S.t + pd.Timedelta(days=1)  # 일봉 마감 시각(한국시간 다음 날 09:00)
S["week"] = S["T"].dt.strftime("%G-%V")
S["btc_above"] = P.btc_above_at(btc, S["T"])
weeks = sorted(S.week.unique()); half = weeks[len(weeks) // 2]
print(f"유니버스 종목-일 {len(A):,} · 신호 {len(S):,}건 · {S["T"].min():%Y-%m-%d}~{S["T"].max():%Y-%m-%d} · {S.week.nunique()}주 · 하루 평균 {len(S) / S.t.nunique():.1f}건")


def judge(df, col, name, n_min, w_min):
    m = df[col].mean()
    lo, hi = P.week_block_ci(df, lambda x: x[col].mean(), level=0.975, seed=1212)
    h1, h2 = df[df.week < half][col].mean(), df[df.week >= half][col].mean()
    ok = lo > 0 and h1 > 0 and h2 > 0 and len(df) >= n_min and df.week.nunique() >= w_min
    print(f"  {name}: {len(df)}건 {df.week.nunique()}주 · 평균 {m * 100:+.2f}%p [{lo * 100:+.2f},{hi * 100:+.2f}] 앞/뒤 {h1 * 100:+.2f}/{h2 * 100:+.2f} · 승률 {(df[col] > 0).mean() * 100:.0f}% -> {'통과' if ok else '근거 없음'}")
    return ok


print("[판정] 97.5% 주 블록")
ok1 = judge(S, "excess", "H1 초과수익(신호 - 시장)", 500, 60)
ok2 = judge(S[S.btc_above], "net", "H2 BTC MA20 위 날 수수료 뺀 수익", 200, 30)
print(f"  종합: {'둘 다 통과 -> 라이브 기록 시작 근거' if ok1 and ok2 else '근거 없음'}")
B = S[~S.btc_above]
print(f"[설명용] BTC MA20 아래 날: {len(B)}건 수수료 뺀 평균 {B.net.mean() * 100:+.2f}% 승률 {(B.net > 0).mean() * 100:.0f}% · 초과 {B.excess.mean() * 100:+.2f}%p")
print(f"[설명용] 시장 평균 r1 {A.groupby('t').r1.mean().mean() * 100:+.3f}% · 신호 r1 {S.r1.mean() * 100:+.2f}%")
S["q"] = S["T"].dt.to_period("Q").astype(str)
qs = S.groupby("q").excess.mean() * 100
print("[설명용] 분기별 초과수익:", " ".join(f"{q}:{v:+.1f}" for q, v in qs.items()), f"| 양수 {int((qs > 0).sum())}/{len(qs)}")
