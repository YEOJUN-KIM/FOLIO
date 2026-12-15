"""환경변수와 .env 파일에서 프로그램 설정을 읽는다."""

import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


def _integer(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


def _decimal(name: str, default: str) -> Decimal:
    return Decimal(os.getenv(name, default))


def _boolean(name: str, default: bool) -> bool:
    value = os.getenv(name, str(default)).strip().lower()
    return value in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    app_host: str
    app_port: int
    app_mode: str
    app_reload: bool
    session_minutes: int
    login_max_failures: int
    login_lock_minutes: int
    paper_fee_rate: Decimal
    paper_sell_tax_rate: Decimal
    paper_slippage_rate: Decimal
    paper_initial_cash: Decimal
    paper_ignore_min_cash_ratio: bool
    paper_ignore_daily_order_limit: bool
    watch_symbols: tuple[str, ...]
    strategy_interval_seconds: int
    strategy_short_period: int
    strategy_long_period: int
    order_quantity: int
    ml_data_collection_enabled: bool
    ml_data_collection_count: int
    ml_market_indicators: tuple[str, ...]
    ml_quality_report_hour: int
    ml_quality_report_minute: int
    ml_daily_collection_enabled: bool
    ml_daily_collection_symbols: tuple[str, ...]
    ml_daily_collection_lookback_days: int
    ml_daily_collection_budget_seconds: int
    ml_daily_collection_max_http_requests: int
    toss_client_id: str
    toss_client_secret: str
    toss_account: str
    toss_allowed_ip: str
    toss_api_base_url: str
    toss_ws_url: str
    dart_api_key: str
    dart_api_base_url: str
    long_term_scan_hour: int
    long_term_scan_minute: int
    openai_api_key: str
    ai_news_enabled: bool
    live_dry_run_ignore_financial_limits: bool
    live_trading_enabled: bool
    openai_model: str
    openai_api_base_url: str
    postgres_host: str
    postgres_port: int
    postgres_db: str
    postgres_user: str
    postgres_password: str

    @property
    def toss_api_ready(self) -> bool:
        return bool(self.toss_client_id and self.toss_client_secret)

    @property
    def postgres_ready(self) -> bool:
        return bool(self.postgres_db and self.postgres_user and self.postgres_password)


def load_settings() -> Settings:
    _load_env_file(PROJECT_ROOT / ".env")
    mode = os.getenv("APP_MODE", "PAPER").upper()
    if mode != "PAPER":
        raise ValueError("현재 버전은 안전을 위해 APP_MODE=PAPER만 지원합니다.")

    watch_symbols = tuple(
        symbol.strip()
        for symbol in os.getenv(
            "WATCH_SYMBOLS", "005930,000660,005380,035420,035720,005490,051910,006400,105560,055550"
        ).split(",")
        if symbol.strip()
    )
    ml_market_indicators = tuple(
        symbol.strip().upper()
        for symbol in os.getenv("ML_MARKET_INDICATORS", "KOSPI,KOSDAQ").split(",")
        if symbol.strip()
    )

    settings = Settings(
        app_host=os.getenv("APP_HOST", "127.0.0.1"),
        app_port=_integer("APP_PORT", 8000),
        app_mode=mode,
        app_reload=_boolean("APP_RELOAD", False),
        session_minutes=_integer("SESSION_MINUTES", 720),
        login_max_failures=_integer("LOGIN_MAX_FAILURES", 5),
        login_lock_minutes=_integer("LOGIN_LOCK_MINUTES", 15),
        paper_fee_rate=_decimal("PAPER_FEE_RATE", "0.00015"),
        paper_sell_tax_rate=_decimal("PAPER_SELL_TAX_RATE", "0.002"),
        paper_slippage_rate=_decimal("PAPER_SLIPPAGE_RATE", "0.0005"),
        paper_initial_cash=_decimal("PAPER_INITIAL_CASH", "10000000"),
        paper_ignore_min_cash_ratio=_boolean("PAPER_IGNORE_MIN_CASH_RATIO", False),
        paper_ignore_daily_order_limit=_boolean("PAPER_IGNORE_DAILY_ORDER_LIMIT", False),
        watch_symbols=watch_symbols,
        strategy_interval_seconds=_integer("STRATEGY_INTERVAL_SECONDS", 2),
        strategy_short_period=_integer("STRATEGY_SHORT_PERIOD", 5),
        strategy_long_period=_integer("STRATEGY_LONG_PERIOD", 20),
        order_quantity=_integer("ORDER_QUANTITY", 1),
        ml_data_collection_enabled=_boolean("ML_DATA_COLLECTION_ENABLED", True),
        ml_data_collection_count=_integer("ML_DATA_COLLECTION_COUNT", 20),
        ml_market_indicators=ml_market_indicators,
        ml_quality_report_hour=_integer("ML_QUALITY_REPORT_HOUR", 15),
        ml_quality_report_minute=_integer("ML_QUALITY_REPORT_MINUTE", 40),
        ml_daily_collection_enabled=_boolean("ML_DAILY_COLLECTION_ENABLED", False),
        ml_daily_collection_symbols=tuple(dict.fromkeys(
            symbol.strip().upper() for symbol in os.getenv("ML_DAILY_COLLECTION_SYMBOLS", "").split(",")
            if symbol.strip())),
        ml_daily_collection_lookback_days=_integer("ML_DAILY_COLLECTION_LOOKBACK_DAYS", 10),
        ml_daily_collection_budget_seconds=_integer("ML_DAILY_COLLECTION_BUDGET_SECONDS", 240),
        ml_daily_collection_max_http_requests=_integer("ML_DAILY_COLLECTION_MAX_HTTP_REQUESTS", 60),
        toss_client_id=os.getenv("TOSS_CLIENT_ID", ""),
        toss_client_secret=os.getenv("TOSS_CLIENT_SECRET", ""),
        toss_account=os.getenv("TOSS_ACCOUNT", ""),
        toss_allowed_ip=os.getenv("TOSS_ALLOWED_IP", ""),
        toss_api_base_url=os.getenv("TOSS_API_BASE_URL", "https://openapi.tossinvest.com"),
        toss_ws_url=os.getenv("TOSS_WS_URL", "wss://openapi-ws.tossinvest.com/ws/v1"),
        dart_api_key=os.getenv("DART_API_KEY", ""),
        dart_api_base_url=os.getenv("DART_API_BASE_URL", "https://opendart.fss.or.kr/api"),
        long_term_scan_hour=_integer("LONG_TERM_SCAN_HOUR", 4),
        long_term_scan_minute=_integer("LONG_TERM_SCAN_MINUTE", 30),
        openai_api_key=os.getenv("OPENAI_API_KEY", ""),
        ai_news_enabled=_boolean("AI_NEWS_ENABLED", False),
        live_dry_run_ignore_financial_limits=_boolean("LIVE_DRY_RUN_IGNORE_FINANCIAL_LIMITS", False),
        live_trading_enabled=_boolean("LIVE_TRADING_ENABLED", False),
        openai_model=os.getenv("OPENAI_MODEL", "gpt-6-luna"),
        openai_api_base_url=os.getenv("OPENAI_API_BASE_URL", "https://api.openai.com/v1"),
        postgres_host=os.getenv("POSTGRES_HOST", "127.0.0.1"),
        postgres_port=_integer("POSTGRES_PORT", 5432),
        postgres_db=os.getenv("POSTGRES_DB", "auto_trader"),
        postgres_user=os.getenv("POSTGRES_USER", "postgres"),
        postgres_password=os.getenv("POSTGRES_PASSWORD", ""),
    )
    if settings.strategy_short_period >= settings.strategy_long_period:
        raise ValueError("STRATEGY_SHORT_PERIOD는 STRATEGY_LONG_PERIOD보다 작아야 합니다.")
    if not 1 <= settings.ml_data_collection_count <= 10000:
        raise ValueError("ML_DATA_COLLECTION_COUNT는 1부터 10000 사이여야 합니다.")
    if any(symbol not in {"KOSPI", "KOSDAQ"} for symbol in settings.ml_market_indicators):
        raise ValueError("ML_MARKET_INDICATORS 1분봉은 KOSPI,KOSDAQ만 지원합니다.")
    if not 0 <= settings.ml_quality_report_hour <= 23 or not 0 <= settings.ml_quality_report_minute <= 59:
        raise ValueError("ML 품질 보고서 시각은 00:00부터 23:59 사이여야 합니다.")
    if len(settings.ml_daily_collection_symbols) > 30 or any(
            not symbol.isalnum() or not symbol.isascii() for symbol in settings.ml_daily_collection_symbols):
        raise ValueError("ML_DAILY_COLLECTION_SYMBOLS는 영숫자 종목 코드 30개 이하여야 합니다.")
    if not 1 <= settings.ml_daily_collection_lookback_days <= 60:
        raise ValueError("ML_DAILY_COLLECTION_LOOKBACK_DAYS는 1부터 60 사이여야 합니다.")
    if not 10 <= settings.ml_daily_collection_budget_seconds <= 900:
        raise ValueError("ML_DAILY_COLLECTION_BUDGET_SECONDS는 10부터 900 사이여야 합니다.")
    if not 1 <= settings.ml_daily_collection_max_http_requests <= 200:
        raise ValueError("ML_DAILY_COLLECTION_MAX_HTTP_REQUESTS는 1부터 200 사이여야 합니다.")
    if not 0 <= settings.long_term_scan_hour <= 23 or not 0 <= settings.long_term_scan_minute <= 59:
        raise ValueError("장기분석 자동 갱신 시각은 00:00부터 23:59 사이여야 합니다.")
    return settings


settings = load_settings()
