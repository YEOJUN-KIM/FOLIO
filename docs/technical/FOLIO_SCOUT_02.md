# FOLIO-SCOUT-02 — PAPER source 공급 (합성/mock · 의존성 주입만)

상태: AI 구현 완료 · 격리 자동 테스트 통과 · 사용자 동작 검증 없음 · 운영 적용 없음. 실제 API는 호출·활성화하지 않았다.

## 1. 구현 범위 (`auto_trader/paper_mvp_source.py`, SCOUT-01 파일 확장)
- 기본 비활성 유지: `FOLIO_MVP_SCOUT_SOURCE=ENABLED` **그리고** `register_provider(factory)` 둘 다 있어야 소스 생성. 실제 provider는 어디에도 등록되어 있지 않다.
- `GuardedSource` fail-closed 추가: 호출 예산(진입 탐색 4회/분, 가격·봉 240회/분, 롤링 윈도, 호출자 `now` 기준), `now` 가 naive·역행이면 거절, 가격은 유한한 양수 `Decimal` 만 통과, 봉은 aware·미래 아님·유한·거래량 ≥0 만 통과, `clock_uncertainty` 가 음수 또는 5초 초과면 거절(미선언 `None` 은 Scout 가 `CLOCK_UNCERTAINTY_UNDECLARED` 로 보류).
- 진입 탐색 예산과 가격·봉 예산 분리: 진입 탐색이 막혀도 **보유 lot 의 가격·청산 감시는 계속**된다.
- 결함 수정(SCOUT-01 정적 검토): ① `resolve_source()` 가 API 요청마다 provider 를 새로 만들어 예산이 초기화되고 연결이 누적될 수 있었음 → 등록당 1회 생성 후 재사용. ② 가격·봉 값 검증이 없어 float/NaN/naive 시각이 엔진 폴링 예외로 번질 수 있었음 → 가드에서 차단.
- `paper_mvp.py`/`api/paper_mvp.py` 변경(SCOUT-01 의 라벨 처리)은 그대로 보존. 엔진·위험·주문 경로는 수정하지 않았다.

## 2. 기존 어댑터와 Scout 계약 (재사용 가능, 미연결)
`PipelineInput` 필수 항목과 기존 코드:

| 항목 | 기존 코드 | endpoint |
|---|---|---|
| 순위 `RankingSnapshot` | `day01_scout_source.toss_ranking_source` + `RankingFetcher`(수신시각 스탬프) | `GET /api/v1/rankings` (type=MARKET_TRADING_AMOUNT, KR, 1d, count=100) · 클라이언트 30초 캐시 |
| 종목정보 `InstrumentFacts` | `day01_scout_facts.InstrumentFactsSource` (`toss_stocks_source`, `toss_directory_source`) | `GET /api/v1/stocks?symbols=…` · 선택 `GET /api/v1/stocks/all`(KOSPI·KOSDAQ 각 1회) |
| 1분봉 `candle_rows` | `TossMarketData._domestic_candles` (`brokers/toss/market_data.py`) → `day01_scout_market.readiness_from_rows` 형식 변환 필요 | `GET /api/v1/candles?symbol&interval=1m&count≤200` (페이지당 200, `before` 커서) |
| 호가 `OrderbookResult` | `day01_scout_orderbook.fetch_orderbook_results` + `guard_toss_orderbook_client` | `GET /api/v1/orderbook?symbol=` · 1회 실행당 최대 4종목(`MAX_SYMBOLS`) |
| 현재가 `price()` | `TossMarketData` 의 `prices` 조회 | `GET /api/v1/prices?symbols=…` (콤마 목록) |
| 시계 불확실성 | 없음 | 운영자가 선언해야 함(코드에 기본값 없음) |

최대 호출량(진입 1회 판단 기준, 추정): rankings 1 + stocks 1(종목 묶음) + candles 후보당 1~2(필요 분량 ÷200) × 후보 수 + orderbook ≤4 + prices 1. 후보 4개 가정 시 약 11~15 요청/판단. 기본 진입 예산 4회/분이면 분당 최대 약 60 요청 수준이며, Toss 그룹별 한도는 `brokers/toss/transport.py::_request_group`(RANKING·STOCK·STOCK_ALL·MARKET_DATA_CHART·MARKET_DATA)과 429 처리에 의존한다. 정확한 한도 수치는 코드에서 확인하지 못했다(미확인).

