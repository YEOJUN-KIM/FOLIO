# FOLIO-LEARN-01 / 01B L2 — 공통 StrategyContract

상태: 구현·자동 단위테스트(합성/DB-free)만. 실제 동작 검증·운영 적용 없음. 수치 최적값 미확정.

- 코드: `auto_trader/strategy_contract.py` (순수, 불변).
- 어댑터는 기존 프로필을 **설명만** 한다: `from_backtest_config`, `from_strategy17_row`(dict 입력, DB 접근 없음), `from_paper_default_exit`, `from_learning_config`. 서로 다른 값은 `diff()`로 드러내며 억지로 통일하지 않는다.
- `contract_id`: 값(출처 포함) 기준 재현 식별자. 값이 바뀌면 id가 바뀐다.
- 알려진 차이(기존 값 그대로): backtest MA10/40 익절4/손절2/3일 cooldown10분 한도0 08~20시 next_open, 비용 0.015%/0.2%/0.05%; strategy17 DB cooldown60 한도30 09~15:30; PAPER DEFAULT_EXIT 익절10/손절5/20일 quote 체결; 학습 라벨 horizon20분/지연5분/flat 30bp(미검증).
- 연구 전용: `ResearchResult`는 `research_only`를 해제할 수 없고 `promotion_allowed`가 항상 False. `assert_promotable`은 현재 **어떤 입력도 통과시키지 않는다**(fail closed). 구조 검사는 오류 종류만 가르며, `promotion_basis` 문구·복사한 `artifact_contract_id`·`research_only=False`·`'FORMAL'`·True 증거 플래그는 모두 호출자가 쓸 수 있는 값이라 승인이 아니다. 신뢰 manifest 검증(외부에 고정된 digest/서명, 실제 출처 대비 증거 확인, 승인 기록)이 구현·승인되기 전에는 정식 승격 경로를 열지 않고 새 승인 체계도 만들지 않는다. 현재 RAW는 증거도 없다.
- 후속: LEARN-02 라벨 생성에서 계약 주입, 어댑터 연결 시 PAPER 실행 경로 영향 별도 검토.

## LEARN-01B 직접 연결 (의도된 변경)

- backtest: `ml.backtest.config_from_contract(contract, base)` → `Config`(MA/익절·손절·보유일/쿨다운/한도/시간/체결/항목별 비용). `replay` 결과와 리포트에 `contract_id` 기록. flat bps 비용·`quote` 체결 계약은 거부(추정 안 함).
- 학습: `ml.baseline_learning.config_from_contract` → horizon/진입지연/`cost_bps`(=`CostModel.round_trip_bps`; 항목별 0.015%·0.2%·0.05%면 33bp). `run()` 결과에 `contract_id`. 정식 게이트·`promotion='NONE'`은 불변.
- PAPER: `paper_mvp.PAPER_CONTRACT`(DEFAULT_EXIT와 동일 값 10/5/20, 한도 0)를 `_activate`가 `engine_kwargs`로 읽어 엔진에 적용. 값·동작 동일(보유 lot 청산 기준, 긴급정지, 주문한도, PAPER/LIVE 가드 미변경).
- 비교 프로필: `strategy17_research_profile()` (MA10/40 4/2/3·60분·30회·09:00~15:30). 성과 미검증, 어디에도 자동 적용되지 않음(명시 전달 시에만 replay).
- 기존 차이는 그대로: 익절/손절/보유 4/2/3(backtest) vs 10/5/20(PAPER), 비용 30bp(학습 flat) vs 33bp(항목별). 최적값·운용값 미결정.
- 체결 모델(`EXECUTION_NOTES`): next_open/close/quote 모두 모의 체결이며 실제 LIVE 체결이 아니다.
## LEARN-01C 보완

