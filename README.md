# FOLIO

국내주식 조회, 장기 리서치, 모의 전략 검증과 토스증권 실제 계좌·수동 주문을 한곳에서 다루는 개인용 투자 도구입니다.

## 현재 제공하는 기능

- 아이디·비밀번호 로그인, 12시간 세션 연장, PIN 화면 잠금·주문 인증
- 국내주식 탐색, 상세 차트, 기업정보, 뉴스와 관심종목
- 장기 리서치 점수·등급, 추천 기업과 저장한 기업·기업 메모
- 저장한 전략을 실제 시세로 검증하는 모의 자동매매와 휴장일·거래 시간 제한
- 토스증권 LIVE 자산 조회와 안전장치가 적용된 수동 주문
- 전략 설정, 투자 한도, 현재 판단과 주문 기록

현재 구현 범위와 제한은 [문서 안내](docs/README.md)에서 확인할 수 있습니다.
개발 배경·구성·설계 선택·검증 근거는 [프로젝트 소개](docs/PROJECT_OVERVIEW.md)에 정리했습니다.
자동매매 머신러닝 학습 과정은 [머신러닝 문서](docs/machine-learning/README.md)에 단계별로 정리했습니다.

## 프로젝트 성격과 범위

개인용 투자 도구의 **포트폴리오용 틀**입니다. 실제 운용을 전제로 계속 개발하지 않으며, 수익성이나 운영 준비 상태를 주장하지 않습니다. 실제 자동매매(LIVE)는 구현하지 않았고, 구현된 것은 조회·리서치·모의(PAPER) 검증·수동 주문입니다. 학습 모델은 모의·실거래 어디에도 연결되어 있지 않습니다.

## 구조와 스택

- Python 3 · FastAPI(REST) · PostgreSQL(psycopg) · 바닐라 HTML/JS 정적 화면(`auto_trader/static`).
- `auto_trader/api` 라우터 → `services`/`trading`/`brokers` → `database`. 머신러닝·연구 코드는 `auto_trader/ml`(선택 설치: `requirements-ml.txt`, scikit-learn 등).
- 상세는 [코드 구조](docs/technical/PROJECT_STRUCTURE.md), [DB](docs/technical/DATABASE.md).

## 연구 실험 (연구 전용)

1분봉 RAW → 연구 라벨 → 기본 모델 1개 → MA10/40 규칙·무거래와 비교하는 최소 파이프라인(`auto_trader/ml/research_e2e.py`)을 실행했습니다. 결과는 **장기 리서치 화면의 "ML 연구 결과" 탭**(`/long-term#ml`)에 저장된 정적 스냅샷(`auto_trader/static/research-snapshot.json`)으로 읽기 전용 표시됩니다. 실시간 지표가 아닙니다.

| 항목 | 값 |
| --- | --- |
| RAW 범위 | 2026-10-02 ~ 12-07, 22종목 (종목 231,330행 / 지수 20,908행) |
| 비중첩 표본 | 5,956 (학습 4,112: 10/12–11/09 · 검증 1,844: 11/10–12/01, 시간순) |
| 로지스틱 회귀 | AUC 0.563 · 정확도 0.595 (다수 클래스 기준 0.777) |
| 진입당 평균 순수익 | MA10/40 -31.2bp(36회) · 모델 -45.7bp(713회) · 전부 진입 -40.5bp · 무거래 0 |

해석: 모델은 다수 클래스 기준보다 낮았고 거래한 모든 방식이 음수였습니다. bp는 라벨 표본별 수치이며 계좌 수익률이 아닙니다. 검증은 8거래일뿐이고 비용·캘린더·수정주가·시점 유니버스는 미검증입니다. 결과는 승격 불가(RESEARCH_ONLY)입니다. 정책은 [전략 계약](docs/technical/STRATEGY_CONTRACT.md).

재현(선택): 이미 수집된 RAW가 들어 있는 PostgreSQL이 필요합니다. 코드는 읽기 전용 트랜잭션으로만 조회하지만 운영 DB를 가리키지 않도록 설정을 확인한 뒤 사용자가 직접 실행합니다. 기대 digest와 다르면 중단합니다. 다른 DB에서는 재현되지 않습니다.

```powershell
.\.venv\Scripts\python.exe -m auto_trader.ml.research_e2e --summary-out summary.json
```

## 안전 기본값

- 재시작 후 모의 전략은 정지 상태, 수집·연구 워커 기능은 기본 OFF입니다.
- LIVE 주문은 PIN과 서버 안전 잠금을 모두 통과해야 합니다. 개발 중에는 잠금을 해제하지 않습니다.
- 연구 결과는 PAPER·LIVE로 승격되지 않습니다(`promotion_allowed=False`).

## 미완성·범위 밖

실제 자동매매, 모델의 모의 판단 연결, 다중 구간 검증·통계 검정, 뉴스·공시 분석(FMI) 전체, 운영 배포는 구현하지 않았습니다. 전체 현황은 [현재 구현 상태](docs/CURRENT_STATE.md), [머신러닝 현황](docs/machine-learning/CURRENT_PROGRESS.md).

## 로컬 실행

Windows에서는 프로젝트 폴더의 **FOLIO.cmd**를 더블클릭합니다.

- 처음 실행할 때 가상환경과 기본 패키지를 준비합니다. `.env`가 없으면 예시를 복사하고 DB 설정을 안내합니다.
- 평소에는 DB 확인 → 꺼진 PostgreSQL 서비스 시작 → 서버 시작 → 브라우저 열기를 이어서 처리합니다.
- 이미 같은 폴더의 서버가 켜져 있으면 화면만 열어 중복 실행하지 않습니다.
- 실행 창을 유지하고 종료할 때 **Ctrl+C**를 누릅니다. 브라우저를 닫아도 서버는 계속 실행됩니다. DB 서비스는 유지합니다.
- 재시작 후 모의 전략은 정지 상태입니다. 사이트에서 전략 시작을 눌러야 합니다.

새 PC의 Python·PostgreSQL 설치와 최초 DB 생성은 [Windows 설치 안내](docs/guides/INSTALL_WINDOWS.md)를 따릅니다. 기본 주소는 `http://127.0.0.1:8000`입니다. 머신러닝 학습 패키지는 별도 선택 설치이며 일반 실행에서는 설치하지 않습니다.

개발 중 직접 서버만 실행하려면 `.\.venv\Scripts\python.exe -m auto_trader`를 사용할 수 있습니다.

## 개발 확인

```powershell
python -m unittest discover -s tests -v
```

실계좌 주문은 별도 PIN과 서버 안전 잠금을 모두 통과해야 합니다. 개발 중에는 안전 잠금을 해제하지 않는 것을 기본으로 합니다.
