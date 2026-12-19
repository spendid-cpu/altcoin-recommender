"""'상승 직전' 돌파 조건 7가지가 이후 성과를 가르나 — 사전 등록 단일 실행(2026-12-19, 사용자 요청: 상승 직전 코인 발견 핵심 조건 추가 고려).
이미 근거 없음으로 나온 조건(이평선 밀집, 펀딩비·미결제약정, 체결강도, 섹터 순환, 다이버전스 바닥 필터)은 다시 시험하지 않는다.

[유니버스] 업비트 KRW 알트 일봉(캐시, 현재 상장 종목 = 생존 편향), 그날 거래대금 >= config.MIN_DAILY_TRADE_VALUE_KRW, 상장 120일 이상, 2024-05-01 ~ 캐시 끝-8일.
[신호] 일봉 D 마감(한국시간 오전 9시) 기준, 같은 조건은 종목당 7일 쉬기.
  C1 볼린저 스퀴즈 돌파: BB(20,2) 폭/중심선이 D-1에 최근 120일 하위 10% 이하, D 종가 > 상단 밴드.
  C2 OBV 선행: 최근 20일 종가 범위 <= 15%(박스), D의 OBV가 직전 60일 OBV 최고치를 넘고 D 종가는 직전 60일 최고 종가 아래.
  C3 이평선 수렴 후 골든크로스: 최근 5일 중 하루라도 MA20·60·120 간격(최대/최소-1) <= 3%, D에 MA20이 MA60 상향 돌파, 종가 > MA20.
  C4 거래량 돌파: D 종가 > 직전 20일 최고가, D 거래대금 >= 직전 20일 평균의 2.5배.
  C5 안착 돌파(페이크아웃 필터): C4이면서 윗꼬리 짧음((고가-종가)/(고가-저가) <= 0.3).
  C6 어센딩 트라이앵글 돌파: 직전 30일을 앞 15일·뒤 15일로 나눠 최고가 차이 3% 이내(평평한 천장), 최근 10일 최저가가 처음 10일 최저가보다 5% 이상 높음(저점 상승), D 종가 > 직전 30일 최고가.
  C7 MACD 0선 골든크로스: MACD(12,26)가 시그널(9)을 D에 상향 돌파, |MACD| <= 종가의 0.5%.
[결과] 주 결과 = 7일 초과수익 = (D+7 종가 / D 종가 - 1) - 같은 날 유니버스 전 종목의 같은 값 평균. 보조 = 3일 초과수익, 7일 수수료(0.1%) 뺀 절대수익.
[판정] 가설 7개, 방향 미리 정함(돌파 신호가 시장보다 낫다), ISO 주 블록 부트스트랩 99.29% 양쪽(7개 보정). '통과' = 7일 초과수익 구간 하한 > 0, 앞/뒤 절반(주 순서) 평균 모두 > 0, 신호 200건 이상 & 40주 이상.
  통과하면 '돌파 후보'로 라이브 기록을 시작할 근거로만 본다(지금 반등 추천 규칙과 섞지 않음). 정의는 결과를 보고 바꾸지 않는다.
[설명용] 3일 초과, BTC 일봉 MA20 위/아래 나눠 7일 절대수익, 승률.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

import population as P  # noqa: E402
from src import config  # noqa: E402

markets, btc = __import__("asyncio").run(P._fetch(max_age_days=7))
rows = []
for m in markets:
    d = P.load_daily(m)
    if d is None or len(d) < 200:
        continue
    c, h, l, v = (d[k].astype(float) for k in ("close", "high", "low", "value"))
    vol = d["volume"].astype(float) if "volume" in d else v / c
    mid = c.rolling(20).mean(); sd = c.rolling(20).std()
    up = mid + 2 * sd; width = (4 * sd) / mid
    w_q10 = width.rolling(120).quantile(0.10)
    obv = (np.sign(c.diff()).fillna(0) * vol).cumsum()
    ma20, ma60, ma120 = c.rolling(20).mean(), c.rolling(60).mean(), c.rolling(120).mean()
    spread = pd.concat([ma20, ma60, ma120], axis=1).max(axis=1) / pd.concat([ma20, ma60, ma120], axis=1).min(axis=1) - 1
    ema12, ema26 = c.ewm(span=12, adjust=False).mean(), c.ewm(span=26, adjust=False).mean()
    macd = ema12 - ema26; sig = macd.ewm(span=9, adjust=False).mean()
    hi20p, hi30p = h.shift(1).rolling(20).max(), h.shift(1).rolling(30).max()
    v20 = v.shift(1).rolling(20).mean()
    cond = {
        "C1": (width.shift(1) <= w_q10.shift(1)) & (c > up),
        "C2": ((c.rolling(20).max() / c.rolling(20).min() - 1) <= 0.15) & (obv > obv.shift(1).rolling(60).max()) & (c < c.shift(1).rolling(60).max()),
        "C3": (spread.rolling(5).min() <= 0.03) & (ma20 > ma60) & (ma20.shift(1) <= ma60.shift(1)) & (c > ma20),
        "C4": (c > hi20p) & (v >= 2.5 * v20),
    }
    cond["C5"] = cond["C4"] & (((h - c) / (h - l).replace(0, np.nan)) <= 0.3)
    top_a, top_b = h.shift(16).rolling(15).max(), h.shift(1).rolling(15).max()
    low_first, low_last = l.shift(21).rolling(10).min(), l.shift(1).rolling(10).min()
    cond["C6"] = ((top_a / top_b - 1).abs() <= 0.03) & (low_last >= low_first * 1.05) & (c > hi30p)
    cond["C7"] = (macd > sig) & (macd.shift(1) <= sig.shift(1)) & ((macd.abs() / c) <= 0.005)
    f7, f3 = c.shift(-7) / c - 1, c.shift(-3) / c - 1
    base = pd.DataFrame({"t": d["t"], "m": m, "f7": f7, "f3": f3, "value": v, "age": np.arange(len(d))})
    for k, s in cond.items():
        base[k] = s.fillna(False).to_numpy()
    rows.append(base)
A = pd.concat(rows)
end = A.t.max() - pd.Timedelta(days=8)
A = A[(A.t >= "2024-05-01") & (A.t <= end) & (A.age >= 120) & (A.value >= config.MIN_DAILY_TRADE_VALUE_KRW) & A.f7.notna()].copy()
A["mkt7"] = A.groupby("t").f7.transform("mean"); A["mkt3"] = A.groupby("t").f3.transform("mean")
A["T"] = A.t + pd.Timedelta(days=1)
A["week"] = A["T"].dt.strftime("%G-%V")
A["btc_above"] = P.btc_above_at(btc, A["T"])
weeks = sorted(A.week.unique()); half = weeks[len(weeks) // 2]
print(f"유니버스 종목-일 {len(A):,} · {A['T'].min():%Y-%m-%d}~{A['T'].max():%Y-%m-%d} · {A.week.nunique()}주 · 시장 평균 7일 {A.mkt7.mean() * 100:+.2f}%")
NAMES = {"C1": "볼린저 스퀴즈 돌파", "C2": "OBV 선행", "C3": "이평선 수렴 후 골든크로스", "C4": "거래량 2.5배 돌파", "C5": "안착 돌파(윗꼬리 짧음)", "C6": "어센딩 트라이앵글 돌파", "C7": "MACD 0선 골든크로스"}
print("[판정] 7일 초과수익, 99.29% 주 블록")
for k, name in NAMES.items():
    s = A[A[k]].sort_values(["m", "t"])
    keep, last = [], {}
    for i, (m, t) in enumerate(zip(s.m, s.t)):  # 같은 조건은 종목당 7일 쉬기
        if m not in last or (t - last[m]).days >= 7:
            keep.append(i); last[m] = t
    s = s.iloc[keep].copy()
    if len(s) < 20:
        print(f"  {k} {name}: 신호 {len(s)}건뿐 -> 근거 없음(표본 부족)"); continue
    s["ex7"], s["ex3"], s["net7"] = s.f7 - s.mkt7, s.f3 - s.mkt3, s.f7 - 0.001
    lo, hi = P.week_block_ci(s, lambda x: x.ex7.mean(), level=1 - 0.05 / 7, seed=1219)
    h1, h2 = s[s.week < half].ex7.mean(), s[s.week >= half].ex7.mean()
    ok = lo > 0 and h1 > 0 and h2 > 0 and len(s) >= 200 and s.week.nunique() >= 40
    ab, bl = s[s.btc_above], s[~s.btc_above]
    print(f"  {k} {name}: {len(s)}건 {s.week.nunique()}주 · 7일 초과 {s.ex7.mean() * 100:+.2f}%p [{lo * 100:+.2f},{hi * 100:+.2f}] 앞/뒤 {h1 * 100:+.2f}/{h2 * 100:+.2f} · 3일 초과 {s.ex3.mean() * 100:+.2f}%p -> {'통과' if ok else '근거 없음'}")
    print(f"      BTC MA20 위 {len(ab)}건 7일 {ab.net7.mean() * 100:+.2f}% 승률 {(ab.net7 > 0).mean() * 100:.0f}% · 아래 {len(bl)}건 7일 {bl.net7.mean() * 100:+.2f}% 승률 {(bl.net7 > 0).mean() * 100:.0f}%")