- `backtest.config_from_strategy_row(row, base)`: 저장 전략 row(매핑, DB 접근 없음)→`from_strategy17_row`→검증된 계약→`config_from_contract`. 기존 overlay와 동일 결과(initial_cash·order_amount 등 비계약 필드 유지), 잘못된 값(MA 역전, 0 이하 익절 등)은 `ContractError`. `backtest.main`이 이를 사용(DB 읽기 자체는 기존 그대로, 실행 미검증).
- 리포트: `contract_id`(replay 결과와 동일, 제로비용 비교 run만 비용 변경으로 id 다름), `contract`, `data_grade=RESEARCH_ONLY`, `promotion_allowed=False`, 미증명 증거 목록.
- 학습: `execution`이 `next_observation`/미정의가 아니면 거부한다(`next_open` 포함 — 라벨은 결정 이후 첫 관측가 진입). 결과에 `label_semantics`(진입=모의 다음 관측가, 청산=고정 horizon·익절/손절/보유일 규칙 없음, 비용=왕복 bps 1회 차감), `data_grade=RESEARCH_ONLY`, `promotion_allowed=False`. `cost_bps_verified`는 항상 False.
- PAPER: 계약은 MA/쿨다운/거래시간을 옮기지 않는다(옮기면 운용값 변경). Baseline v1 신호는 기본값이 아니라 명시적 opt-in(`FOLIO_MVP_SIGNALS=BASELINE_V1`, 기본 OFF)이며, 기본 PAPER 경로의 신호는 이 계약이 정의하지 않는다. `PAPER_CONTRACT`는 기존 익절10/손절5/20일/한도0만 전달, strategy17 비교 프로필은 PAPER 경로에 연결되지 않는다(테스트로 고정).
- 남은 지점: `backtest.main`의 실제 DB 조회·리포트 파일 쓰기 경로는 DB 필요로 미실행; LEARN-02 라벨에서 계약 주입.

## LEARN-01-FIX L2 (독립 검토 7건 반영)

상태: 구현·자동 단위테스트(합성/DB-free)만. 실제 동작 검증·운영 적용 없음. 새 승격 경로 없음, 기존 baseline/first_experiment 게이트·PAPER/LIVE 동작 불변.

1. 승격 게이트 fail closed: `DataEvidence`는 엄격한 `bool`만 받고(문자열 'false'·1 등은 `ContractError`) `missing()`은 `is True`만 증거로 센다. `assert_promotable`은 `research_only is False`, `data_grade == 'FORMAL'`, 증거 전부 증명, 비어있지 않은 `promotion_basis`, `artifact_contract_id == contract_id`를 모두 요구한다. 하나라도 없거나 모호하면 거부. 검증 함수일 뿐 승격을 수행하지 않는다.
2. 학습 모델: 계약 필드를 `label_horizon_seconds`/`max_entry_delay_seconds`로 바꿔 20분과 20분59초가 다른 id가 된다(초 단위 보존, 소수 초는 거부). 학습 진입은 `execution='next_observation'`(결정 이후 첫 관측가, 최대 지연까지 임의 시각)이며 백테스트 `next_open`(다음 관측 봉 시가, 2분·당일)과 다르다. 서로의 계약은 상대 설정으로 변환 시 거부. 비용은 왕복 bps를 수익률에서 한 번 차감(테스트로 고정). 기본 수치(4/2/3, 20분/5분/30bp, 33bp)는 변경·최적화하지 않았다.
3. 저장 전략 row: row를 `base` 위에 먼저 덮어쓴 뒤 하나의 계약으로 검증한다. 일부만 있는 row(예: `take_profit_rate`만)도 반영되고, row의 `execution`·항목별 비용도 반영된다. 잘못된/미지원 값(`quote`, 비숫자, MA 역전 등)은 `ContractError`(조용한 fallback 없음). row 값이 None이면 "없음"으로 보고 base 유지(DB NULL). `from_strategy17_row`에 불완전 청산 3종만 직접 주면 거부.
4. 체결 시점 정책(`backtest.py` 상단 주석): 접수=신호 관측 처리 시각, 만료=접수+3분, 후보 봉=접수 이후 2분 이내 당일 봉, 만료 검사가 체결보다 먼저, 체결 시각=처리 시각(단조 증가; 봉 event 시각으로 되돌리지 않음), 가격=봉 시가(그 시가에 실제 체결 가능했다는 주장은 하지 않음). 늦게 수집된 봉은 보수적으로 미체결. 픽스처: 정상 / 10:06:02 신호·10:08 봉이 10:20 수집(미체결) / 3:00 경계(체결)·3:01(미체결) / 가용 순서 역전.
5. 재현성: `replay()` 결과와 CLI JSON·Markdown·stdout에 `data_grade=RESEARCH_ONLY`·`promotion_allowed=False`·`contract_id`·`cost_model`(`itemised`/`zero_cost`)·`code_sha256`(백테스트·`trading/` 엔진·broker·simulator·models·risk·risk_policy·strategy_contract·data_pipeline)·`input_sha256`(실제 입력 봉 전체). 학습 결과는 `input_hash`가 가격 경로(`path`)를 포함하고 `code_sha256`(학습·first_experiment·data_readiness·계약·신호)을 기록. 코드 파일을 읽을 수 없으면 `ContractError`로 중단.
6. 테스트: 소스 문자열 검사 대신 `PaperMvp._activate`를 DB 없는 대체 객체(실제 엔진·메모리 broker)로 실행하고, `backtest.main`을 mock DB·메모리 출력으로 실행한다.
7. PAPER 계약 설명: `PAPER_CONTRACT` 10/5/20은 신규 자동 진입과 청산 context가 없는 lot의 엔진 기본값. Baseline v1은 명시 opt-in(`FOLIO_MVP_SIGNALS=BASELINE_V1`)이며 그 태그 lot은 저장된 청산값을 유지해 계약보다 우선한다. `daily_order_limit=0`은 "엔진이 주문 횟수를 제한하지 않음"일 뿐 실제 상한은 운용 금액·PAPER 위험 검사.

