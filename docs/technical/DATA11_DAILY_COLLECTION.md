# DATA-11 일봉 자동 수집 연결 (기본 OFF)

상태: 코드 연결·합성 시험 완료(AI 구현·자동 테스트). **운영 활성화 금지** — 아래 "활성화 전 조건" 충족과 사용자 승인 필요.

## 연결 방식
- `auto_trader/runtime.py` 의 `ml_daily_collection_worker` 가 `lifecycle` 의 시작·종료·소유권 상실(`_fence_workers`)·연결 교체(`connection_service`)에 기존 ML 워커와 같은 방식으로 연결된다. 시작은 토스 연결이 설정된 경우에만, 다른 워커 뒤에서, 실패해도 앱 시작을 막지 않도록 격리된다.
- 켜는 조건(모두 필요): `ML_DAILY_COLLECTION_ENABLED=1`, `ML_DAILY_COLLECTION_SYMBOLS`(명시 목록, 기본 비어 있음, 30개 이하), `ML_DATA_COLLECTION_ENABLED` 마스터 스위치, `FOLIO_MVP_ISOLATED` 아님.
- 상한 설정: `ML_DAILY_COLLECTION_LOOKBACK_DAYS`(기본 10, 1~60), `ML_DAILY_COLLECTION_BUDGET_SECONDS`(기본 240, 10~900, 캘린더+일봉 전체), `ML_DAILY_COLLECTION_MAX_HTTP_REQUESTS`(기본 60, 1~200, 전송 재시도·토큰 포함 실제 HTTP 시도).
- 실행 시각은 매일 16:10 KST. 기존 1분봉 워커가 실행 중이면 10분 간격 최대 3회 양보한다. 같은 토스 클라이언트의 그룹 락·속도 제한을 공유한다.

## 안전 장치
- (DATA-12) 저장 시 fencing: 응답 저장 트랜잭션 안에서 작업 행을 `FOR UPDATE`로 잠그고 `RUNNING·내 run·lease 유효`를 확인한 경우에만 RAW와 작업 상태를 쓴다. lease가 만료됐거나 다른 실행이 재획득·완료한 작업은 아무것도 쓰지 않고(`lease lost`) 새 소유자에게 맡긴다.
- (DATA-12) 정지 복구: 매 주기 시작에 `recover_stale`이 lease가 만료된 RUNNING 작업(→FAILED, 상한 도달 시 ABANDONED)과, 1시간 이상 지났고 유효 lease 작업이 없는 RUNNING 실행(→FAILED, errors에 `_recovered`)만 정리한다. 유효 lease·젊은 실행은 건드리지 않는다.
- (DATA-12) 시간 상한: 일봉 수집의 각 DB 트랜잭션에 `lock_timeout`·`statement_timeout`(남은 예산, 5~30초)을 건다. 예산이 걸린 HTTP 응답 본문은 청크 단위로 읽으며 매번 남은 시간으로 소켓 타임아웃을 줄이고 4MiB를 넘으면 거부한다.
- (DATA-12) 시작 조건: 환경변수 토스 자격이 없어도 저장된 사용자 연결(워커의 client)이 설정돼 있으면 시작 시 워커를 시작한다(기본 OFF·다른 조건 동일).
- (DATA-12) 일봉 원본 timestamp: 응답 원본이 오프셋 있는 ISO-8601 문자열이 아니면(epoch 숫자, 날짜만, 오프셋 없음) 변환 결과가 허용 시각이어도 거부한다.
- 단일 인스턴스: `single_instance.allowed()` 가 거짓이면 주기를 시작하지 않고, 진행 중이면 다음 실제 HTTP 시도 전·응답 저장 전에 중단한다(받은 응답은 버리고 작업은 시도 횟수 소모 없이 PENDING 반환).
- 중복 실행: 한 프로세스에서 동시에 한 주기만. 프로세스 간에는 단일 인스턴스 잠금 + 원장 작업 lease·시도 상한.
- 종료: stop 플래그를 요청 사이에 확인한다. 30초 안에 주기 스레드가 끝나지 않으면 `stop()` 이 예외를 내고 lifespan 이 프로세스를 fence 한다.
- 예산 소진·로컬 429 쿨다운·소유권 상실로 보내지 않은 요청은 시도 횟수를 소모하지 않는다. 실제로 보낸 뒤의 실패만 FAILED/시도 소모.
- 모르는 값은 추측하지 않는다: 달력 없는 날짜 UNKNOWN, 정규장 없음+다른 세션 UNKNOWN, 특별장 UNKNOWN, 모호한 일봉 시각·거래량 0/누락 거부.

