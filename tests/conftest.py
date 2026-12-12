"""테스트 공통 설정: 실제 상태 파일·텔레그램을 절대 건드리지 않도록 src를 불러오기 전에 임시 DATA_DIR과 빈 텔레그램 값을 넣는다.
(.env 자동 로드는 이미 있는 환경변수를 덮어쓰지 않는다 — 2026-10-12 가짜 추천 알림 사고 참고)"""
import os
import sys
import tempfile
from pathlib import Path

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="altcoin-test-")
os.environ["TELEGRAM_BOT_TOKEN"] = ""
os.environ["TELEGRAM_CHAT_ID"] = ""
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