## LEARN-02 L2 — 연구 전용 feature/label 데이터셋 빌더

상태: 구현·자동 단위테스트(합성/DB-free)만. 실제 RAW·DB·export·모델 학습·운영 적용 없음. 최적 horizon/익절/손절 미확정(초기 계약값은 가정).

- 코드: `auto_trader/ml/research_labels.py` (순수; `LabelSpec` + `build_dataset`). 입력은 호출자가 넘긴 `RawCandle`(1분봉)뿐이다. 실제 RAW는 `origin='SYNTHETIC'`이 아니면 `ResearchOnlyError`로 거부한다(가용시각·출처·캘린더·유니버스·수정주가 검증 전 채택 금지). 합성 데이터는 증거(`DataEvidence`)를 하나라도 True로 주장하면 거부.
- 관측 = 완료된 1분봉 하나(워밍업 41봉 이후, 같은 KST 날). 모든 시각은 aware이며 KST로 정규화한다. 같은 종목에서 같은 순간에 가용해진 여러 봉(늦은 배치)은 결정 하나만 만들고 최신 event 봉을 쓴다(나머지는 `SUPERSEDED_SAME_DECISION_TIME`). `row_id`는 종목·결정 시각·결정 봉 event 시각·spec에 묶인다. 진입/관망 구분 없이 같은 행이며 MA10/40 교차는 `ref_*` 비교 컬럼일 뿐 자격 조건이 아니다. 시점 = 그 봉의 `available_at`; 피처는 `available_at <= decision_at`, 연속 1분봉, 양의 거래량인 봉만 사용.
- 피처: MA gap/slope, 최근 5/20봉 수익, ATR%, 최근 거래량·비율, 장 시작 경과(분), KOSPI/KOSDAQ 5/20봉 수익(없거나 아직 미가용이면 `None` + `missing_features`).
- 라벨(미래, 피처와 분리·별도 해시): 진입 = 결정 직후 첫 정각 분 봉의 시가(모의, 실제 체결 주장 없음). 그 예정 봉이 없으면 나중 봉으로 건너뛰지 않고 `NO_FILL_ENTRY_BAR_MISSING`; 지연·가용 만료 초과·0거래량도 no_fill. 결정 봉 다음부터 청산 봉까지 전 구간이 연속·정시 가용·양의 거래량·이상 구간 밖이어야 하며 아니면 제외한다. `net_return_horizon`(고정 horizon 시간청산), `rule_*`(손절/익절/시간청산; 같은 봉에서 둘 다 닿으면 손절 우선, 갭 하락은 더 나쁜 시가, 갭 상승은 익절가 이상 불가), `mae`/`mfe`(gross; 진입 시가부터 horizon 청산 시가까지, 청산 봉 시가 포함), `mae_rule`/`mfe_rule`(규칙 청산까지만). `rule_exit_at`은 1분봉에서 알 수 있는 가장 이른 시각이다: 시가가 이미 손절/익절가를 넘었으면 봉 시가, 봉 안에서 닿았으면 정확한 시각을 모르므로 봉 종료(`rule_exit_time_basis`로 구분), 시간청산은 horizon 봉 시가. 비용은 계약 왕복 bps 1회 차감이며 `cost_model`은 실제 계약에 따라 `itemised` 또는 `flat_round_trip_bps`로 기록한다. `LabelSpec`은 `ret_short > ret_long`을 거부한다. 당일만(익일 이월 없음).
- 제외·no_fill은 봉 단위 / 종목-일 단위 / 관측 단위로 사유별 집계(`manifest`). 관측 단위는 결정 시점에 알 수 있는 `decision_exclusions`(결정 시점 적격 모집단, `decision_eligible_observations`)와 사후 labelability인 `ex_post_exclusions`(탈락 통계일 뿐 필터·피처 아님), 겹침 정책 `selection_exclusions`로 나눈다. 지수 피드는 종목 심볼이 정확히 해당 지수여야 하고(다른 심볼은 `INDEX_SYMBOL_MISMATCH`, 덮어쓰기 없음) 늦거나 이상 구간의 지수 점은 결측 피처가 된다. 종목 심볼은 형식 검사(`SYMBOL_INVALID`)와 지수 심볼 금지(`SYMBOL_IS_INDEX`). 사유: 비Raw·naive·문자열 시각, 출처·interval 불일치, 중복(전부 제외), 미완료봉, 거래시간 밖, 부분일(시초 봉 없음), 윈도 결측·0거래량·늦은 봉, 이상 구간(`exclude_intervals`), 진입 지연/만료/0거래량, 라벨 경로 결측/0거래량/늦은 봉, 장 종료 초과.
- 겹침: `overlap='non_overlapping'`(기본; 같은 종목 이전 라벨이 끝나기 전 행은 `LABEL_HORIZON_OVERLAP`으로 제외) 또는 `'keep_all'`(`overlaps_previous` 표시). 행에 `market_date`/`decision_at`/`label_end`와 `label_known_at`(라벨 경로 마지막 봉이 실제로 가용해진 시각)이 있어 `baseline_learning.folds`와 `research_labels.purge_train`이 `max(label_end, label_known_at) <= 검증 첫 결정`인 학습 행만 쓴다.
- 재현성: 행마다 `contract_id`/`spec_id`/결정·진입·청산 봉의 source·symbol·interval·event/available/collected 시각, `features_sha256`, `label_path_sha256`. 매니페스트에 `input_sha256`/`feature_sha256`/`label_sha256`/`artifact_sha256`/`code_sha256`. 해시는 형 구분 정규 인코딩(Decimal·str·int·float 구분, naive 시각 구분, 알 수 없는 타입 거부)을 쓴다. `verify_artifact(ds, expected_sha256=None)`는 rows·manifest·result·spec·contract·evidence·제외 집계·feature/label 해시의 **내부 일관성**을 검사하고, 외부에 따로 기록한 expected digest를 주면 그것과도 비교한다. 자체 해시는 출처 진위나 실제 데이터 여부를 보증하지 않는다(행을 고치고 해시를 다시 계산하면 내부 검사는 통과하며 외부 digest만 이를 잡는다). `input_digest`로 입력 봉을 다시 넣어 `input_sha256`을 대조할 수 있다.
- 모든 결과는 `RESEARCH_ONLY`, `promotion_allowed=False`; `ResearchResult`로 감싸 `assert_promotable`을 통과할 수 없다. 정식 승격 경로는 없다: `assert_promotable`은 모든 입력에 예외를 던지며(구조 검사 통과 후에도 "trusted manifest verification is not implemented"), 신뢰 가능한 manifest 검증이 없으므로 정식 승격은 **보류**(새 승인 체계를 만들지 않음).
- 같은 변경에서 R2 잔여 수정: 학습 `prepare`가 `universe_pit`/`calendar_verified`를 엄격한 `True`만 인정하고 path 시각이 timezone-aware가 아니면 `PATH_TIME_UNKNOWN`으로 제외(게이트 강화만, 완화 없음); `StrategyContract`의 `ma_short`/`ma_long`은 정수만; backtest는 과거 KST 날짜 봉이 현재 pending 주문을 지우지 않게 무시; 비용이 이미 0이면 zero-cost 비교는 같은 contract id; CLI stdout/Markdown 행/CSV 행에 contract id·cost model·등급·전체 해시 기록.
- 실제 RAW 적용 전 blockers: 가용시각이 수집시각과 같아(available=collected) 실제 가용 시각 불명, 캘린더·유니버스(시점별)·수정주가 미확인, 10/15·11/06 이상 구간 원인 미확정, 출처 결속 검증 필요. 이 모듈은 위 검증 없이 실제 RAW를 읽거나 채택하지 않는다.
- LEARN-02-FIX: 학습 `prepare`는 naive/aware가 섞인 시각을 정렬 중 예외 없이 제외하고, `path`가 None·문자열·1회용 generator이거나 `features`가 없으면 순회하지 않고 `PATH_OR_FEATURES_NOT_A_SEQUENCE`로 제외한다. `folds`도 `label_known_at`이 있으면 반영한다. 모든 결과는 `RESEARCH_ONLY`/`promotion_allowed=False`/origin `SYNTHETIC`이며 실제 RAW 적용은 별도 승인된 읽기 전용 pilot 이후다. 과거 봉 history 보강은 필요성이 확인되지 않아 하지 않았다.

