# 시연 화면 재현 (합성 데이터, 격리 환경)

README의 화면(`docs/screenshots/`)을 만든 최소 절차입니다. 운영 DB·`.env`·실제 API를 쓰지 않는 별도 환경에서만 수행합니다. 명령은 예시이며 실행 승인이 아닙니다.

1. 소스를 `.env` 없이 별도 폴더에 복제합니다(예: `git archive HEAD`). 새 Git worktree는 만들지 않습니다.
2. 별도 PostgreSQL 클러스터를 새 데이터 디렉터리·`127.0.0.1`·기본 5432가 아닌 포트(예: 55441)로 띄우고, 제한 계정(SUPERUSER·CREATEDB 없음)과 `folio_mvp_test_` 로 시작하는 DB를 만듭니다.
3. 환경 변수(모두 필요, 가드가 하나라도 어기면 앱이 시작하지 않음): `FOLIO_MVP_ISOLATED=1`, `FOLIO_E2E_EXCLUSIVE_APP=1`, `APP_HOST=127.0.0.1`, `APP_PORT`(예: 8766), `POSTGRES_HOST/PORT/DB/USER/PASSWORD`(위 격리 DB), `LIVE_TRADING_ENABLED=false`, `AI_NEWS_ENABLED=false`, `ML_DATA_COLLECTION_ENABLED=false`, `ML_DAILY_COLLECTION_ENABLED=false`, `TOSS_*`·`DART_API_KEY`·`OPENAI_API_KEY` 빈 값, 외부 URL(`TOSS_API_BASE_URL`·`TOSS_WS_URL`·`DART_API_BASE_URL`·`OPENAI_API_BASE_URL`)은 `127.0.0.1:9`.
4. 같은 환경 변수로 `auto_trader.create_admin`(또는 `auto_trader.auth.create_admin`)에서 시연 전용 계정을 만들고 `python -m auto_trader`로 앱을 시작합니다.
5. 선택 검증: `python scripts/paper_app_ui_e2e.py http://127.0.0.1:<포트> <계정> <비밀번호>` (격리 앱임을 먼저 증명하지 못하면 아무것도 쓰지 않고 중단).
6. 브라우저로 로그인 후 `/paper-mvp`에서 시작 → 가상 시계로 잠시 운용 → 일시정지한 뒤 캡처합니다. "ML 연구 결과" 탭(`/long-term#ml`)은 저장소의 정적 스냅샷을 보여 줍니다.
7. 끝나면 앱 → PostgreSQL 순으로 종료하고 해당 포트가 닫혔는지 확인합니다.

한계: 가상 종목·가상 시계라서 수치는 전략 성과가 아닙니다. 실제 시세·증권 계정이 필요한 화면은 비어 있습니다.
