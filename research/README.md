# 연구(백테스트) 도구

라이브 규칙을 바꾸기 전에 과거 데이터로 시험하는 스크립트를 모아 두는 곳이에요.

- `population.py`: 신호 모집단 재생(`build_population`)과 주 블록 부트스트랩(`week_block_ci`). 모집단 정의를 바꿀 때는 이 파일만 고쳐요.
- 캔들 캐시: `%USERPROFILE%\.altcoin-research-cache\upbit` (저장소 밖, git에 안 올라가요). 환경변수 `RESEARCH_CACHE`로 바꿀 수 있어요. 처음 한 번만 오래 걸리고(약 30분), 그다음은 3일 넘은 파일만 새로 받아요.
- 시험 스크립트(`test_*.py`가 아니라 `exp_*.py`)는 맨 위 설명에 **결과를 보기 전에 정한 기준**을 적고 한 번만 돌려요. 결과는 메모리(`backtest-rejected-ideas.md`)에도 남겨요.

실행 예: `.venv\Scripts\python.exe research\exp_short_reversal.py`