## LEARN-02-RAW L2 — RAW snapshot 어댑터 (연구 전용, DB-free)

상태: 구현·자동 단위테스트(합성/가짜 row)만. 실제 DB 조회·RAW export·label 생성·모델 학습·운영 적용 없음. 실제 RAW label 채택은 **닫혀 있다**(다음 승인 범위).

- 코드: `auto_trader/ml/raw_snapshot.py`(순수). DB 접근·query 실행 없음(query spec도 두지 않음). 호출자가 이미 읽은 row(Mapping)만 받는다.
- `SnapshotApproval`: run_id·stock/index source·interval·고정 cohort·event 범위(포함~미포함)·collected cutoff(미만)·PK 범위·예상 행 수·허용 extra 필드·연구 가정(고정 선택 cohort, 관측일만, available=collected 관측 proxy)·격리 구간. 값은 모두 명시, 데이터에서 추정하지 않는다.
- `adapt_snapshot(rows, approval, expected_source_sha256)`: 엄격한 형 검사(int PK, str, `Decimal` 가격(float/str 거부), aware 시각 3개), 승인된 source·cohort·범위·cutoff·run_id 대조, `available_at == collected_at`만 허용, PK/(source,symbol,event_at) 중복·행 수 불일치·알 수 없는 메타데이터 필드는 `SnapshotRejected`(부분 반환·조용한 보정 없음). canonical 정렬 후 형 구분 digest를 계산하고 **외부에서 받은** expected digest와 일치해야 한다(approval·extra 메타데이터 값도 digest에 묶임).
- 결과 `RawSnapshot`: origin `RAW_RESEARCH`(`SYNTHETIC`과 구분, 재라벨 없음), `RESEARCH_ONLY`/`promotion_allowed=False`/`label_admission=NOT_ADMITTED`, 증거(calendar·PIT universe·adjusted·cost) 전부 미증명 유지, 지수 event 시각 의미 `UNRESOLVED`(피처 사용 불가, 결측 취급).
- `quality_profile`(진단만): 관측일/complete-like 일, 시초 봉 없는 종목, partial, 0거래량, 조기 봉, 격리 구간 봉 수, 지수 불가 표시, 지연(lag) 분포. lag 정의는 하나(`available_at-(event_at+1분)`, 정수 초)이고 분위수(nearest rank)와 임계 초과 건수(`>t`)가 같은 모집단·분모 `n`에서 나온다.
- `label_admission` / `require_label_admission`: 준비·품질 통과와 분리된 닫힌 관문. 항상 `admitted=False`와 blockers를 반환하고 `require_...`는 항상 `LabelAdmissionBlocked`. `build_dataset(origin='RAW_RESEARCH'|'REAL_RAW')`는 계속 `ResearchOnlyError`. `assert_promotable`은 계속 모든 입력에 예외.
- `lag_sensitivity`: SYNTHETIC 전용 60/120/300초 현재 봉 신선도 창 비교(eligible/labelable/WAIT/ENTER 참조/non-overlap/지연 제외). 최적값을 고르지 않는다(`recommendation=None`).