## 3. 미구현 / 위험 (새 연결 확장 보류)
- 실제 provider(`MvpDataSource` 구현체) 없음. 위 어댑터들을 `PipelineInput` 으로 조립하고 봉 → `candle_rows` 변환, 순위·호가·종목정보의 `as_of` 일관성 보장이 필요하다.
- `PaperMvp` 폴링과 `MvpDataSource` 호출은 동기식이라 실제 네트워크 provider 를 그대로 붙이면 이벤트 루프를 막는다(스레드 실행 필요).
- `price()` 에는 시각이 없어 신선도를 검증할 수 없다. 실제 provider 는 가격 수신 시각을 함께 제공하도록 계약을 넓혀야 한다(공통 계약 변경 = 승인 대상).
- 인증 토큰 발급·클라이언트 수명·호출 펜스(`guard_toss_client`) 구성은 승인된 별도 작업 필요. 휴장·점검 응답 미검증.
- 이 작업의 모든 검증은 합성 데이터이며 `real_data_verified=False`.

## 4. 검증
격리: 제한 계정·`folio_mvp_test_db`, Windows PostgreSQL 18, 127.0.0.1:55433, 소스 사본 디렉터리(`.env` 없음), `FOLIO_MVP_ISOLATED=1`, 외부 접근 없음. 결과는 작업 보고서 참조.

## 5. FOLIO-SCOUT-03 추가 (미등록 · 합성/mock 검증만)
- `auto_trader/paper_mvp_toss.py`: 기존 어댑터(`RankingFetcher`·`InstrumentFactsSource`·`_domestic_candles`·`fetch_orderbook_results`·`current_prices`)로 `PipelineInput`을 조립하는 `TossScoutSource`. **어디에도 등록되지 않으며** 클라이언트·인증을 만들지 않는다(`toss_fetchers(client, clock, orderbook_client=)` 로 주입).
- 읽기(`pipeline_input/price/bars/name`)는 캐시만 반환하고 네트워크는 백그라운드 워커 3개(진입 탐색 30초, 가격 5초, 봉 5초)가 수행한다. 엔진이 `candidate_provider(now)`를 이벤트 루프에서 동기 호출하므로 긴급정지가 막히지 않게 하기 위함이다.
- 신선도: 완료 봉 판정은 요청 **시작** 시각 기준(+clock_uncertainty), 입력 10초·가격 20초·봉 90초 초과·미래 시각·역행 갱신은 폐기, 마감(deadline) 초과 결과는 게시하지 않는다. `cache_only=True` 공급자는 `GuardedSource` 호출 예산을 쓰지 않는다(읽기 폭주가 보유 lot 가격 조회를 막지 않도록).
- **막힌 지점(코드 근거)**: Toss 캔들에는 `turnover`가 없다. `vwap_mode="exact"`이므로 실제 캔들 형태로는 Scout가 PASS하지 못하고 HOLD한다(테스트로 확인). 근사 VWAP 허용은 정책 변경이라 승인 대상이다.
- **활성화 전 필요**: ① 호가는 `guard_toss_orderbook_client`가 토큰+호가 외 요청을 막으므로 읽기용과 **별도 클라이언트** 필요. ② 두 펜스의 `max_requests`/경로 상한은 프로세스 수명 누적값이라 연속 운용에는 크기·갱신 정책 필요. ③ 가격에 수신 시각(제공자 시각)이 없어 지연 시세 판별 불가(계약 확장 = 승인). ④ 휴장·점검·429 한도 수치 미확인. ⑤ Scout는 호가·사실의 신선도를 `as_of`에서 판정하므로 캐시된 입력 사용 시점까지의 노후화는 `INPUT_MAX_AGE`(10초)로만 제한된다.

## 6. FOLIO-SCOUT-07 추가 (미등록 · 합성/mock 검증만)
- `toss_provider_factory(client, orderbook_client, clock, clock_uncertainty=…)`: `register_provider`용 팩토리. 클라이언트·인증을 만들지 않고, 읽기 클라이언트가 펜스되지 않았거나 호가 클라이언트가 별도·`fence_intact`가 아니면 팩토리 생성 시 거부한다. 등록·활성화는 하지 않았다.
- `FenceWindow`: 펜스 `max_requests`/경로 상한이 프로세스 수명 누적이던 문제를, 분당 갱신 횟수 상한 안에서 카운터를 갱신해 해결(상한 = 갱신/분 × 펜스 max_requests). 예산 소진 시 해당 갱신 건너뜀(fail closed).
- 가격 출처: `/prices`에는 제공자 시각이 어댑터로 노출되지 않는다. 가격 시각은 **요청 시작** 시각(지연이 노후도에 반영)이며 `quote_info()`가 `REQUEST_START_RECEIPT_ONLY`로 표시한다. 제공자 시각 확보는 실제 응답 계약 확인이 필요(미확인, 추측하지 않음).
- 커버리지: `coverage_report()`는 유니버스를 `RANKING_TOP_BY_TRADING_AMOUNT`(시장 전체 아님, `market_wide=False`, 평가 종목 ≤4)로, 종목별 1분봉 세션 커버리지(기대/존재/결번/시가부터 연속)를 보고한다. 갭 판정은 기존대로 Scout가 한다. 거래량 순위는 가져오지 않는다.
- 수명: `close()`는 캐시를 비우고 이후 게시를 막으며, 등록 교체·`clear_provider()`는 이전 provider의 `close()`를 호출한다. `_kick`이 매번 만들던 불필요한 Executor도 제거.
- 미해결(승인 필요): `_domestic_candles` 페이지 크기·`nextBefore` 계약이 실제 응답으로 확인되지 않아 응답이 200건 미만 페이지로 끊기면 세션 앞부분이 비는지 알 수 없음(커버리지 보고로만 가시화). 실제 호출 승인 시 `GET /api/v1/candles?symbol&interval=1m&count=200[&before]` 후보당 최대 2회, `GET /api/v1/prices?symbols=` 1회로 응답 필드(타임스탬프, nextBefore, 페이지 크기) 확인 필요. DB 회귀(`test_paper_mvp_source_flow`)는 격리 PG 미구성으로 미실행.