## 활성화 전 조건 (미충족)
1. **토스 일봉·장 운영 계약을 실 API로 확인하지 못했다**(실 API 호출 금지 범위). 일봉 timestamp 형식(00:00/09:00 KST 가정), 거래량 0 의미, 수정주가 여부, 달력 응답 형태는 로컬 fixture 가정이다.
2. 사용자 승인, 운영 DB 백업 확인, 종목 범위 결정.
3. 소규모 실계정 읽기 전용 1회 관찰(승인 후) 후 계약 가정 확정.
4. 잔여 위험(아래) 검토.

## 잔여 위험 (DATA-12 이후)
- **총 시간의 hard deadline은 보장하지 못한다.** 막을 수 없는 구간: DNS 조회·TCP connect(연결 timeout만 적용), 이미 진행 중인 단일 recv(받은 timeout까지), 주입된 `connect()`의 연결 timeout, 파이썬 스레드 강제 종료 불가. DB 저장은 응답을 이미 받은 뒤라 예산이 끝나도 최대 5초 대기를 허용하므로 트랜잭션 수 × 5초만큼 초과할 수 있다. stop()은 30초 후 예외를 내고 lifespan이 프로세스를 fence 한다.
- lease 판정은 프로세스 시계 기준이다. 프로세스 간 시계 차이가 크면 만료 판정이 어긋날 수 있다(안전 쪽으로는 쓰기를 포기).
- fencing으로 거부된 작업은 시도 횟수를 이미 소모한 채 RUNNING/새 소유자 상태로 남는다(상한 도달 시 ABANDONED).
- 복구는 다음 주기(또는 앱 재시작 후 첫 주기) 시작 시에만 실행되어 그 전까지 RUNNING 기록이 남는다. 스키마 변경이 없어 `ml_collection_runs`에 heartbeat/lease 컬럼은 없다(필요 시 후속 제안: run lease 컬럼).
- 저장된 연결만 있는 환경의 시작은 앱 시작 시점에만 반영된다. 시작 후 새 연결을 저장하면 다음 앱 시작에 반영된다(연결 저장 시 자동 시작은 의도적으로 넣지 않음).
- 토스 일봉·달력 계약 미확인(위 활성화 전 조건 1)은 그대로다. 원본 timestamp를 ISO 문자열로만 받는 것은 repo fixture 가정이며 실제 응답이 숫자 epoch면 수집은 FAILED로 멈춘다(추측하지 않음).

## FINAL4 보완 (HIGH 4건 해결, Codex read-only 정적 재검토 RESOLVED ×4, 새 차단 결함 없음)
- 캘린더 조회·저장 트랜잭션에도 `lock_timeout`/`statement_timeout`(남은 예산, 5~30초)을 건다.
- `recover_stale`은 캘린더 수집보다 먼저 별도 트랜잭션으로 실행된다(소유권 상실·정지 상태면 DB 쓰기 없이 중단).
- lease fencing: 행 잠금(`FOR UPDATE`)을 얻은 **뒤** `clock_timestamp()`(DB 현재 시각)로 lease 유효성을 재검증한다. run에 묶인 모든 쓰기(`fence_task`·`finish_task`·`release_task`)에 적용. 운영 `DB_CLOCK_SHIFT`는 항상 0이며 테스트의 합성 시계만 패치한다.
- gzip 해제는 점진 디코드로 16MiB 상한(초과·손상·잘림 거부, 후행 NUL 허용, 연결 멤버 선형 처리).
- 남은 위험: 프로세스·DB 시계 차이, 위 "활성화 전 조건"(토스 계약 미확인)은 그대로다. 운영 활성화 금지·기본 OFF 유지.