### research_labels 보완 (Codex 잔여 3건)

1. 정규 인코딩: 모든 mapping을 `{'$map': [[key, value]...]}`로 감싸 `{'$dec':'1'}` 같은 입력 dict가 Decimal/int/datetime 태그와 충돌하지 않는다(단사). 모든 `exclude_intervals`(미사용 포함, KST 정규화·정렬)·`cohort`·입력 범위·`source_binding`을 manifest에 기록하고 artifact hash에 포함한다.
2. 장 마감 경계: 계획된 청산 봉(예정 진입 `sched + horizon`)이 세션 안에서 끝나면 유효(15:08:02 결정 → 15:09 진입 → 15:29 청산 봉 OK; 15:09:02는 `HORIZON_PAST_SESSION_END`).
3. 지연 봉 결정 순서: 더 새로운 event 봉이 이미 알려진 시점의 결정은 `SUPERSEDED_BY_EARLIER_KNOWN_NEWER_BAR`(같은 순간이면 기존 `SUPERSEDED_SAME_DECISION_TIME`). 겹침 표본 정책은 적격·labelable 판정 뒤 실제 결정 시각 순으로 적용(`selection_exclusions`).
- 지연 정책: 과거 window·과거 지수 점은 완전하고 `available_at <= decision`이면 충분(과거 수신 지연만으로 거부하지 않음). 현재 결정 봉·현재 지수 점은 `max_bar_lateness_seconds` 신선도 한도. 진입은 결정 시각 **이후** 첫 정각 봉만. 미래 경로는 `label_known_at = max(path available_at)`(소급 없음), 기본은 지연을 허용하되 `timing`/`quality_flags`에 기록, `max_path_lateness_seconds`를 주면 초과 시 `LABEL_PATH_LATE_BAR`.
- 알려진 한계: 합성 fixture 기반이며 실제 RAW 분포·실제 후보 수는 검증되지 않았다. 이전 진단의 후보 수(60/120/300초 6089/51597/169595)는 정책 불일치·분모 불일치 가능성이 있어 이 구현의 실제 결과로 취급하지 않는다.