## 7. FOLIO-SCOUT-09 추가 (미등록 · 합성/mock 검증만, 실제 API 호출 없음)
- **캔들 cursor 페이지네이션** (`collect_candles`, `toss_fetchers`): 실측(2026-12-11 삼성전자 1m)에 맞춰 항상 `count=200`만 요청, 종목당 최대 2페이지(400봉), `before`=직전 응답 `nextBefore` 원문. 중복·겹침·이음매 갭·cursor 루프/비전진·빈 페이지+cursor·naive/비분 단위 시각·OHLC 불일치·페이지 200행 초과는 해당 종목 fetch 전체를 폐기(fail closed). cursor 포함/배타 일반 계약은 미확정이므로 겹침을 병합하지 않고 거부한다. 기존 `_domestic_candles`/ML 수집 경로는 변경하지 않았다.
- **미완성 봉**: `completed()`는 `timestamp+1분+불확실성 <= 요청 시작`만 인정 — 시작/종료 라벨 어느 쪽이든 안전(종료 라벨이면 1분 지연). 09:00 이전·다른 날짜 봉은 시장 구분 미확정으로 제외. 라벨 의미는 `coverage_report()["candle_label_semantics"]="UNCONFIRMED_START_OR_END"`로 표시.
- **가격 시각 분리**: `/prices` 행(symbol/timestamp/lastPrice/currency)을 `Quote`로 파싱(KRW 아님·중복·0 이하 제외). 제공자 시각은 **응답 수신 시각**과 비교해 FRESH(≤30초+불확실성)/STALE/FUTURE/INVALID 판정, `quote_detail()`에 제공자 시각·요청 시작·수신 시각·나이를 따로 보관(제공자 시각 의미는 `UNCONFIRMED`). `price()` 신선도는 기존대로 요청 시작 기준이라 **보유 lot 청산·긴급정지 경로는 그대로**이고, **신규 진입만** FRESH가 아닌 후보를 Scout 입력에서 제외한다(`entry_excluded`). 실측 574초 지연이면 신규 진입은 항상 보류된다(의도된 보수 동작).
- **호가**: 기존 `fetch_orderbook_results` + `guard_toss_orderbook_client` 별도 client 주입 경로를 실제 펜스(합성 transport)로 end-to-end 검증(Scout→`PaperMvp._select`, `typical_approximation` 명시 모드에서만 후보, `exact`는 HOLD 유지).
- **미확인/남음**: 실제 호가 응답 계약, `/prices` timestamp 의미, 요청 quota, 거래량 순위·시장 전체 coverage(여전히 거래대금 순위 상위 ≤4종목 표본), 휴장·점검 응답, 09:00 이전 시장 구분. 다음 실제 읽기 승인 시 후보: `GET /api/v1/orderbook?symbol=` 1종목 1회(예: 장중 1회, 응답 필드·timestamp 확인), `GET /api/v1/prices?symbols=` 같은 종목 2회(동일 시점 대비 timestamp 변화), 위험은 429·토큰 발급 1회 추가.

