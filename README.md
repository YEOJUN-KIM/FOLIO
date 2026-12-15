# FOLIO

**투자 정보를 탐색하고, 나만의 투자 전략을 검증하는 개인 투자 관리 서비스**

![Python](https://img.shields.io/badge/Python-3776AB?style=flat-square&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-4169E1?style=flat-square&logo=postgresql&logoColor=white)
![JavaScript](https://img.shields.io/badge/JavaScript-F7DF1E?style=flat-square&logo=javascript&logoColor=black)
![scikit-learn](https://img.shields.io/badge/scikit--learn-F7931E?style=flat-square&logo=scikitlearn&logoColor=white)

FOLIO는 국내 주식 탐색부터 기업 리서치, 자산 관리, 모의매매까지 하나의 웹 인터페이스에서 이용할 수 있도록 구성한 개인 투자 관리 애플리케이션입니다.

시장 정보를 확인하고 관심 기업을 관리하며, 투자 전략을 실제 자금 투입 없이 시험할 수 있습니다. 수집한 시장 데이터를 활용한 머신러닝 연구 환경도 함께 제공합니다.

## 주요 기능

| 기능 | 소개 |
| :--- | :--- |
| **주식 탐색** | 국내 주식 검색, 주가 차트, 기업 정보, 뉴스 및 관심종목 관리 |
| **장기 리서치** | 기업 분석 점수와 등급 확인, 관심 기업 저장 및 투자 메모 관리 |
| **모의매매 (PAPER)** | 전략과 투자 한도를 설정하고 모의 운용, 체결 기록 및 손익 추이 확인 |
| **자산 관리** | 토스증권 API 연동을 통한 계좌 및 자산 현황 조회, 수동 주문 |
| **시장 데이터 및 ML 연구** | 1분봉 원본 데이터 수집, 품질 관리, 전략 기준선 비교 및 모델 연구 |
| **계정 및 보안** | 로그인, 세션 관리, PIN 화면 잠금 및 주문 인증 |

## 서비스 화면

### 모의매매 · 운용 홈

모의 총자산, 손익과 자산 추이를 한눈에 확인하고 전략 운용 상태를 관리합니다.

![PAPER 운용 홈](docs/screenshots/paper-home-synthetic.png)

### 투자 내역 및 운용 설정

<table>
  <tr>
    <th width="50%">투자 내역</th>
    <th width="50%">운용 설정</th>
  </tr>
  <tr>
    <td><img src="docs/screenshots/paper-history-synthetic.png" alt="모의매매 투자 내역"></td>
    <td><img src="docs/screenshots/paper-settings-synthetic.png" alt="모의매매 운용 설정"></td>
  </tr>
  <tr>
    <td>매매·관망 판단과 손익 기록을 확인합니다.</td>
    <td>자동 운용에 사용할 투자 금액 한도를 설정합니다.</td>
  </tr>
</table>

### ML 연구 결과

시장 데이터를 활용한 모델 평가와 전략 기준선 비교 결과를 확인합니다.

![ML 연구 결과](docs/screenshots/research-ml-snapshot.png)

> PAPER 화면은 합성 시장 데이터로 실제 UI를 실행한 예시입니다. ML 화면은 과거 연구 스냅샷이며 모델의 우위나 수익성을 입증하지 않습니다. [시연 환경 및 재현 방법](docs/technical/DEMO_SCREENSHOTS.md)

## 기술 스택

| 영역 | 기술 |
| :--- | :--- |
| Backend | Python 3, FastAPI |
| Frontend | HTML, CSS, Vanilla JavaScript |
| Database | PostgreSQL, psycopg |
| Data & ML | scikit-learn, 시장 데이터 수집 및 연구 파이프라인 |
| External API | 토스증권, OpenDART, FRED |
| Test | Python unittest, JavaScript, Playwright |

## 시스템 아키텍처

```mermaid
flowchart TD
    UI["Web Interface"] --> API["FastAPI"]
    API --> Market["시장 정보 · 기업 리서치"]
    API --> Paper["PAPER 모의매매"]
    API --> Account["계좌 조회 · 수동 주문"]
    Market --> External["외부 데이터 API"]
    Account --> External
    Paper --> DB[("PostgreSQL")]
    Market --> DB
    Account --> DB
    Worker["시장 데이터 수집 · 품질 관리"] --> External
    Worker --> DB
    DB --> Research["ML 연구 · 모델 평가"]
    Research --> Snapshot["연구 스냅샷"]
    Snapshot --> UI
```

PAPER 모의매매와 실제 주문 경로를 분리하고, 연구 결과는 주문 시스템과 연결하지 않는 구조입니다.

[상세 아키텍처 및 데이터베이스 ERD →](docs/technical/ARCHITECTURE.md)

## 프로젝트 구조

```text
FOLIO/
├── auto_trader/                # 애플리케이션
│   ├── api/                    # HTTP API 및 라우팅
│   ├── services/               # 서비스 로직
│   ├── trading/                # 전략 및 매매 엔진
│   ├── brokers/
│   │   └── toss/               # 증권사 API 연동
│   ├── ml/                     # 데이터 수집 · 품질 관리 · 연구
│   ├── static/                 # 웹 인터페이스
│   ├── main.py                 # FastAPI 진입점
│   ├── database.py             # DB 연결 및 초기화
│   └── schema.sql              # 데이터베이스 스키마
│
├── scripts/                    # 실행 및 관리 도구
├── tests/                      # 자동화 테스트
├── docs/
│   ├── guides/                 # 설치 및 실행 안내
│   ├── specs/                  # 기능 사양
│   ├── technical/              # 시스템 설계 및 기술 문서
│   ├── machine-learning/       # 데이터 및 ML 연구
│   └── screenshots/            # 서비스 화면
│
├── FOLIO.cmd                   # Windows 간편 실행
├── requirements.txt            # 기본 의존성
├── requirements-ml.txt         # ML 연구 의존성
├── .env.example                # 환경 설정 예시
└── README.md
```

## 시작하기

FOLIO는 Windows 로컬 환경에서 실행하는 웹 애플리케이션입니다.

1. 저장소를 내려받고 Python 및 PostgreSQL 환경을 준비합니다.
2. [Windows 설치 안내](docs/guides/INSTALL_WINDOWS.md)에 따라 데이터베이스와 환경 변수를 설정합니다.
3. 프로젝트 폴더의 `FOLIO.cmd`를 실행합니다.
4. 브라우저에서 `http://127.0.0.1:8000`에 접속합니다.

처음 실행하거나 모의 시연을 할 때는 실제 계좌·운영 DB와 분리된 환경을 사용하고, LIVE 주문 잠금을 유지하세요. 외부 연동 없이 시험할 경우 AI 뉴스 및 ML 수집(1분봉·일봉)도 명시적으로 비활성화해야 합니다. 자세한 설정은 [시연 환경 안내](docs/technical/DEMO_SCREENSHOTS.md)를 참고하세요.

## 문서

| 문서 | 내용 |
| :--- | :--- |
| [시스템 아키텍처 및 ERD](docs/technical/ARCHITECTURE.md) | 시스템 구성과 데이터베이스 관계 |
| [프로젝트 구조](docs/technical/PROJECT_STRUCTURE.md) | 모듈 구성 및 역할 |
| [PAPER 전략 사양](docs/specs/PAPER_STRATEGY.md) | 모의 운용과 전략 동작 기준 |
| [머신러닝 연구](docs/machine-learning/README.md) | 데이터 수집 및 모델 연구 |
| [구현 상태](docs/CURRENT_STATE.md) | 구현 범위와 검증 현황 |
| [전체 문서](docs/README.md) | 상세 기술 문서 및 개발 기록 |

---

FOLIO는 개인 개발 프로젝트입니다. LIVE 자동매매는 제공하지 않으며, ML 연구는 투자 판단 및 주문과 분리되어 있습니다. 실운영 적합성이나 수익성을 보장하지 않습니다.