## RAW_RESEARCH 모드와 SYNTHETIC, 정식 관문 (정리)

- `SYNTHETIC`: `build_dataset`이 받는 유일한 origin. 합성 fixture로 배관만 검증하며 시장 증거가 아니다.
- `RAW_RESEARCH`: 실제 RAW를 승인된 고정 cohort·관측일·`available_at==collected_at` 가정으로만 다루는 연구 모드. `raw_snapshot`의 전용 경로로만 진입하고 `build_dataset(origin='RAW_RESEARCH')`는 계속 `ResearchOnlyError`다. 결과는 항상 `RESEARCH_ONLY`/`promotion_allowed=False`.
- 정식 관문(`label_admission`)은 두 모드 모두에서 `NOT_ADMITTED`이며 `assert_promotable`은 항상 예외다. RAW_RESEARCH 실행은 이 관문을 통과한 것이 아니다.
- 현재 결과 참고: LEARN-03 L2 실험(5,956 표본, 시간순 4,112/1,844, 로지스틱 AUC 0.563·정확도 0.595·다수 기준 0.777, 거래 방식 모두 음수)은 작업자 보고 값을 `auto_trader/static/research-snapshot.json`에 저장한 정적 스냅샷이며 장기 리서치 화면 "ML 연구 결과" 탭에 읽기 전용으로 표시된다. 표본 단위 수치이며 계좌 수익이 아니다. 승격 근거로 쓸 수 없다.