## 8. FOLIO-SCOUT-11 추가 (기본 OFF · 합성/mock 검증만, 실제 API 호출 없음)
- **명시적 opt-in 경로**: `paper_mvp_toss.register_from_environment()`(API `_controller`가 호출, 기본 no-op). 세 조건이 모두 있어야 한다: `FOLIO_MVP_SCOUT_SOURCE=ENABLED`, `FOLIO_MVP_TOSS_SCOUT=ENABLED`, 운영자 선언값 `FOLIO_MVP_CLOCK_UNCERTAINTY_MS`(0 초과, 5000 이하) · `FOLIO_MVP_SCOUT_REQUESTS_PER_WINDOW` · `FOLIO_MVP_SCOUT_RENEWALS_PER_MIN`. 요청 상한·갱신 횟수에는 기본값이 없다(실제 quota 미확인). 등록은 지연 방식이며 클라이언트는 소스가 처음 해석될 때 만든다(전송 없음).
- 조립: 읽기 클라이언트(token + stocks/candles/prices/rankings GET, origin 고정, 리다이렉트·오류 sanitize)와 **별도** 호가 클라이언트(token + orderbook GET)를 각각 펜스하고 `FenceWindow`로 상한을 갱신한다.
- 시각: 호가·가격의 제공자 시각은 **응답 완료 시각**과만 비교하며 허용오차가 없다(수신 이후 = FUTURE). 가격 상세에 monotonic 경과를 함께 기록한다. 완료 봉 판정만 요청 시작 기준을 유지한다.
- 범위 표시: 순위는 `MARKET_TRADING_AMOUNT` 상위 표본뿐이다(거래량 순위는 기존 클라이언트 계약에 없어 미지원, `volume_ranking`으로 표시, `market_wide=False`). PAPER 상태 응답의 `scout_scope`에 노출된다.
- 활성화 전 남은 차단: 실제 quota 값, 실제 호가 응답 계약 재확인, `/prices` timestamp 의미, 휴장·점검 응답, 사용자 승인된 운영 환경 변수 설정. DB 포함 회귀(`test_paper_mvp_source_flow`)는 격리 PG가 없어 미실행.

## 9. FOLIO-STRATEGY-BASELINE-V1 추가 (기본 OFF · PAPER 전용 · 합성 입력 단위 시험만, 실제 API 호출 없음)
- 목적: "좋은 연구 기반 초기 전략(Baseline v1) → 이후 PAPER 결과로 개선". 초기 수익률은 합격 기준이 아니다. `FOLIO_MVP_SIGNALS=BASELINE_V1` 일 때만 켜지며(`FOLIO_MVP_ALLOCATION=EXPERIMENT` 필요), 신호는 기존 `AllocationSignals`(market/scalp/swing)만 채워 **자동 운용금액을 낮추는 방향으로만** 작용한다. 청산·긴급정지·수동 주문·한도 상향 경로는 수정하지 않았고, 단타/스윙을 별도 실행하는 엔진·청산 재설계는 후속(신호만 구현, 거래 연결 없음).
- 코드: `auto_trader/paper_mvp_signals.py`(순수 함수), `PaperMvp._allocate` 의 선택적 연결. 파라미터는 `BASELINE_V1` 에 모두 명시(전부 실험값·미검증).
- 연결 상태: **단타** ORB(시가 1분봉 5개 범위 상향 돌파, long only)·근사/정확 VWAP·호가 스프레드는 기존 `PipelineInput`(1분봉 행·호가)으로 **실제 연결**. **동시간대 상대거래량·시장 추세/변동성·스윙(완료 일봉 추세·상대강도·5일 반등 대기)** 는 일봉/과거 분량 계약이 현재 없어 `UNAVAILABLE`(선택 훅 `source.daily_context(now)` 를 구현한 소스가 생기면 연결되며, 어떤 소스도 아직 구현하지 않음). 업종 신호는 계약 자체가 없어 항상 `UNAVAILABLE`. 부분 점수는 만들지 않으며 scalp/swing 점수는 모든 종목이 평가 가능할 때만, 쌍으로만 전달.
- 연구 근거(원문 **미검증**, 이 세션은 네트워크 없이 기억·공개 요약 기준): Zarattini·Barbon·Aziz 2024 ORB(5분 opening range, relative volume ≥100 %/14일, 미국 데이터; 숏·ATR 손절은 미사용), Moreira–Muir 변동성 관리(실현 변동성 `vol_scale` 은 **기록만**), KCI ART002987582·MDPI JRFM 15(11):523(방향성 가정만, 수치 미확인), LEAN/Qlib/Freqtrade(point-in-time·전략/실행 분리 개념만, 코드 복제 없음).
- 누수 방지: 분봉은 종료+시계 불확실성 경과·`available_at ≤ as_of` 만, 일봉은 `as_of` 의 KST 날짜 이전 완료 봉만. 중복·비유한 값은 `UNAVAILABLE`.
- 시험: `tests/test_paper_mvp_signals.py`(DB 없음). 실제 데이터 검증·사용자 동작 검증 없음(`real_data_verified=False`).
