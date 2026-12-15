# 시스템 아키텍처와 핵심 ERD

기준일: 2026-12-15. 소스(`auto_trader/`, `schema.sql`)와 기존 기술 문서를 정리한 개요이며 실행·DB 조회로 확인한 내용이 아닙니다. 상세는 [코드 구조](PROJECT_STRUCTURE.md), [DB·저장·백업](DATABASE.md), [단일 실행 경계](SINGLE_INSTANCE.md), [전략 계약](STRATEGY_CONTRACT.md)을 따릅니다.

## 시스템 아키텍처

```mermaid
flowchart LR
    UI["브라우저<br/>정적 HTML/JS<br/>(auto_trader/static)"] -->|HTTP| API["FastAPI 라우터<br/>(api/, middleware)"]
    API --> SVC["services / trading /<br/>PAPER 엔진 / 리서치"]
    SVC --> BRK["brokers/toss<br/>시세·계좌·주문"]
    SVC --> EXT["DART · 뉴스 · FRED<br/>(선택)"]
    SVC --> DB[("PostgreSQL<br/>schema.sql")]
    SVC -.-> VAULT["Windows DPAPI<br/>로컬 키 파일"]
    WK["수집·품질·거시 워커<br/>(ml/*_worker)"] --> BRK
    WK --> DB
    DB --> RES["연구 코드 (ml/)<br/>라벨·모델·비교"]
    RES --> SNAP["research-snapshot.json<br/>(정적, 읽기 전용 표시)"]
    SNAP --> UI
    LOCK["single_instance<br/>advisory lock"] -.->|"DB당 서버 1개 강제"| API
```

- 실제 주문(LIVE)은 PIN과 서버 안전 잠금(`LIVE_TRADING_ENABLED`, 코드 기본값 False)을 통과해야 하며 PAPER 경로와 분리되어 있습니다. 자동 LIVE 매매 경로는 없습니다.
- 수집 워커의 1분봉 수집은 코드·`.env.example` 기본값이 켜짐이고 일봉 수집(`ML_DAILY_COLLECTION_ENABLED`)은 기본 OFF입니다. 운영상 실제 수집은 현재 중단 상태라고 [현재 구현 상태](../CURRENT_STATE.md)에 기록되어 있으며 이 문서 작업에서 확인하지 않았습니다.
- 연구 결과는 앱 판단·주문에 연결되지 않고 정적 스냅샷으로만 화면에 표시됩니다(`promotion_allowed=False`).
- 단일 서버만 지원합니다. 같은 DB를 쓰는 두 번째 프로세스는 시작이 거부됩니다([SINGLE_INSTANCE.md](SINGLE_INSTANCE.md)).

## 핵심 ERD

`schema.sql`에 선언된 **실제 외래키(FK)는 실선**, FK 없이 값으로만 대응하는 **논리 관계는 점선**입니다. 전체 34개 테이블 중 인증·주문·PAPER·리서치·RAW 수집의 핵심만 그렸습니다(나머지 `favorite_stocks`, `long_term_watch*`, `live_asset_history`, `ml_*` 보조 테이블 등은 생략).

```mermaid
erDiagram
    admin_users ||--o{ auth_sessions : "FK CASCADE"
    admin_users ||--o| user_broker_connections : "FK CASCADE"
    admin_users ||--o{ broker_accounts : "FK CASCADE"
    admin_users ||--o{ live_orders : "FK RESTRICT"
    broker_accounts ||--o{ live_orders : "FK RESTRICT"
    live_orders ||--o{ live_order_events : "FK CASCADE"
    admin_users ||--o{ live_strategies : "FK CASCADE"
    live_strategies ||--o{ live_strategy_symbols : "FK CASCADE"
    admin_users |o--o{ accounts : "FK RESTRICT (nullable)"
    accounts ||--o| paper_account_state : "FK CASCADE"
    accounts ||--o| risk_settings : "FK CASCADE"
    long_term_analyses ||--o| long_term_recommendations : "FK CASCADE"
    ml_collection_runs |o--o{ ml_raw_candles : "FK SET NULL"
    accounts }o..o{ ml_strategy_decisions : "논리: account_id (FK 없음)"
    live_strategies }o..o{ ml_strategy_decisions : "논리: strategy_id (FK 없음)"

    admin_users {
        bigint id PK
    }
    accounts {
        bigint id PK
        text mode "PAPER만 허용"
        bigint user_id FK
    }
    live_orders {
        bigint id PK
        bigint user_id FK
        bigint broker_account_id FK
    }
    ml_collection_runs {
        bigint id PK
    }
    ml_raw_candles {
        text symbol "논리: 종목 코드"
        bigint collection_run_id FK
    }
    ml_strategy_decisions {
        bigint account_id "FK 없음"
        bigint strategy_id "FK 없음"
        text decision_key UK
    }
```

읽는 법과 주의:

- `accounts.mode`는 `PAPER`만 허용하는 CHECK 제약이 있어, 실제 계좌 주문은 `broker_accounts`→`live_orders` 경로로 분리됩니다.
- `ml_raw_candles`는 수집 실행(`ml_collection_runs`)이 지워져도 `SET NULL`로 남아 RAW가 보존됩니다. 같은 방식으로 일봉·유니버스 원장(`instrument_facts`, `ml_universe_members`, `ml_collection_tasks`)도 `collection_run_id`를 참조합니다(그림 생략).
- `ml_strategy_decisions`·`ml_strategy_candidates`는 FK 없이 값(`account_id`, `strategy_id`, 이름 사본)만 저장합니다. 의도는 문서로 확인하지 못했으며(추정: 판단 기록 보존), 참조 무결성을 DB가 강제하지 않는 것은 스키마상 사실입니다.
- 구형 8개 테이블(`positions`, `orders` 등)은 현재 `schema.sql`에 없습니다. 기존 DB의 제거는 별도 승인 migration 대상입니다([DATABASE.md](DATABASE.md)).
