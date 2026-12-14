"""DATA-02 migration checks. Runs ONLY against an isolated loopback test PostgreSQL (never 5432, never the app's settings).

The connection is configured explicitly through FOLIO_TEST_PG_* variables, not through the application's settings / .env:
    FOLIO_TEST_PG_HOST (default 127.0.0.1), FOLIO_TEST_PG_PORT (required, not 5432/8000),
    FOLIO_TEST_PG_USER (must start with folio_mvp_test_), FOLIO_TEST_PG_PASSWORD, FOLIO_TEST_PSQL (path to psql).
That role needs CREATEDB. Every test creates and drops its own database (folio_mvp_test_t<hex>), because the
migrations target the FIXED public schema. Migrations are executed with the real executor (psql), not psycopg.
Synthetic, non-sensitive data only. No network, no operating DB.
"""
import builtins
import contextlib
import hashlib
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import errors, sql
from psycopg.rows import dict_row

import auto_trader

# ---- common isolation guard (installed at import, BEFORE any application module is imported) ------------------------------
# Refuses every PostgreSQL connection that is not loopback on exactly FOLIO_TEST_PG_PORT (never 5432/8000), whichever way it is
# configured: host/hostaddr/port/service/passfile in the conninfo, PG* environment variables (PGHOSTADDR overrides host!), and
# child libpq programs (psql/pg_dump/pg_restore) whose argv and environment are pinned explicitly.
FORBIDDEN_PORTS = (5432, 8000)
LOOPBACK = ("127.0.0.1", "localhost", "::1")
PG_TOOLS = ("psql", "pg_dump", "pg_restore", "pg_dumpall", "pg_isready", "createdb", "dropdb")
_ENV_PIN = ("PGHOST", "PGHOSTADDR", "PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE", "PGSERVICE", "PGSERVICEFILE", "PGPASSFILE",
            "PGOPTIONS", "PGCONNECT_TIMEOUT", "PGSYSCONFDIR", "PGSSLMODE", "PGTARGETSESSIONATTRS", "PGSSLROOTCERT", "PGSSLCERT", "PGSSLKEY")


# Only session settings the isolated tests deliberately pin; PGOPTIONS cannot redirect host/port, but anything else is refused anyway.
SAFE_PGOPTIONS = re.compile(r"-c (?:search_path=[\w,]+|default_transaction_isolation=(?:serializable|repeatable\\ read|read\\ committed))")


def guard_conninfo(args, kwargs):
    info = {}
    if args and isinstance(args[0], str):
        info.update(psycopg.conninfo.conninfo_to_dict(args[0]))
    info.update({k: v for k, v in kwargs.items() if v is not None})
    host, port = str(info.get("host", "")), str(info.get("port", ""))
    allowed = os.environ.get("FOLIO_TEST_PG_PORT", "")
    for key in ("hostaddr", "service", "passfile", "servicefile", "sslrootcert", "options"):
        if info.get(key):
            raise RuntimeError(f"connection guard: conninfo key {key!r} is not allowed in tests")
    if host not in LOOPBACK or not port.isdigit() or int(port) in FORBIDDEN_PORTS or port != allowed:
        raise RuntimeError(f"connection guard: refusing host={host!r} port={port!r}; only loopback FOLIO_TEST_PG_PORT={allowed!r} is allowed")
    leaked = [k for k in os.environ if k in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGHOST", "PGPORT")]
    if leaked:
        raise RuntimeError(f"connection guard: libpq environment variables present ({', '.join(sorted(leaked))}); they can silently redirect a connection")


def child_env(password=None, **extra):
    """Environment for a child libpq program: PG* inherited from the parent is dropped, then pinned explicitly (loopback, test port)."""
    env = {k: v for k, v in os.environ.items() if k not in _ENV_PIN and not k.upper().startswith("PG")}
    env.update(PGHOST=os.environ.get("FOLIO_TEST_PG_HOST", "127.0.0.1"), PGPORT=os.environ.get("FOLIO_TEST_PG_PORT", ""),
               PGUSER=os.environ.get("FOLIO_TEST_PG_USER", ""), PGCONNECT_TIMEOUT="5", PGSSLMODE="disable")
    if password is not None:
        env["PGPASSWORD"] = password
    env.update(extra)
    return env


def guard_child_argv(argv):
    """argv of a PostgreSQL client tool must name the loopback host and the isolated port explicitly (-h/-p, not a URI or a service)."""
    allowed = os.environ.get("FOLIO_TEST_PG_PORT", "")
    argv = [os.fsdecode(a) for a in argv]
    host = port = None
    for i, a in enumerate(argv):
        if a == "-h" and i + 1 < len(argv):
            host = argv[i + 1]
        elif a == "-p" and i + 1 < len(argv):
            port = argv[i + 1]
        elif a.startswith(("--host=", "--port=")):
            raise RuntimeError("child guard: use '-h HOST -p PORT' as separate arguments")
        elif i and argv[i - 1] != "-v" and re.match(r"^(postgres(ql)?://|.*\b(host|hostaddr|port|service)=)", a):
            raise RuntimeError("child guard: connection strings/URIs/services are not allowed for client tools")
    if host not in LOOPBACK or not port or not port.isdigit() or int(port) in FORBIDDEN_PORTS or port != allowed:
        raise RuntimeError(f"child guard: {Path(argv[0]).name} must run with -h loopback -p FOLIO_TEST_PG_PORT={allowed!r}, got host={host!r} port={port!r}")


def guarded_child_env(explicit_env):
    """Environment a PostgreSQL client tool really gets. PG* from the parent (or from an explicit env) is dropped and pinned to loopback/test port;
    only an EXPLICITLY passed PGOPTIONS that matches the safe list survives (the tests pin isolation level / search_path with it). An inherited
    PGOPTIONS is never trusted, and an explicit unsafe one is refused."""
    env = dict(explicit_env if explicit_env is not None else os.environ)
    password = env.get("PGPASSWORD")
    options = env.get("PGOPTIONS") if explicit_env is not None else None
    env = {kk: vv for kk, vv in env.items() if not kk.upper().startswith("PG")}
    env.update({kk: vv for kk, vv in child_env(password=password).items() if kk.startswith("PG")})
    if options is not None:
        if not SAFE_PGOPTIONS.fullmatch(options):
            raise RuntimeError(f"child guard: PGOPTIONS {options!r} is not on the explicit safe list")
        env["PGOPTIONS"] = options
    return env


def install_connection_guard():
    if getattr(psycopg, "_folio_data05_guard", False):
        return
    real_classmethod = psycopg.Connection.connect.__func__
    real_module_connect = psycopg.connect

    def guarded_classmethod(cls, *args, **kwargs):
        guard_conninfo(args, kwargs)
        return real_classmethod(cls, *args, **kwargs)

    def guarded_module_connect(*args, **kwargs):
        guard_conninfo(args, kwargs)
        return real_module_connect(*args, **kwargs)

    real_init = subprocess.Popen.__init__

    def guarded_popen(self, args, *a, **k):
        argv = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args)
        if argv and Path(os.fsdecode(argv[0])).stem.lower() in PG_TOOLS:
            guard_child_argv(argv)
            env = guarded_child_env(k.get("env"))
            k["env"] = env
        return real_init(self, args, *a, **k)

    psycopg.Connection.connect = classmethod(guarded_classmethod)
    psycopg.connect = guarded_module_connect       # d02.connect() calls psycopg.connect(...): both entry points are guarded
    subprocess.Popen.__init__ = guarded_popen      # subprocess.run/check_output go through Popen
    psycopg._folio_data05_guard = True


install_connection_guard()

ENV_ACCESS = []   # every attempt to READ/OPEN a .env file (or to change os.environ) while the application modules below were imported: must stay empty
ENV_PROBES = []   # existence checks on .env files that the guard answered with False (the loader's own `if not path.exists(): return`)


@contextlib.contextmanager
def env_files_blocked(seen=None):
    """Importing the application settings module loads the project .env file. While this guard is active no .env* file can
    be seen (exists() is False) or opened (PermissionError); every attempt is recorded in `seen` and os.environ must not change."""
    seen = ENV_ACCESS if seen is None else seen
    real = dict(exists=Path.exists, read_text=Path.read_text, read_bytes=Path.read_bytes, path_open=Path.open, open=builtins.open)

    def is_env(path):
        try:
            return Path(path).name.lower().startswith(".env")
        except TypeError:
            return False

    def deny(path, how):
        seen.append((how, str(path)))
        raise PermissionError(f".env access is blocked in tests: {path}")

    def exists(self, *a, **k):
        if is_env(self):
            ENV_PROBES.append(str(self))
            return False
        return real["exists"](self, *a, **k)

    def guarded(name):
        def wrapper(self, *a, **k):
            if is_env(self):
                deny(self, name)
            return real[name](self, *a, **k)
        return wrapper

    def guarded_open(file, *a, **k):
        if isinstance(file, (str, bytes, os.PathLike)) and is_env(os.fsdecode(file)):
            deny(file, "open")
        return real["open"](file, *a, **k)

    environ_before = dict(os.environ)
    Path.exists, Path.read_text, Path.read_bytes, Path.open, builtins.open = (
        exists, guarded("read_text"), guarded("read_bytes"), guarded("path_open"), guarded_open)
    try:
        yield seen
    finally:
        Path.exists, Path.read_text, Path.read_bytes, Path.open, builtins.open = (
            real["exists"], real["read_text"], real["read_bytes"], real["path_open"], real["open"])
        if dict(os.environ) != environ_before:
            seen.append(("environ-changed", ""))


def import_isolated(*names):
    """Import application modules (which load settings/.env at import time) with every .env access blocked."""
    with env_files_blocked():
        return [importlib.import_module(name) for name in names]


# Done at module import, i.e. BEFORE any test body can pull in auto_trader.settings through a lazy import.
import_isolated("auto_trader.settings", "auto_trader.database", "auto_trader.ml.gap_repair", "auto_trader.ml.data_pipeline",
                "auto_trader.ml.backtest", "auto_trader.ml.data_readiness")

MIGRATIONS = Path(auto_trader.__file__).parent / "migrations"
SCHEMA_SQL = Path(auto_trader.__file__).parent / "schema.sql"
# The 37-table schema.sql as it was BEFORE DATA-02/DATA-05 (the shape of an existing operating DB). DATA-02 tests (and the DATA-05 migration tests that
# build on them) start from it; the CURRENT auto_trader/schema.sql (34 tables, no legacy tables) is tested separately via SCHEMA_SQL.
BASELINE_37_SQL = Path(__file__).resolve().parent / "fixtures" / "data02_baseline_schema_37.sql"
NEW_TABLES = ("market_sessions", "instrument_facts", "ml_universe_members", "ml_quote_snapshots", "ml_collection_tasks")
RUN_NEW_COLUMNS = ("params", "price_adjustment", "provider_ref", "trade_date")
CAND_NEW_COLUMNS = ("horizon_style", "decision_class", "exclusion_code", "pre_state")
M001, R001 = "001_data02_additive.sql", "001_data02_additive_rollback.sql"
M002, R002 = "002_candidates_v1_extension.sql", "002_candidates_v1_extension_rollback.sql"
UTC = timezone.utc
T0 = datetime(2026, 10, 5, 0, 0, tzinfo=UTC)  # 09:00 KST
OTHER_ROLE = "folio_mvp_test_other"  # NOLOGIN role the test owner may SET ROLE to (created by the test cluster setup)


class PgConfig:
    host = os.environ.get("FOLIO_TEST_PG_HOST", "127.0.0.1")
    port = os.environ.get("FOLIO_TEST_PG_PORT", "")
    user = os.environ.get("FOLIO_TEST_PG_USER", "")
    password = os.environ.get("FOLIO_TEST_PG_PASSWORD", "")
    psql = os.environ.get("FOLIO_TEST_PSQL") or shutil.which("psql") or ""


def require_isolated():
    cfg = PgConfig
    if not cfg.port or not cfg.user:
        raise unittest.SkipTest("FOLIO_TEST_PG_PORT / FOLIO_TEST_PG_USER not set: no isolated test PostgreSQL configured")
    if int(cfg.port) in (5432, 8000) or cfg.host not in ("127.0.0.1", "localhost", "::1"):
        raise unittest.SkipTest("test DB must be loopback on a non-default port")
    if not cfg.user.startswith("folio_mvp_test_"):
        raise unittest.SkipTest("test role must start with folio_mvp_test_")
    if not cfg.psql or not Path(cfg.psql).exists():
        raise unittest.SkipTest("psql (the real migration executor) not found; set FOLIO_TEST_PSQL")


def connect(dbname="postgres", autocommit=True, row_factory=None):
    kwargs = dict(row_factory=row_factory) if row_factory else {}
    return psycopg.connect(host=PgConfig.host, port=int(PgConfig.port), dbname=dbname, user=PgConfig.user,
                           password=PgConfig.password, connect_timeout=5, autocommit=autocommit, **kwargs)


def seed_all(conn):
    """One synthetic row in every one of the 37 base tables (FK order)."""
    x = conn.execute
    x("INSERT INTO stocks VALUES ('T001','Synthetic A','KOSPI'),('T002','Synthetic B','KOSDAQ')")
    uid = x("INSERT INTO admin_users(username,password_hash) VALUES ('synthetic-user','not-a-real-hash') RETURNING id").fetchone()[0]
    aid = x("INSERT INTO accounts(name,mode,initial_cash,cash,user_id) VALUES ('synthetic-acct','PAPER',1000000,900000,%s) RETURNING id", (uid,)).fetchone()[0]
    x("INSERT INTO positions VALUES (%s,'T001',3,100)", (aid,))
    run = x("INSERT INTO strategy_runs(settings) VALUES ('{}') RETURNING id").fetchone()[0]
    sig = x("INSERT INTO signals(run_id,symbol,side,reason,outcome) VALUES (%s,'T001','BUY','r','o') RETURNING id", (run,)).fetchone()[0]
    oid = x("INSERT INTO orders(account_id,request_id,signal_id,symbol,side,quantity,price,status,message) "
            "VALUES (%s,'req-1',%s,'T001','BUY',3,100,'FILLED','m') RETURNING id", (aid, sig)).fetchone()[0]
    x("INSERT INTO executions(order_id,quantity,price) VALUES (%s,3,100)", (oid,))
    x("INSERT INTO order_events(order_id,status,message) VALUES (%s,'FILLED','m')", (oid,))
    x("INSERT INTO cash_transactions(account_id,order_id,amount,balance,reason) VALUES (%s,%s,-300,900000,'buy')", (aid, oid))
    x("INSERT INTO application_owner(user_id) VALUES (%s)", (uid,))
    x("INSERT INTO user_broker_connections(user_id,source,identity_hash) VALUES (%s,'LOCAL','synthetic-identity')", (uid,))
    x("INSERT INTO user_paper_preferences(user_id) VALUES (%s)", (uid,))
    x("INSERT INTO auth_sessions(user_id,token_hash,csrf_token,expires_at) VALUES (%s,'synthetic-token','c',%s)", (uid, T0 + timedelta(days=1)))
    x("INSERT INTO favorite_stocks(user_id,symbol,name,market,security_type) VALUES (%s,'T001','Synthetic A','KOSPI','STOCK')", (uid,))
    sid = x("INSERT INTO live_strategies(user_id,name,symbol,stock_name,short_period,long_period,order_quantity,take_profit_rate,"
            "stop_loss_rate,max_holding_days,trading_start,trading_end,daily_order_limit,cooldown_minutes) "
            "VALUES (%s,'s1','T001','Synthetic A',5,20,1,1,1,1,'09:00','15:00',1,1) RETURNING id", (uid,)).fetchone()[0]
    x("INSERT INTO live_strategy_symbols(strategy_id,symbol,stock_name) VALUES (%s,'T001','Synthetic A') ON CONFLICT DO NOTHING", (sid,))
    x("INSERT INTO risk_settings VALUES (%s,'DEFAULT',1,1,1,10,1,1,1,now())", (aid,))
    x("INSERT INTO risk_daily_snapshots VALUES (%s,'2026-10-05',1000000)", (aid,))
    bid = x("INSERT INTO broker_accounts(user_id,broker,external_account_ref,account_label) VALUES (%s,'TOSS','SYNTHETIC-REF','synthetic') RETURNING id", (uid,)).fetchone()[0]
    lid = x("INSERT INTO live_orders(user_id,broker_account_id,client_order_id,symbol,stock_name,side,mode,order_type,quantity,"
            "reference_price,estimated_amount,status,validation_snapshot) VALUES (%s,%s,'cli-1','T001','Synthetic A','BUY','STANDARD','LIMIT',1,100,100,'FILLED','{}') RETURNING id", (uid, bid)).fetchone()[0]
    x("INSERT INTO live_order_events(live_order_id,event_type,message) VALUES (%s,'E','m')", (lid,))
    x("INSERT INTO long_term_analyses(symbol,name,market,grade,analysis,analyzed_at) VALUES ('T001','Synthetic A','KOSPI','B','{}',%s)", (T0,))
    x("INSERT INTO long_term_recommendations(symbol,source_rank) VALUES ('T001',1)")
    x("INSERT INTO long_term_watchlist(user_id,symbol,name,market) VALUES (%s,'T001','Synthetic A','KOSPI')", (uid,))
    x("INSERT INTO long_term_watch_notes(user_id,symbol,note) VALUES (%s,'T001','synthetic note')", (uid,))
    x("INSERT INTO long_term_watch_exclusions(user_id,symbol) VALUES (%s,'T002')", (uid,))
    x("INSERT INTO paper_account_state(account_id,state) VALUES (%s,'{\"synthetic\":true}')", (aid,))
    x("INSERT INTO strategy_preset_market VALUES ('weekly','2026-10-05','[]',%s)", (T0,))
    rid = x("INSERT INTO ml_collection_runs(source,interval,requested_symbols,requested_count,status,started_at) "
            "VALUES ('TOSS','1m','[\"T001\"]',1,'RUNNING',%s) RETURNING id", (T0,)).fetchone()[0]
    for table, key in (("ml_raw_candles", "symbol"), ("ml_market_indicator_candles", "indicator")):
        src, name = ("TOSS", "T001") if key == "symbol" else ("TOSS_MARKET_INDICATOR", "KOSPI")
        for i in range(3):
            candle(x, table, key, src, name, "1m", T0 + timedelta(minutes=i), rid)
    x("INSERT INTO ml_macro_observations VALUES ('FRED','DGS10',%s,%s,%s,4.1,'pct','DAILY',%s,'{}')", (T0, T0, T0, rid))
    x("INSERT INTO ml_strategy_decisions(decision_key,run_id,account_name,data_source,symbol,decision_at,available_at,collected_at,"
      "action,reason,price,history_count,entry_armed,confirmation_count,strategy_quantity,cash,total_asset) "
      "VALUES ('d-1','r','synthetic-acct','SIMULATED','T001',%s,%s,%s,'WAIT','r',100,5,false,0,0,1,1)", (T0, T0, T0))
    candidate(x, "c-1")
    x("INSERT INTO ml_data_quality_reports VALUES ('2026-10-05','PASS',390,'{}','{}','{}','{}','{}','[]',%s)", (T0,))
    x("INSERT INTO live_asset_history VALUES (%s,'synthetic',%s,%s,1,1,2)", (uid, T0, T0))


def candle(x, table, key, source, name, interval, event_at, run_id=None, available_at=None, collected_at=None, high=102):
    available_at = available_at or event_at + timedelta(seconds=2)
    collected_at = collected_at or available_at
    x(sql.SQL("INSERT INTO {} (source,{},interval,event_at,available_at,collected_at,open_price,high_price,low_price,close_price,volume,"
              "collection_run_id,raw_payload) VALUES (%s,%s,%s,%s,%s,%s,100,%s,99,101,10,%s,'{{}}')")
      .format(sql.Identifier(table), sql.Identifier(key)),
      (source, name, interval, event_at, available_at, collected_at, high, run_id))


_SEQ = iter(range(1000, 10**6))


def candidate(x, key, version="v1"):
    x("INSERT INTO ml_strategy_candidates(candidate_key,contract_version,engine_instance_id,invocation_sequence,run_id,strategy_version,"
      "execution_mode,symbol,quote_observed_at,decision_at,available_at,collected_at,quote_price,quote_source,short_period,long_period,"
      "history_count,entry_armed_before,confirmation_count_before,position_quantity_before,entry_evaluation_performed,metadata) "
      "VALUES (%s,%s,'eng',%s,'r','v','PAPER','T001',%s,%s,%s,%s,100,'q',5,20,10,false,0,0,false,'{}')",
      (key, version, next(_SEQ), T0, T0, T0, T0))


def column_map(conn, table):
    return {r[0]: r[1:] for r in conn.execute(
        "SELECT column_name,data_type,is_nullable,column_default FROM information_schema.columns "
        "WHERE table_schema=current_schema() AND table_name=%s ORDER BY ordinal_position", (table,))}


def base_tables(conn):
    return [r[0] for r in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname=current_schema() ORDER BY 1")]


def fingerprint(conn, tables, columns_by_table=None):
    """Row count + sha256 over canonical rows. columns_by_table restricts to the pre-migration columns."""
    out = {}
    for t in tables:
        cols = (columns_by_table or {}).get(t) or list(column_map(conn, t))
        query = sql.SQL("SELECT {} FROM {}").format(sql.SQL(",").join(map(sql.Identifier, cols)), sql.Identifier(t))
        rows = sorted(json.dumps([str(v) for v in row], ensure_ascii=False) for row in conn.execute(query).fetchall())
        out[t] = (len(rows), hashlib.sha256("\n".join(rows).encode()).hexdigest())
    return out


def catalog(conn, tables):
    """Structural snapshot: columns, constraints, indexes of the given tables."""
    snap = {}
    for t in tables:
        snap[t] = dict(
            columns=column_map(conn, t),
            constraints=sorted(r[0] + ":" + r[1] for r in conn.execute(
                "SELECT conname,pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid=%s::regclass", (t,))),
            indexes=sorted(r[0] for r in conn.execute("SELECT indexdef FROM pg_indexes WHERE schemaname=current_schema() AND tablename=%s", (t,))))
    return snap


class DbCase(unittest.TestCase):
    """One throw-away database per test, the 37-table pre-DATA-02 baseline applied into its public schema, optionally seeded."""
    seeded = True

    def setUp(self):
        require_isolated()
        self.dbname = "folio_mvp_test_t" + uuid4().hex[:12]
        self.extra = []
        self.tmp = Path(tempfile.mkdtemp(prefix="folio-mig-"))
        with connect() as admin:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(self.dbname)))
        self.addCleanup(self.drop)
        self.conn = self.new_conn()
        self.conn.execute(sql.SQL("GRANT CREATE ON SCHEMA public TO {}").format(sql.Identifier(OTHER_ROLE)))  # so OWNER TO other is possible
        self.conn.execute(BASELINE_37_SQL.read_text(encoding="utf-8"))
        if self.seeded:
            seed_all(self.conn)

    def new_conn(self, autocommit=True, row_factory=None):
        conn = connect(self.dbname, autocommit=autocommit, row_factory=row_factory)
        self.extra.append(conn)
        return conn

    def drop(self):
        for conn in self.extra:
            try:
                conn.close()
            except Exception:
                pass
        with connect() as admin:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(self.dbname)))
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- real executor -------------------------------------------------------------------------
    def psql_cmd(self, path, args=()):
        return [PgConfig.psql, "-X", "-h", PgConfig.host, "-p", PgConfig.port, "-U", PgConfig.user, "-d", self.dbname,
                *args, "-f", str(path)]

    def psql_env(self, **extra):
        return child_env(password=PgConfig.password, **extra)

    def run_file(self, name_or_path, args=("-v", "ON_ERROR_STOP=1"), env=None, timeout=120):
        path = MIGRATIONS / name_or_path if not Path(name_or_path).is_absolute() else Path(name_or_path)
        return subprocess.run(self.psql_cmd(path, args), capture_output=True, text=True, timeout=timeout, env=self.psql_env(**(env or {})))

    def apply(self, name, **kwargs):
        proc = self.run_file(name, **kwargs)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def refused(self, name, contains=None, **kwargs):
        proc = self.run_file(name, **kwargs)
        self.assertNotEqual(proc.returncode, 0, "expected the migration to be refused:\n" + proc.stdout)
        if contains:
            self.assertIn(contains, proc.stderr)
        return proc

    def variant(self, name, old, new, label):
        """Real migration text with ONE edit, written to a temp file (to inject a failure/pause into the real executor)."""
        text = (MIGRATIONS / name).read_text(encoding="utf-8")
        self.assertEqual(text.count(old), 1, (name, old))
        path = self.tmp / f"{label}-{name}"
        path.write_text(text.replace(old, new), encoding="utf-8")
        return path

    def reject(self, error, statement, params=None):
        with self.assertRaises(error):
            self.conn.execute(statement, params)

    def snapshot(self):
        tables = base_tables(self.conn)
        return tables, catalog(self.conn, tables), fingerprint(self.conn, tables)


class BaselineTests(DbCase):
    def test_existing_37_tables_seeded(self):
        self.assertEqual(len(base_tables(self.conn)), 37)
        empty = [t for t, (n, _) in fingerprint(self.conn, base_tables(self.conn)).items() if n == 0]
        self.assertEqual(empty, [])

    def test_baseline_fixture_is_the_pre_data02_shape(self):
        text = BASELINE_37_SQL.read_text(encoding="utf-8")
        for name in NEW_TABLES:
            self.assertNotIn(name, text, "the 37-table baseline must not contain DATA-02 objects")
        for col in CAND_NEW_COLUMNS:
            self.assertNotIn(col, text)

    def test_tests_do_not_depend_on_application_settings(self):
        text = Path(__file__).read_text(encoding="utf-8").split("def test_tests_do_not_depend_on_application_settings")[0]
        for needle in ("load_" + "settings(", "import " + "settings", "database." + "connect", "from auto_trader." + "settings",
                       "from auto_trader import " + "settings"):
            self.assertNotIn(needle, text)
        self.assertEqual(text.count('"auto_trader.' + 'settings"'), 1, "settings may only be imported through the .env-blocking import_isolated()")


class MigrationSafetyTests(DbCase):
    def test_001_preserves_every_existing_row_key_and_contract(self):
        tables = base_tables(self.conn)
        columns = {t: list(column_map(self.conn, t)) for t in tables}
        before_fp = fingerprint(self.conn, tables, columns)
        before_cat = catalog(self.conn, tables)
        self.apply(M001)
        self.assertEqual(fingerprint(self.conn, tables, columns), before_fp)
        after_cat = catalog(self.conn, tables)
        for t in tables:
            if t == "ml_collection_runs":
                continue
            self.assertEqual(after_cat[t], before_cat[t], t)
        runs_before, runs_after = before_cat["ml_collection_runs"], after_cat["ml_collection_runs"]
        self.assertEqual({k: v for k, v in runs_after["columns"].items() if k not in RUN_NEW_COLUMNS}, runs_before["columns"])
        for col in RUN_NEW_COLUMNS:
            self.assertEqual(runs_after["columns"][col][1:], ("YES", None), "new provenance column must be nullable without default")
        self.assertTrue(set(runs_before["constraints"]) <= set(runs_after["constraints"]))
        self.assertTrue(set(runs_before["indexes"]) <= set(runs_after["indexes"]))
        self.assertEqual(set(base_tables(self.conn)) - set(tables), set(NEW_TABLES))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM ml_collection_runs WHERE params IS NOT NULL OR price_adjustment IS NOT NULL "
                                           "OR provider_ref IS NOT NULL OR trade_date IS NOT NULL").fetchone()[0], 0)
        for t in NEW_TABLES:
            self.assertEqual(self.conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(t))).fetchone()[0], 0)

    def test_idempotent_repeated_application(self):
        self.apply(M001)
        self.apply(M002)
        first = self.snapshot()
        for _ in range(2):
            self.apply(M001)
            self.apply(M002)
        self.assertEqual(self.snapshot(), first)

    def test_executor_variants_all_atomic_and_equivalent(self):
        # psql -1 (operator habit) and no ON_ERROR_STOP flag must both be safe because the file wraps itself.
        self.apply(M001, args=("-v", "ON_ERROR_STOP=1", "-1"))
        self.apply(R001, args=())
        self.assertEqual(self.conn.execute("SELECT count(*) FROM pg_tables WHERE tablename = ANY(%s)", (list(NEW_TABLES),)).fetchone()[0], 0)

    def test_app_start_schema_sql_rerun_is_compatible_with_migrated_db(self):
        self.apply(M001)
        self.apply(M002)
        before = self.snapshot()
        self.conn.execute(SCHEMA_SQL.read_text(encoding="utf-8"))  # what every application start does
        self.assertEqual(self.snapshot(), before)

    def test_failure_anywhere_rolls_everything_back_with_the_real_executor(self):
        cases = [
            (M001, "ALTER TABLE public.ml_collection_runs ADD COLUMN IF NOT EXISTS params JSONB;",
             "SELECT 1/0;\nALTER TABLE public.ml_collection_runs ADD COLUMN IF NOT EXISTS params JSONB;", "after-tables"),
            (M001, "\nCOMMIT;\n", "\nSELECT 1/0;\nCOMMIT;\n", "before-commit"),
            (M002, "-- Everything that exists now must be exactly", "SELECT 1/0;\n-- Everything that exists now must be exactly", "after-ddl"),
            (M002, "\nCOMMIT;\n", "\nSELECT 1/0;\nCOMMIT;\n", "before-commit"),
        ]
        before = self.snapshot()
        for name, old, new, label in cases:
            path = self.variant(name, old, new, label)
            for args in (("-v", "ON_ERROR_STOP=1"), ()):   # even WITHOUT the operator passing ON_ERROR_STOP
                proc = self.run_file(path, args=args)
                self.assertNotEqual(proc.returncode, 0, (name, label, args))
                self.assertIn("division by zero", proc.stderr)
                self.assertEqual(self.snapshot(), before, (name, label, args))

    def test_rollback_restores_structure(self):
        tables = base_tables(self.conn)
        before_cat = catalog(self.conn, tables)
        self.apply(M001)
        self.apply(M002)
        self.apply(R002)
        self.apply(R001)
        self.assertEqual(base_tables(self.conn), tables)
        self.assertEqual(catalog(self.conn, tables), before_cat)
        self.apply(R001)  # rolling back an absent installation is a harmless no-op
        self.apply(R002)

    def test_rollback_refuses_when_any_target_holds_data(self):
        self.apply(M001)
        self.apply(M002)
        rows = {
            "market_sessions": ("INSERT INTO market_sessions VALUES ('KRX','2026-10-05',true,'REGULAR',%s,%s,390,'synthetic',NULL,NULL)", (T0, T0 + timedelta(minutes=390))),
            "instrument_facts": ("INSERT INTO instrument_facts(symbol,observed_at,source,raw_payload) VALUES ('T001',%s,'TOSS','{}')", (T0,)),
            "ml_universe_members": ("INSERT INTO ml_universe_members VALUES ('U','T001',%s,NULL,'FIXED',NULL,%s,NULL)", (T0, T0)),
            "ml_quote_snapshots": ("INSERT INTO ml_quote_snapshots(source,symbol,observed_at,price,available_at,collected_at,raw_payload) VALUES ('TOSS','T001',%s,100,%s,%s,'{}')", (T0, T0, T0)),
            "ml_collection_tasks": ("INSERT INTO ml_collection_tasks(kind,source,symbol,interval,trade_date,status) VALUES ('MACRO','TOSS','T001','1m','2026-10-05','PENDING')", ()),
        }
        for table, (statement, params) in rows.items():
            self.conn.execute(statement, params)
            before = self.snapshot()
            self.refused(R001, f"rollback refused: {table} holds rows")
            self.assertEqual(self.snapshot(), before)
            self.conn.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier(table)))
        for col, value in (("params", "'{}'"), ("price_adjustment", "'UNKNOWN'"), ("provider_ref", "'x'"), ("trade_date", "'2026-10-05'")):
            self.conn.execute(f"UPDATE ml_collection_runs SET {col}={value}")
            before = self.snapshot()
            self.refused(R001, "provenance columns hold data")
            self.assertEqual(self.snapshot(), before)
            self.conn.execute(f"UPDATE ml_collection_runs SET {col}=NULL")
        for col, value in (("horizon_style", "'SCALP'"), ("decision_class", "'WATCH'"), ("pre_state", "'{}'")):
            self.conn.execute(f"UPDATE ml_strategy_candidates SET {col}={value}")
            before = self.snapshot()
            self.refused(R002, "new candidate columns hold data")
            self.assertEqual(self.snapshot(), before)
            self.conn.execute(f"UPDATE ml_strategy_candidates SET {col}=NULL")
        self.conn.execute("UPDATE ml_strategy_candidates SET decision_class='EXCLUDE', exclusion_code='X'")
        self.refused(R002, "new candidate columns hold data")
        self.conn.execute("UPDATE ml_strategy_candidates SET decision_class=NULL, exclusion_code=NULL")
        self.apply(R002)
        self.apply(R001)

    def test_ml_strategy_decisions_ma_contract_untouched(self):
        before = catalog(self.conn, ["ml_strategy_decisions"])
        for name in (M001, M002):
            self.apply(name)
        self.assertEqual(catalog(self.conn, ["ml_strategy_decisions"]), before)
        self.reject(errors.CheckViolation, "INSERT INTO ml_strategy_decisions(decision_key,run_id,account_name,data_source,symbol,decision_at,"
                    "available_at,collected_at,action,reason,price,history_count,entry_armed,confirmation_count,strategy_quantity,cash,total_asset) "
                    "VALUES ('d-bad','r','a','SIMULATED','T001',%s,%s,%s,'HOLD','r',100,5,false,0,0,1,1)", (T0, T0, T0))

    def test_apply_migrations_contain_no_destructive_statement_on_existing_objects(self):
        for name in (M001, M002):
            raw = (MIGRATIONS / name).read_text(encoding="utf-8").upper()
            text = "\n".join(line.split("--")[0] for line in raw.splitlines()).replace("ON DELETE SET NULL", "")
            for word in ("DROP ", "DELETE ", "TRUNCATE", "RENAME", "UPDATE ", "GRANT", "REVOKE", "CASCADE"):
                self.assertNotIn(word, text, (name, word))

    def test_files_are_self_wrapped_transactions_with_pinned_search_path(self):
        for name in (M001, R001, M002, R002):
            text = (MIGRATIONS / name).read_text(encoding="utf-8")
            self.assertIn("SET LOCAL search_path = pg_catalog, pg_temp;", text, name)
            self.assertIn("\\set ON_ERROR_STOP on", text, name)
            self.assertIn("\nBEGIN ISOLATION LEVEL READ COMMITTED;\n", text, name)
            self.assertIn("\nSET TRANSACTION ISOLATION LEVEL READ COMMITTED;\n", text, name)
            self.assertIn("pg_advisory_xact_lock(", text, name)
            self.assertLess(text.index("BEGIN ISOLATION LEVEL"), text.index("pg_temp.folio_serialize();"), name)
            self.assertTrue(text.rstrip().endswith("COMMIT;"), name)
            self.assertIn("SET LOCAL lock_timeout = '3s';", text, name)
            self.assertIn("SET LOCAL statement_timeout", text, name)
            for line in text.splitlines():
                code = line.split("--")[0]
                for table in (*NEW_TABLES, "ml_collection_runs", "ml_strategy_candidates"):
                    self.assertIsNone(re.search(rf"\b(TABLE|EXISTS|FROM|REFERENCES|ON|JOIN)\s+{table}(?![\w.])", code), (name, line))

    def test_decoy_tables_in_another_schema_are_never_touched_and_search_path_is_ignored(self):
        self.conn.execute("CREATE SCHEMA decoy")
        for t in NEW_TABLES:
            self.conn.execute(sql.SQL("CREATE TABLE decoy.{} (marker int)").format(sql.Identifier(t)))
            self.conn.execute(sql.SQL("INSERT INTO decoy.{} VALUES (42)").format(sql.Identifier(t)))
        hostile = {"PGOPTIONS": "-c search_path=decoy,public"}
        self.apply(M001, env=hostile)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM pg_tables WHERE schemaname='public' AND tablename=ANY(%s)", (list(NEW_TABLES),)).fetchone()[0], 5)
        self.apply(R001, env=hostile)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM pg_tables WHERE schemaname='public' AND tablename=ANY(%s)", (list(NEW_TABLES),)).fetchone()[0], 0)
        for t in NEW_TABLES:
            self.assertEqual(self.conn.execute(sql.SQL("SELECT marker FROM decoy.{}").format(sql.Identifier(t))).fetchone()[0], 42)


class ReapplyAndRollbackIntegrityTests(DbCase):
    """Re-application and rollback must verify the real definition (schema, owner, ACL, columns, CHECKs, indexes), not the name."""

    def con(self, table, column):
        return self.conn.execute("SELECT conname FROM pg_constraint WHERE conrelid=%s::regclass AND contype='c' AND pg_get_constraintdef(oid) LIKE %s",
                                 (table, f"%{column}%")).fetchone()[0]

    def mutations_001(self):
        sym = self.con("instrument_facts", "symbol")
        pa = "ml_collection_runs_price_adjustment_check"
        pa_def = "CHECK (price_adjustment IS NULL OR price_adjustment IN ('ADJUSTED','UNADJUSTED','UNKNOWN'))"
        # (label, mutate, undo, apply_heals): apply_heals = re-apply may legitimately restore/ignore it (still never wrong-defined)
        return [
            ("extra column", "ALTER TABLE market_sessions ADD COLUMN extra int", "ALTER TABLE market_sessions DROP COLUMN extra"),
            ("dropped CHECK", f"ALTER TABLE instrument_facts DROP CONSTRAINT {sym}",
             f"ALTER TABLE instrument_facts ADD CONSTRAINT {sym} CHECK (symbol <> '')"),
            ("extra ACL grant", f"GRANT SELECT ON ml_universe_members TO {OTHER_ROLE}", f"REVOKE ALL ON ml_universe_members FROM {OTHER_ROLE}"),
            ("other owner", f"ALTER TABLE ml_quote_snapshots OWNER TO {OTHER_ROLE}", f"ALTER TABLE ml_quote_snapshots OWNER TO {PgConfig.user}"),
            ("dropped index", "DROP INDEX ml_collection_tasks_open",
             "CREATE INDEX ml_collection_tasks_open ON ml_collection_tasks(status, trade_date) WHERE status IN ('PENDING','RUNNING','PARTIAL','FAILED')"),
            ("RLS enabled", "ALTER TABLE market_sessions ENABLE ROW LEVEL SECURITY", "ALTER TABLE market_sessions DISABLE ROW LEVEL SECURITY"),
            ("column type", "ALTER TABLE ml_collection_runs ALTER COLUMN provider_ref TYPE varchar(10)", "ALTER TABLE ml_collection_runs ALTER COLUMN provider_ref TYPE text"),
            ("column default", "ALTER TABLE ml_collection_runs ALTER COLUMN params SET DEFAULT '{}'", "ALTER TABLE ml_collection_runs ALTER COLUMN params DROP DEFAULT"),
            ("run CHECK dropped", f"ALTER TABLE ml_collection_runs DROP CONSTRAINT {pa}",
             f"ALTER TABLE ml_collection_runs ADD CONSTRAINT {pa} {pa_def}"),
            ("run CHECK not validated", f"ALTER TABLE ml_collection_runs DROP CONSTRAINT {pa}; ALTER TABLE ml_collection_runs ADD CONSTRAINT {pa} {pa_def} NOT VALID",
             f"ALTER TABLE ml_collection_runs VALIDATE CONSTRAINT {pa}"),
            ("index on provenance column", "CREATE INDEX runs_params_idx ON ml_collection_runs(provider_ref)", "DROP INDEX runs_params_idx"),
        ]

    HEALED_BY_REAPPLY = {"dropped index", "index on provenance column"}   # additive IF NOT EXISTS restores / ignores these

    def test_001_reapply_and_rollback_verify_definitions(self):
        self.apply(M001)
        base = self.snapshot()
        for label, mutate, undo in self.mutations_001():
            with self.subTest(label):
                self.conn.execute(mutate)
                changed = self.snapshot()
                self.refused(R001, "do not match migration 001" if label != "index on provenance column" else "an index uses a provenance column")
                self.assertEqual(self.snapshot(), changed, "refused rollback must change nothing")
                if label not in self.HEALED_BY_REAPPLY:
                    self.refused(M001, "do not match migration 001")
                    self.assertEqual(self.snapshot(), changed, "refused re-apply must change nothing")
                    self.conn.execute(undo)
                else:
                    if label == "dropped index":
                        self.apply(M001)                       # restores the identical index; nothing else
                    else:
                        self.apply(M001)
                        self.conn.execute(undo)
                self.apply(M001)                               # exact definitions are accepted again
                self.assertEqual(self.snapshot(), base)

    def test_001_partial_installation_is_refused_in_both_directions(self):
        self.apply(M001)
        self.conn.execute("DROP TABLE ml_collection_tasks")
        before = self.snapshot()
        self.refused(M001, "partial installation")
        self.refused(R001, "partial installation")
        self.assertEqual(self.snapshot(), before)
        self.conn.execute("CREATE TABLE ml_collection_tasks (x int)")
        self.refused(R001, "do not match migration 001")   # same name, wrong definition
        self.conn.execute("DROP TABLE ml_collection_tasks")
        self.conn.execute("ALTER TABLE ml_collection_runs DROP COLUMN params")
        self.refused(R001, "partial installation")

    def test_001_rollback_refuses_rows_hidden_by_row_level_security(self):
        self.apply(M001)
        self.conn.execute("INSERT INTO market_sessions VALUES ('KRX','2026-10-05',true,'REGULAR',%s,%s,390,'synthetic',NULL,NULL)", (T0, T0 + timedelta(minutes=390)))
        self.conn.execute("ALTER TABLE market_sessions ENABLE ROW LEVEL SECURITY")
        self.conn.execute("ALTER TABLE market_sessions FORCE ROW LEVEL SECURITY")
        self.conn.execute("CREATE POLICY hide_all ON market_sessions USING (false)")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM market_sessions").fetchone()[0], 0, "precondition: the row is hidden from the owner")
        self.refused(R001, "row level security")
        self.conn.execute("ALTER TABLE market_sessions NO FORCE ROW LEVEL SECURITY")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM market_sessions").fetchone()[0], 1)

    def mutations_002(self):
        ex = "ml_strategy_candidates_exclusion_code_check"
        proper = "CHECK (exclusion_code IS NULL OR (decision_class IS NOT DISTINCT FROM 'EXCLUDE' AND exclusion_code <> ''))"
        return [
            ("old NULL-bypassing CHECK", f"ALTER TABLE ml_strategy_candidates DROP CONSTRAINT {ex}; ALTER TABLE ml_strategy_candidates ADD CONSTRAINT {ex} "
             "CHECK (exclusion_code IS NULL OR (decision_class = 'EXCLUDE' AND exclusion_code <> ''))",
             f"ALTER TABLE ml_strategy_candidates DROP CONSTRAINT {ex}; ALTER TABLE ml_strategy_candidates ADD CONSTRAINT {ex} {proper}"),
            ("CHECK not validated", f"ALTER TABLE ml_strategy_candidates DROP CONSTRAINT {ex}; ALTER TABLE ml_strategy_candidates ADD CONSTRAINT {ex} {proper} NOT VALID",
             f"ALTER TABLE ml_strategy_candidates VALIDATE CONSTRAINT {ex}"),
            ("column type", "ALTER TABLE ml_strategy_candidates ALTER COLUMN horizon_style TYPE varchar(20)",
             "ALTER TABLE ml_strategy_candidates ALTER COLUMN horizon_style TYPE text"),
            ("column default", "ALTER TABLE ml_strategy_candidates ALTER COLUMN decision_class SET DEFAULT 'WATCH'",
             "ALTER TABLE ml_strategy_candidates ALTER COLUMN decision_class DROP DEFAULT"),
            ("index on new column", "CREATE INDEX cand_h ON ml_strategy_candidates(horizon_style)", "DROP INDEX cand_h"),
            ("RLS enabled", "ALTER TABLE ml_strategy_candidates ENABLE ROW LEVEL SECURITY", "ALTER TABLE ml_strategy_candidates DISABLE ROW LEVEL SECURITY"),
            ("other owner", f"ALTER TABLE ml_strategy_candidates OWNER TO {OTHER_ROLE}", f"ALTER TABLE ml_strategy_candidates OWNER TO {PgConfig.user}"),
        ]

    def test_002_reapply_and_rollback_verify_definitions(self):
        self.apply(M002)
        base = self.snapshot()
        for label, mutate, undo in self.mutations_002():
            with self.subTest(label):
                self.conn.execute(mutate)
                changed = self.snapshot()
                self.refused(M002)
                self.assertEqual(self.snapshot(), changed)
                self.refused(R002)
                self.assertEqual(self.snapshot(), changed)
                self.conn.execute(undo)
                self.apply(M002)
                self.assertEqual(self.snapshot(), base)

    def test_002_partial_installation_is_refused(self):
        self.apply(M002)
        self.conn.execute("ALTER TABLE ml_strategy_candidates DROP CONSTRAINT ml_strategy_candidates_pre_state_check")
        before = self.snapshot()
        self.refused(M002, "partial installation")
        self.refused(R002, "partial installation")
        self.assertEqual(self.snapshot(), before)

    def test_002_rollback_refuses_rows_hidden_by_row_level_security(self):
        self.apply(M002)
        self.conn.execute("UPDATE ml_strategy_candidates SET horizon_style='SCALP'")
        self.conn.execute("ALTER TABLE ml_strategy_candidates ENABLE ROW LEVEL SECURITY")
        self.conn.execute("ALTER TABLE ml_strategy_candidates FORCE ROW LEVEL SECURITY")
        self.conn.execute("CREATE POLICY hide_all ON ml_strategy_candidates USING (false)")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM ml_strategy_candidates").fetchone()[0], 0)
        self.refused(R002, "row level security")
        self.conn.execute("ALTER TABLE ml_strategy_candidates NO FORCE ROW LEVEL SECURITY")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM ml_strategy_candidates WHERE horizon_style='SCALP'").fetchone()[0], 1)


class RollbackConcurrencyTests(DbCase):
    """Two real sessions: a writer can never slip a row in between the rollback's check and its DROP."""

    def wait_for_exclusive_lock(self, table, proc):
        monitor = self.new_conn()
        for _ in range(150):
            held = monitor.execute("SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                                   "WHERE c.relname=%s AND l.mode='AccessExclusiveLock' AND l.granted", (table,)).fetchone()[0]
            if held:
                return
            self.assertIsNone(proc.poll(), "rollback ended before it took the lock")
            time.sleep(0.1)
        self.fail("rollback never took its ACCESS EXCLUSIVE lock")

    def start_paused(self, rollback, old, label):
        path = self.variant(rollback, old, "PERFORM pg_sleep(3);\n  " + old, label)   # pause AFTER checks, BEFORE the first DROP
        return subprocess.Popen(self.psql_cmd(path, ("-v", "ON_ERROR_STOP=1")), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, env=self.psql_env())

    def test_001_uncommitted_writer_blocks_rollback_which_then_refuses_the_committed_row(self):
        self.apply(M001)
        writer = self.new_conn(autocommit=False)
        writer.execute("INSERT INTO market_sessions VALUES ('KRX','2026-10-05',true,'REGULAR',%s,%s,390,'synthetic',NULL,NULL)", (T0, T0 + timedelta(minutes=390)))
        started = time.monotonic()
        proc = self.refused(R001)                      # blocked behind the uncommitted writer -> lock timeout, nothing dropped
        self.assertIn("lock timeout", proc.stderr)
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM pg_tables WHERE tablename=ANY(%s)", (list(NEW_TABLES),)).fetchone()[0], 5)
        writer.commit()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM market_sessions").fetchone()[0], 1)
        self.refused(R001, "rollback refused: market_sessions holds rows")

    def test_001_writer_arriving_during_rollback_is_blocked_then_fails_never_silently_lost(self):
        self.apply(M001)
        proc = self.start_paused(R001, "DROP TABLE public.ml_collection_tasks;", "pause")
        try:
            self.wait_for_exclusive_lock("market_sessions", proc)
            writer = self.new_conn()
            writer.execute("SET statement_timeout = '30s'")
            started = time.monotonic()
            with self.assertRaises(errors.UndefinedTable):
                writer.execute("INSERT INTO market_sessions VALUES ('KRX','2026-10-05',true,'REGULAR',%s,%s,390,'synthetic',NULL,NULL)", (T0, T0 + timedelta(minutes=390)))
            self.assertGreater(time.monotonic() - started, 0.3, "the writer must have WAITED for the rollback, not raced it")
        finally:
            out, err = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM pg_tables WHERE tablename=ANY(%s)", (list(NEW_TABLES),)).fetchone()[0], 0)

    def test_002_uncommitted_value_blocks_rollback_and_then_refuses(self):
        self.apply(M002)
        writer = self.new_conn(autocommit=False)
        writer.execute("UPDATE ml_strategy_candidates SET horizon_style='SWING'")
        proc = self.refused(R002)
        self.assertIn("lock timeout", proc.stderr)
        writer.commit()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM ml_strategy_candidates WHERE horizon_style='SWING'").fetchone()[0], 1)
        self.refused(R002, "new candidate columns hold data")

    def test_002_writer_arriving_during_rollback_is_blocked_then_fails(self):
        self.apply(M002)
        proc = self.start_paused(R002, "ALTER TABLE public.ml_strategy_candidates DROP CONSTRAINT ml_strategy_candidates_pre_state_check;", "pause")
        try:
            self.wait_for_exclusive_lock("ml_strategy_candidates", proc)
            writer = self.new_conn()
            writer.execute("SET statement_timeout = '30s'")
            started = time.monotonic()
            with self.assertRaises(errors.UndefinedColumn):
                writer.execute("UPDATE ml_strategy_candidates SET horizon_style='SWING'")
            self.assertGreater(time.monotonic() - started, 0.3)
        finally:
            out, err = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, err)
        self.assertNotIn("horizon_style", column_map(self.conn, "ml_strategy_candidates"))


class LockTimeoutAndScanTests(DbCase):
    def test_busy_table_makes_every_migration_fail_closed_within_lock_timeout(self):
        self.apply(M001)
        self.apply(M002)
        reader = self.new_conn(autocommit=False)
        reader.execute("SELECT count(*) FROM ml_strategy_candidates")
        reader.execute("SELECT count(*) FROM ml_collection_runs")
        reader.execute("SELECT count(*) FROM market_sessions")
        before = self.snapshot()
        for name in (M001, M002, R001, R002):
            started = time.monotonic()
            proc = self.refused(name)
            elapsed = time.monotonic() - started
            self.assertIn("lock timeout", proc.stderr, name)
            self.assertGreater(elapsed, 2.0, name)
            self.assertLess(elapsed, 15.0, name)   # bounded wait: 3 s lock_timeout, never an indefinite block of the table
        self.assertEqual(self.snapshot(), before)

    def bulk_candidates(self, n):
        self.conn.execute(
            "INSERT INTO ml_strategy_candidates(candidate_key,contract_version,engine_instance_id,invocation_sequence,run_id,strategy_version,"
            "execution_mode,symbol,quote_observed_at,decision_at,available_at,collected_at,quote_price,quote_source,short_period,long_period,"
            "history_count,entry_armed_before,confirmation_count_before,position_quantity_before,entry_evaluation_performed,metadata) "
            "SELECT 'bulk-' || g,'v1','eng-bulk',g,'r','v','PAPER','T001',now(),now(),now(),now(),100,'q',5,20,10,false,0,0,false,'{}' "
            "FROM generate_series(1, %s) g", (n,))

    def test_002_scan_guard_refuses_a_table_too_large_to_scan_under_the_exclusive_lock(self):
        self.bulk_candidates(500)
        before = self.snapshot()
        self.refused(M002, "exclusive-lock scan could be too long", args=("-v", "ON_ERROR_STOP=1", "-v", "folio_max_scan_rows=100"))
        self.assertEqual(self.snapshot(), before)
        self.apply(M002, args=("-v", "ON_ERROR_STOP=1", "-v", "folio_max_scan_rows=1000"))

    def test_002_exclusive_lock_scan_time_at_100k_rows_is_bounded(self):
        self.bulk_candidates(100_000)
        self.conn.execute("ANALYZE ml_strategy_candidates")
        started = time.monotonic()
        self.apply(M002)
        total = time.monotonic() - started
        self.assertLess(total, 30.0, "100k-row exclusive-lock window exceeded the budget")
        print(f"\n[002 apply @100k rows incl. psql start] {total:.2f}s (lock_timeout 3s, statement_timeout 120s, default row guard 500000)")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM ml_strategy_candidates").fetchone()[0], 100_001)


class CandleCoexistenceTests(DbCase):
    def setUp(self):
        super().setUp()
        self.apply(M001)

    def test_1m_and_1d_coexist_without_key_collision(self):
        x = self.conn.execute
        day_open = T0
        candle(x, "ml_raw_candles", "symbol", "TOSS", "T001", "1d", day_open, available_at=day_open + timedelta(hours=7), collected_at=day_open + timedelta(hours=8))
        candle(x, "ml_market_indicator_candles", "indicator", "TOSS_MARKET_INDICATOR", "KOSPI", "1d", day_open,
               available_at=day_open + timedelta(hours=7), collected_at=day_open + timedelta(hours=8))
        # the same instant for 1m already exists (T0) and must not collide with 1d
        self.assertEqual(x("SELECT count(*) FROM ml_raw_candles WHERE interval='1m'").fetchone()[0], 3)
        self.assertEqual(x("SELECT count(*) FROM ml_raw_candles WHERE interval='1d'").fetchone()[0], 1)
        with self.assertRaises(errors.UniqueViolation):
            candle(x, "ml_raw_candles", "symbol", "TOSS", "T001", "1d", day_open)
        self.reject(errors.CheckViolation, "INSERT INTO ml_raw_candles VALUES ('TOSS','T001','1d',%s,%s,%s,100,102,99,101,1,NULL,'{}')",
                    (day_open + timedelta(days=1), day_open, day_open + timedelta(days=1)))

    def test_every_one_minute_consumer_ignores_1d_rows(self):
        from unittest.mock import patch
        from auto_trader.ml import backtest, data_pipeline, gap_repair
        x = self.conn.execute
        # 1d rows placed INSIDE the 1m query windows with different OHLC to expose any leak
        for table, key, source, name in (("ml_raw_candles", "symbol", "TOSS", "T001"),
                                         ("ml_market_indicator_candles", "indicator", "TOSS_MARKET_INDICATOR", "KOSPI")):
            candle(x, table, key, source, name, "1d", T0 + timedelta(minutes=10), available_at=T0 + timedelta(minutes=11), high=150)

        def isolated():  # explicit test connection: the application's settings/.env are never consulted
            return self.new_conn(autocommit=False, row_factory=dict_row)
        end, as_of = T0 + timedelta(hours=1), T0 + timedelta(hours=2)
        with patch.object(data_pipeline, "connect", isolated), patch.object(gap_repair, "connect", isolated):
            stocks = data_pipeline.available_candles("T001", start_at=T0, end_at=end, as_of=as_of)
            indicators = data_pipeline.available_market_indicator_candles("KOSPI", start_at=T0, end_at=end, as_of=as_of)
            gaps = gap_repair.existing_timestamps("stock", "T001", T0, end, as_of=as_of)
            gaps_ind = gap_repair.existing_timestamps("indicator", "KOSPI", T0, end, as_of=as_of)
            self.assertEqual({r["interval"] for r in stocks}, {"1m"})
            self.assertEqual({r["interval"] for r in indicators}, {"1m"})
            self.assertNotIn(T0 + timedelta(minutes=10), gaps)
            self.assertNotIn(T0 + timedelta(minutes=10), gaps_ind)
        with isolated() as conn:
            selected = backtest.select_candles(conn, symbols=["T001"])
            self.assertEqual({r["interval"] for r in selected}, {"1m"})
            self.assertEqual(len(selected), 3)

    def test_data_readiness_audit_ignores_1d_rows(self):
        from auto_trader.ml import data_readiness as dr
        rows = []
        start = datetime(2026, 10, 15, 9, tzinfo=dr.KST)
        for i in range(3):
            at = start + timedelta(minutes=i)
            rows.append(dict(id=i, source="TOSS", symbol="T001", interval="1m", event_at=at, available_at=at + timedelta(seconds=2),
                             collected_at=at + timedelta(seconds=2), open_price=1, high_price=1, low_price=1, close_price=1, volume=1))
        daily = dict(rows[0], id=99, interval="1d", available_at=start + timedelta(hours=7), collected_at=start + timedelta(hours=7))
        as_of = datetime(2026, 10, 15, 16, tzinfo=dr.KST)
        args = ("symbol", ["T001"], ["2026-10-15"], [], as_of)
        plain = dr.audit_series(rows, *args)
        mixed = dr.audit_series(rows + [daily], *args)
        self.assertEqual(plain, mixed)
        self.assertEqual(mixed[0]["raw_rows"], 3)
        self.assertEqual(mixed[0]["delayed_over_5m"], 0)


class DataReadinessDailyIsolationTests(DbCase):
    """The 1m dataset must not see ANY 1d row: not receipts (as_of), dates, symbols, decision links, nor hashes."""

    def setUp(self):
        super().setUp()
        self.apply(M001)
        x = self.conn.execute
        # 1d rows that differ from every 1m fact: a 1d-ONLY symbol, a 1d-ONLY date, a later receipt time, a decision linked to a 1d bar
        self.day_only = T0 + timedelta(days=9)          # 2026-10-14: no 1m bar exists on this date
        self.linked_1d = T0 + timedelta(days=3)
        candle(x, "ml_raw_candles", "symbol", "TOSS", "T777", "1d", self.day_only, available_at=self.day_only + timedelta(hours=7),
               collected_at=self.day_only + timedelta(days=30))
        candle(x, "ml_raw_candles", "symbol", "TOSS", "T001", "1d", T0 + timedelta(days=3), available_at=T0 + timedelta(days=3, hours=7),
               collected_at=T0 + timedelta(days=3, hours=8))
        candle(x, "ml_market_indicator_candles", "indicator", "TOSS_MARKET_INDICATOR", "KOSPI", "1d", T0 + timedelta(days=4),
               available_at=T0 + timedelta(days=4, hours=7), collected_at=T0 + timedelta(days=40))
        x("INSERT INTO ml_strategy_decisions(decision_key,run_id,account_name,data_source,symbol,candle_event_at,decision_at,available_at,collected_at,"
          "action,reason,price,history_count,entry_armed,confirmation_count,strategy_quantity,cash,total_asset) "
          "VALUES ('d-1d','r','synthetic-acct','SIMULATED','T001',%s,%s,%s,%s,'WAIT','r',100,5,false,0,0,1,1)",
          (self.linked_1d,) * 4)   # linked to T001's 1d bar only

    def load(self):
        from unittest.mock import patch
        from auto_trader.ml import data_readiness as dr
        with patch.object(dr, "connect", lambda: self.new_conn(autocommit=False, row_factory=dict_row)):
            return dr, dr.load_snapshot()

    def test_snapshot_contains_no_1d_row_and_receipt_clock_ignores_them(self):
        dr, (data, meta) = self.load()
        for table in dr.TABLES[:2]:
            self.assertTrue(data[table])
            self.assertEqual({r["interval"] for r in data[table]}, {"1m"}, table)
        self.assertEqual({r["symbol"] for r in data[dr.TABLES[0]]}, {"T001"})
        self.assertEqual(meta["transaction_read_only"], "on")
        # 1d receipts 30-40 days later must not move the audit clock; the latest NON-1d receipt is the decision at +3 days
        self.assertEqual(meta["as_of"], self.linked_1d)

    def test_dates_symbols_and_decision_links_never_come_from_1d_rows(self):
        dr, (data, meta) = self.load()
        stocks, indices, macros, decisions, runs = [data[t] for t in dr.TABLES]
        # even if a caller hands over rows that still contain 1d bars, the builders filter them themselves
        with self.new_conn(row_factory=dict_row) as raw:
            mixed_stocks = raw.execute("SELECT * FROM ml_raw_candles").fetchall()
            mixed_indices = raw.execute("SELECT * FROM ml_market_indicator_candles").fetchall()
        self.assertIn("1d", {r["interval"] for r in mixed_stocks})
        linked = [r for r in decisions if r["decision_key"] == "d-1d"]
        self.assertIn((linked[0]["symbol"], linked[0]["candle_event_at"]), {(r["symbol"], r["event_at"]) for r in mixed_stocks},
                      "precondition: the decision links to an existing 1d bar")
        audit = dr.audit_decisions(linked, mixed_stocks)
        self.assertEqual(audit["rows"], 1)
        self.assertEqual(audit["missing_candle_links"], 1, "a decision linked to a 1d bar must count as an unlinked decision")
        import tempfile as tf
        from unittest.mock import patch
        with tf.TemporaryDirectory() as folder:
            config = dr.Config()
            mixed = dict(data, **{dr.TABLES[0]: mixed_stocks, dr.TABLES[1]: mixed_indices})
            report, _ = dr.generate(mixed, meta, config, ["T001"], output=Path(folder) / "m", generated_output=Path(folder) / "g")
        self.assertEqual(report["market_dates"], ["2026-10-05"])   # not the 1d-only dates (10-08, 10-09, 10-14)

    def test_cli_symbol_universe_excludes_1d_only_symbols(self):
        from unittest.mock import MagicMock, patch
        from auto_trader.ml import data_readiness as dr
        with self.new_conn(row_factory=dict_row) as raw:
            tables = {t: raw.execute("SELECT * FROM " + t).fetchall() for t in dr.TABLES}
        self.assertIn("T777", {r["symbol"] for r in tables[dr.TABLES[0]]})
        fake = MagicMock(return_value=(tables, {"as_of": T0}))
        report = {k: 0 for k in ("readiness", "first_ml_experiment", "raw_candles", "candidate_samples", "usable_samples",
                                 "excluded_samples", "usable_ratio", "exclusion_reason_counts", "label_counts")}
        generate = MagicMock(return_value=(report, {"dataset_hash": "x"}))
        with patch.object(dr, "load_snapshot", fake), patch.object(dr, "generate", generate), patch("sys.argv", ["readiness"]):
            dr.main()
        passed_symbols = generate.call_args.args[3]
        self.assertNotIn("T777", passed_symbols)
        self.assertIn("T001", passed_symbols)


class NewTableConstraintTests(DbCase):
    seeded = False

    def setUp(self):
        super().setUp()
        self.apply(M001)

    def test_market_sessions(self):
        ok = "INSERT INTO market_sessions VALUES ('KRX',%s,%s,%s,%s,%s,%s,'synthetic',NULL,NULL)"
        d = date(2026, 10, 5)
        self.conn.execute(ok, (d, True, "REGULAR", T0, T0 + timedelta(minutes=390), 390))
        self.conn.execute(ok, (date(2026, 10, 9), False, "HOLIDAY", None, None, 0))
        self.reject(errors.UniqueViolation, ok, (d, True, "REGULAR", T0, T0 + timedelta(minutes=390), 390))
        self.reject(errors.CheckViolation, ok, (date(2026, 10, 6), True, "HOLIDAY", T0, T0 + timedelta(minutes=390), 390))
        self.reject(errors.CheckViolation, ok, (date(2026, 10, 6), True, "REGULAR", T0, T0, 390))
        self.reject(errors.CheckViolation, ok, (date(2026, 10, 6), True, "REGULAR", None, None, 390))
        self.reject(errors.CheckViolation, ok, (date(2026, 10, 6), False, "REGULAR", None, None, 0))
        self.reject(errors.CheckViolation, ok, (date(2026, 10, 6), False, "HOLIDAY", None, None, 390))
        self.reject(errors.CheckViolation, ok, (date(2026, 10, 6), True, "WEEKEND", T0, T0 + timedelta(minutes=1), 1))

    def test_instrument_facts_is_point_in_time_and_keeps_unknown_null(self):
        ins = "INSERT INTO instrument_facts(symbol,observed_at,source,raw_payload) VALUES (%s,%s,'TOSS','{}')"
        self.conn.execute(ins, ("T001", T0))
        self.conn.execute(ins, ("T001", T0 + timedelta(days=1)))  # a later observation is a new row, not an overwrite
        self.reject(errors.UniqueViolation, ins, ("T001", T0))
        row = self.conn.execute("SELECT is_common_share,krx_trading_suspended,liquidation_trading FROM instrument_facts LIMIT 1").fetchone()
        self.assertEqual(row, (None, None, None))
        self.reject(errors.CheckViolation, ins, ("", T0))
        self.reject(errors.NotNullViolation, "INSERT INTO instrument_facts(symbol,observed_at,source) VALUES ('T001',%s,'TOSS')", (T0 + timedelta(days=2),))

    def test_universe_members(self):
        ins = "INSERT INTO ml_universe_members VALUES ('FIXED22',%s,%s,%s,%s,%s,%s,NULL)"
        self.conn.execute(ins, ("T001", T0, None, "FIXED", None, T0))
        self.conn.execute(ins, ("T001", T0 + timedelta(days=5), None, "FIXED", None, T0))  # re-membership with a new valid_from
        self.reject(errors.UniqueViolation, ins, ("T001", T0, None, "FIXED", None, T0))
        self.reject(errors.CheckViolation, ins, ("T002", T0, T0, "FIXED", None, T0))
        self.reject(errors.CheckViolation, ins, ("T002", T0, None, "GUESS", None, T0))
        self.reject(errors.CheckViolation, ins, ("T002", T0, None, "RANKING", 0, T0))

    def test_quote_snapshots_pit_and_no_invented_turnover(self):
        ins = ("INSERT INTO ml_quote_snapshots(source,symbol,observed_at,price,best_bid,best_ask,day_turnover_cum,available_at,collected_at,raw_payload) "
               "VALUES ('TOSS','T001',%s,%s,%s,%s,%s,%s,%s,'{}')")
        t = T0
        self.conn.execute(ins, (t, 100, 99, 101, None, t, t))
        self.assertIsNone(self.conn.execute("SELECT day_turnover_cum,day_volume_cum FROM ml_quote_snapshots").fetchone()[0])
        self.assertIsNone(self.conn.execute("SELECT column_default FROM information_schema.columns WHERE table_schema=current_schema() "
                                            "AND table_name='ml_quote_snapshots' AND column_name='day_turnover_cum'").fetchone()[0])
        self.reject(errors.UniqueViolation, ins, (t, 100, 99, 101, None, t, t))
        u = t + timedelta(seconds=1)
        self.reject(errors.CheckViolation, ins, (u, 100, 99, 101, None, t, t))                       # available before observed (future/hindsight)
        self.reject(errors.CheckViolation, ins, (u, 100, 99, 101, None, u + timedelta(seconds=2), u))  # collected before available
        self.reject(errors.CheckViolation, ins, (u, 100, 102, 101, None, u, u))                      # crossed book
        self.reject(errors.CheckViolation, ins, (u, 0, 99, 101, None, u, u))
        self.reject(errors.CheckViolation, ins, (u, 100, 99, 101, -1, u, u))

    def test_collection_tasks_state_machine(self):
        ins = ("INSERT INTO ml_collection_tasks(kind,source,symbol,interval,trade_date,status,expected_count,got_count,last_error,lease_until) "
               "VALUES ('STOCK_CANDLE','TOSS',%s,'1m','2026-10-05',%s,%s,%s,%s,%s)")
        d = self.conn.execute
        d(ins, ("T001", "PENDING", None, None, None, None))
        d(ins, ("T002", "RUNNING", None, None, None, T0))
        d(ins, ("T003", "DONE", 390, 390, None, None))
        d(ins, ("T004", "PARTIAL", 390, 100, None, None))
        d(ins, ("T005", "FAILED", None, None, "boom", None))
        self.reject(errors.UniqueViolation, ins, ("T001", "PENDING", None, None, None, None))
        self.reject(errors.CheckViolation, ins, ("T006", "RUNNING", None, None, None, None))      # RUNNING needs a lease
        self.reject(errors.CheckViolation, ins, ("T006", "FAILED", None, None, None, None))       # FAILED needs a reason
        self.reject(errors.CheckViolation, ins, ("T006", "DONE", 390, 100, None, None))           # DONE cannot be short
        self.reject(errors.CheckViolation, ins, ("T006", "PARTIAL", 390, 390, None, None))        # PARTIAL must be short
        self.reject(errors.CheckViolation, ins, ("T006", "DONE", None, None, None, None))
        self.reject(errors.CheckViolation, ins, ("T006", "UNKNOWN", None, None, None, None))

    def test_run_provenance_columns_accept_only_known_adjustment_values(self):
        self.conn.execute("INSERT INTO ml_collection_runs(source,interval,requested_symbols,requested_count,status,started_at,price_adjustment,params,provider_ref,trade_date) "
                          "VALUES ('TOSS','1d','[]',1,'COMPLETED',%s,'UNADJUSTED','{\"a\":1}','ref','2026-10-05')", (T0,))
        self.reject(errors.CheckViolation, "INSERT INTO ml_collection_runs(source,interval,requested_symbols,requested_count,status,started_at,price_adjustment) "
                    "VALUES ('TOSS','1d','[]',1,'COMPLETED',%s,'MAYBE')", (T0,))


class CandidateContractTests(DbCase):
    def test_v1_extension_keeps_v1_contract_and_checks_new_columns(self):
        self.apply(M002)
        candidate(self.conn.execute, "c-after")  # a v1 writer that knows nothing about the new columns
        self.assertEqual(self.conn.execute("SELECT count(*) FROM ml_strategy_candidates WHERE horizon_style IS NULL AND decision_class IS NULL "
                                           "AND exclusion_code IS NULL AND pre_state IS NULL").fetchone()[0], 2)
        with self.assertRaises(errors.CheckViolation):
            candidate(self.conn.execute, "c-v2", version="v2")                  # existing contract CHECK is intentionally still in force
        up = "UPDATE ml_strategy_candidates SET horizon_style=%s,decision_class=%s,exclusion_code=%s,pre_state=%s WHERE candidate_key='c-1'"
        self.reject(errors.CheckViolation, up, ("LONG", None, None, None))
        self.reject(errors.CheckViolation, up, (None, "MAYBE", None, None))
        self.reject(errors.CheckViolation, up, (None, "ENTER", "NO_LIQUIDITY", None))   # exclusion_code only with EXCLUDE
        self.reject(errors.CheckViolation, up, (None, None, "NO_LIQUIDITY", None))      # NULL decision_class must NOT bypass it
        self.reject(errors.CheckViolation, up, ("SCALP", None, "NO_LIQUIDITY", None))
        self.reject(errors.CheckViolation, up, (None, "EXCLUDE", "", None))             # EXCLUDE needs a non-empty code when one is given
        self.reject(errors.CheckViolation, up, (None, None, None, "[1]"))
        self.conn.execute(up, ("SCALP", "EXCLUDE", "NO_LIQUIDITY", '{"scout":1}'))
        self.conn.execute(up, (None, "EXCLUDE", None, None))                            # no code at all stays allowed

    def test_proposed_v2_contract_works_in_isolation_and_keeps_v1_rows(self):
        # proposed/003 is never applied by this work; here it runs only inside the throw-away test database.
        self.apply(M002)
        before = fingerprint(self.conn, ["ml_strategy_candidates"], {"ml_strategy_candidates": [c for c in column_map(self.conn, "ml_strategy_candidates")]})
        proposed = (MIGRATIONS / "proposed" / "003_candidates_v2_contract.sql").read_text(encoding="utf-8")
        self.conn.execute(proposed)
        self.assertEqual(fingerprint(self.conn, ["ml_strategy_candidates"]), before)
        candidate(self.conn.execute, "c-v1-more")
        self.reject(errors.CheckViolation, "INSERT INTO ml_strategy_candidates(candidate_key,contract_version,engine_instance_id,invocation_sequence,run_id,"
                    "strategy_version,execution_mode,symbol,quote_observed_at,decision_at,available_at,collected_at,quote_price,quote_source,history_count,"
                    "entry_armed_before,confirmation_count_before,position_quantity_before,entry_evaluation_performed,metadata) "
                    "VALUES ('c-v1-noma','v1','e',1,'r','v','PAPER','T001',%s,%s,%s,%s,100,'q',1,false,0,0,false,'{}')", (T0, T0, T0, T0))
        self.conn.execute("INSERT INTO ml_strategy_candidates(candidate_key,contract_version,engine_instance_id,invocation_sequence,run_id,"
                          "strategy_version,execution_mode,symbol,quote_observed_at,decision_at,available_at,collected_at,quote_price,quote_source,history_count,"
                          "entry_armed_before,confirmation_count_before,position_quantity_before,entry_evaluation_performed,metadata,"
                          "horizon_style,decision_class,pre_state) VALUES ('c-v2','v2','e',2,'r','v','PAPER','T001',%s,%s,%s,%s,100,'q',0,false,0,0,false,'{}',"
                          "'SWING','WATCH','{\"scout\":2}')", (T0, T0, T0, T0))
        self.reject(errors.CheckViolation, "INSERT INTO ml_strategy_candidates(candidate_key,contract_version,engine_instance_id,invocation_sequence,run_id,"
                    "strategy_version,execution_mode,symbol,quote_observed_at,decision_at,available_at,collected_at,quote_price,quote_source,history_count,"
                    "entry_armed_before,confirmation_count_before,position_quantity_before,entry_evaluation_performed,metadata) "
                    "VALUES ('c-v2-bad','v2','e',3,'r','v','PAPER','T001',%s,%s,%s,%s,100,'q',0,false,0,0,false,'{}')", (T0, T0, T0, T0))


class LegacyDependencyTests(DbCase):
    def test_legacy_tables_depend_only_on_each_other_accounts_and_stocks(self):
        legacy = {"orders", "executions", "order_events", "cash_transactions", "signals", "strategy_runs", "positions", "strategy_preset_market"}
        edges = self.conn.execute(
            "SELECT conrelid::regclass::text, confrelid::regclass::text FROM pg_constraint WHERE contype='f' "
            "AND connamespace=current_schema()::regnamespace").fetchall()
        in_legacy = {(a.split(".")[-1], b.split(".")[-1]) for a, b in edges if a.split(".")[-1] in legacy}
        outside_children = {(a, b) for a, b in {(a.split(".")[-1], b.split(".")[-1]) for a, b in edges} if b in legacy and a not in legacy}
        self.assertEqual(outside_children, set(), "no non-legacy table may depend on a legacy table")
        self.assertEqual({b for _, b in in_legacy} - legacy, {"accounts", "stocks"})


class EnvIsolationTests(unittest.TestCase):
    """The application modules these tests import load <project>/.env at import time; the tests must never read it."""

    def test_application_modules_were_imported_without_any_env_access(self):
        self.assertEqual(ENV_ACCESS, [], "an application import touched a .env file or changed os.environ")

    def test_guard_hides_and_refuses_a_decoy_env_file_and_leaves_os_environ_alone(self):
        from auto_trader import settings as app_settings   # already imported (isolated) at module import
        with tempfile.TemporaryDirectory(prefix="folio-env-decoy-") as folder:
            decoy = Path(folder) / ".env"
            decoy.write_text("FOLIO_DECOY_SECRET=must-never-be-read\n", encoding="utf-8")
            seen = []
            with env_files_blocked(seen):
                self.assertFalse(decoy.exists())
                for attempt in (decoy.read_text, decoy.read_bytes, decoy.open, lambda: open(decoy), lambda: open(str(decoy), "rb")):
                    with self.assertRaises(PermissionError):
                        attempt()
                app_settings._load_env_file(decoy)    # the real loader: exists() is False -> returns without reading
                (Path(folder) / "ordinary.txt").write_text("x", encoding="utf-8")   # other files keep working
                self.assertEqual((Path(folder) / "ordinary.txt").read_text(encoding="utf-8"), "x")
            self.assertNotIn("FOLIO_DECOY_SECRET", os.environ)
            self.assertEqual(len(seen), 5)    # read_text, read_bytes, open x3 refused
            self.assertIn(str(decoy), ENV_PROBES)
            self.assertEqual(decoy.read_text(encoding="utf-8"), "FOLIO_DECOY_SECRET=must-never-be-read\n")   # guard is released

    def test_fresh_interpreter_imports_this_module_without_opening_any_env_file(self):
        # An audit hook in a separate interpreter REFUSES (not just records) every open() of a .env*, below the Python-level guard.
        code = (
            "import importlib.util, sys\n"
            "hits = []\n"
            "def hook(event, args):\n"
            "    if event == 'open' and args and isinstance(args[0], (str, bytes)) and "
            "__import__('os').path.basename(__import__('os').fsdecode(args[0])).lower().startswith('.env'):\n"
            "        hits.append(args[0]); raise RuntimeError('env open refused')\n"
            "sys.addaudithook(hook)\n"
            "spec = importlib.util.spec_from_file_location('folio_data02_under_audit', sys.argv[1])\n"
            "module = importlib.util.module_from_spec(spec); sys.modules[spec.name] = module\n"
            "sys.path.insert(0, sys.argv[2]); spec.loader.exec_module(module)\n"
            "assert 'auto_trader.settings' in sys.modules\n"
            "print('OPENED=%d GUARD=%d PROBED=%d' % (len(hits), len(module.ENV_ACCESS), len(module.ENV_PROBES)))\n")
        proc = subprocess.run([sys.executable, "-c", code, str(Path(__file__).resolve()), str(MIGRATIONS.parent.parent)],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                              env={k: v for k, v in os.environ.items() if not k.startswith("FOLIO_TEST_PG_")})
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        self.assertIn("OPENED=0 GUARD=0 PROBED=", proc.stdout)


class MigrationLockingTests(DbCase):
    """Apply and rollback of one migration are serialized on one advisory lock; every check happens after the lock, READ COMMITTED."""
    ADVISORY_CLASS = 1145132097

    def popen(self, path, args=("-v", "ON_ERROR_STOP=1"), env=None):
        return subprocess.Popen(self.psql_cmd(path, args), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                encoding="utf-8", errors="replace", env=self.psql_env(**(env or {})))

    def advisory_count(self, obj, granted):
        monitor = self.__dict__.setdefault("_monitor", self.new_conn())
        return monitor.execute("SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND classid::bigint=%s AND objid::bigint=%s AND granted=%s",
                               (self.ADVISORY_CLASS, obj, granted)).fetchone()[0]

    def relation_waiters(self, table):
        monitor = self.__dict__.setdefault("_monitor", self.new_conn())
        return monitor.execute("SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation WHERE c.relname=%s AND NOT l.granted",
                               (table,)).fetchone()[0]

    def wait_until(self, predicate, what, proc=None, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            if proc is not None:
                self.assertIsNone(proc.poll(), f"process ended before: {what}")
            time.sleep(0.05)
        self.fail("timed out waiting for " + what)

    def paused(self, name, seconds, label):
        marker = "SELECT pg_temp.folio_lock_all();"
        return self.variant(name, marker, f"{marker}\nSELECT pg_sleep({seconds});", label)   # pause AFTER the locks, BEFORE state/DDL

    def tables(self):
        return self.conn.execute("SELECT count(*) FROM pg_tables WHERE schemaname='public' AND tablename=ANY(%s)", (list(NEW_TABLES),)).fetchone()[0]

    def finish(self, proc, expect=0):
        out, err = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, expect, err)
        return err

    def test_files_share_one_lock_per_migration_and_differ_between_migrations(self):
        keys = {}
        for name in (M001, R001, M002, R002):
            found = re.findall(r"pg_advisory_xact_lock\((\d+), (\d+)\)", (MIGRATIONS / name).read_text(encoding="utf-8"))
            self.assertEqual(len(found), 1, name)
            keys[name] = found[0]
        self.assertEqual(keys[M001], keys[R001])
        self.assertEqual(keys[M002], keys[R002])
        self.assertNotEqual(keys[M001], keys[M002])
        self.assertEqual(keys[M001], (str(self.ADVISORY_CLASS), "1"))

    def test_001_rollback_queues_behind_a_running_apply_on_the_same_lock_then_sees_the_finished_state(self):
        first = self.popen(self.paused(M001, 2, "apply-pause"))
        try:
            self.wait_until(lambda: self.advisory_count(1, True) == 1, "apply to hold the migration lock", first)
            started = time.monotonic()
            second = self.popen(MIGRATIONS / R001)
            self.wait_until(lambda: self.advisory_count(1, False) == 1, "rollback to queue on the SAME advisory lock", second)
            self.assertEqual(self.tables(), 0, "apply is uncommitted")
            self.finish(second)
        finally:
            self.finish(first)
        self.assertGreater(time.monotonic() - started, 0.5)
        self.assertEqual(self.tables(), 0)    # apply committed first; rollback then saw 'full' under fresh state and removed it cleanly
        self.assertNotIn("params", column_map(self.conn, "ml_collection_runs"))

    def test_001_apply_queues_behind_a_running_rollback_then_installs(self):
        self.apply(M001)
        first = self.popen(self.paused(R001, 2, "rollback-pause"))
        try:
            self.wait_until(lambda: self.advisory_count(1, True) == 1, "rollback to hold the migration lock", first)
            second = self.popen(MIGRATIONS / M001)
            self.wait_until(lambda: self.advisory_count(1, False) == 1, "apply to queue on the SAME advisory lock", second)
            self.finish(second)
        finally:
            self.finish(first)
        self.assertEqual(self.tables(), 5)    # rollback removed everything, then apply re-created it: a consistent full install
        self.assertEqual(set(RUN_NEW_COLUMNS) - set(column_map(self.conn, "ml_collection_runs")), set())

    def test_001_two_concurrent_applies_serialize_and_the_second_is_a_verified_no_op(self):
        first = self.popen(self.paused(M001, 2, "apply-pause"))
        try:
            self.wait_until(lambda: self.advisory_count(1, True) == 1, "first apply to hold the lock", first)
            second = self.popen(MIGRATIONS / M001)
            self.wait_until(lambda: self.advisory_count(1, False) == 1, "second apply to queue", second)
            self.finish(second)
        finally:
            self.finish(first)
        before = self.snapshot()
        self.apply(M001)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.tables(), 5)

    def test_001_a_busy_migration_lock_fails_closed_within_lock_timeout_and_changes_nothing(self):
        self.apply(M001)
        before = self.snapshot()
        first = self.popen(self.paused(M001, 6, "long-pause"))
        try:
            self.wait_until(lambda: self.advisory_count(1, True) == 1, "apply to hold the lock", first)
            started = time.monotonic()
            proc = self.refused(R001)
            elapsed = time.monotonic() - started
            self.assertIn("lock timeout", proc.stderr)
            self.assertLess(elapsed, 5.0)
        finally:
            self.finish(first)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.tables(), 5)

    def test_002_apply_and_rollback_share_their_own_lock(self):
        self.apply(M002)
        first = self.popen(self.variant(R002, "LOCK TABLE public.ml_strategy_candidates IN ACCESS EXCLUSIVE MODE;",
                                        "LOCK TABLE public.ml_strategy_candidates IN ACCESS EXCLUSIVE MODE;\nSELECT pg_sleep(2);", "pause002"))
        try:
            self.wait_until(lambda: self.advisory_count(2, True) == 1, "002 rollback to hold the lock", first)
            self.assertEqual(self.advisory_count(1, True), 0, "001 and 002 must not share a lock")
            second = self.popen(MIGRATIONS / M002)
            self.wait_until(lambda: self.advisory_count(2, False) == 1, "002 apply to queue on the same lock", second)
            self.finish(second)
        finally:
            self.finish(first)
        self.assertEqual(set(CAND_NEW_COLUMNS) - set(column_map(self.conn, "ml_strategy_candidates")), set())

    def test_default_isolation_levels_are_overridden_and_a_row_committed_during_the_lock_wait_is_never_lost(self):
        # Under REPEATABLE READ / SERIALIZABLE the snapshot would be frozen BEFORE the wait: a writer committing while the rollback
        # queues would stay invisible and the table would be dropped with its row. READ COMMITTED must be forced.
        cases = (
            (M001, R001, "market_sessions", "rollback refused: market_sessions holds rows",
             lambda c: c.execute("INSERT INTO market_sessions VALUES ('KRX','2026-10-05',true,'REGULAR',%s,%s,390,'synthetic',NULL,NULL)", (T0, T0 + timedelta(minutes=390))),
             lambda: self.conn.execute("DELETE FROM market_sessions")),
            (M002, R002, "ml_strategy_candidates", "new candidate columns hold data",
             lambda c: c.execute("UPDATE ml_strategy_candidates SET horizon_style='SWING'"),
             lambda: self.conn.execute("UPDATE ml_strategy_candidates SET horizon_style=NULL")),
        )
        for isolation in ("serializable", "repeatable\\ read"):
            for apply_name, rollback_name, table, message, write, clean in cases:
                with self.subTest(isolation=isolation, table=table):
                    self.apply(apply_name)
                    writer = self.new_conn(autocommit=False)
                    write(writer)                                       # uncommitted: holds a row lock the rollback must queue behind
                    proc = self.popen(MIGRATIONS / rollback_name, env={"PGOPTIONS": f"-c default_transaction_isolation={isolation}"})
                    try:
                        self.wait_until(lambda: self.relation_waiters(table) >= 1, "rollback to queue behind the writer", proc)
                        writer.commit()                                  # commits WHILE the rollback is waiting for its lock
                        out, err = proc.communicate(timeout=60)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                    self.assertNotEqual(proc.returncode, 0, "rollback must refuse: the committed row is visible after the lock wait\n" + out)
                    self.assertIn(message, err)
                    self.assertEqual(self.tables() if table == "market_sessions" else 5, 5)
                    self.assertEqual(self.conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))).fetchone()[0],
                                     1 if table == "market_sessions" else 1)
                    clean()

    def test_psql_single_transaction_flag_with_a_stricter_default_still_pins_read_committed(self):
        env = {"PGOPTIONS": "-c default_transaction_isolation=repeatable\\ read"}
        flags = ("-v", "ON_ERROR_STOP=1", "-1")
        for name in (M001, M002, R002, R001):
            self.apply(name, args=flags, env=env)
        self.assertEqual(self.tables(), 0)
        for name in (M001, M002):
            self.apply(name, args=flags, env=env)
        self.assertEqual(self.tables(), 5)

    def test_a_query_before_the_file_under_a_stricter_default_makes_the_level_unpinnable_and_every_file_refuses(self):
        self.apply(M001)
        self.apply(M002)
        before = self.snapshot()
        query = self.tmp / "earlier-query.sql"
        query.write_text("SELECT 1;\n", encoding="utf-8")
        for name in (M001, R001, M002, R002):
            proc = self.refused(name, "must be called before any query", args=("-v", "ON_ERROR_STOP=1", "-1", "-f", str(query)),
                                env={"PGOPTIONS": "-c default_transaction_isolation=repeatable\\ read"})
            self.assertEqual(self.snapshot(), before, name)
        self.assertEqual(self.advisory_count(1, True) + self.advisory_count(2, True), 0, "no lock may outlive a refused run")

    def test_rollback_failing_midway_restores_everything_and_releases_the_lock(self):
        self.apply(M001)
        self.apply(M002)
        before = self.snapshot()
        for name, old in ((R001, "ALTER TABLE public.ml_collection_runs DROP COLUMN params;"),
                          (R002, "ALTER TABLE public.ml_strategy_candidates DROP COLUMN horizon_style;")):
            path = self.variant(name, old, "PERFORM 1/0;\n  " + old, "fail")
            proc = self.refused(path)
            self.assertIn("division by zero", proc.stderr)
            self.assertEqual(self.snapshot(), before, name)
        self.assertEqual(self.advisory_count(1, True) + self.advisory_count(2, True), 0)
        self.apply(R002)
        self.apply(R001)

    def test_a_table_appearing_while_the_targets_are_locked_is_refused(self):
        # Simulates an outside session creating a target between discovery and re-discovery by rewriting the locker's second pass.
        path = self.variant(M001, "  again := pg_temp.folio_targets();",
                            "  EXECUTE 'CREATE TABLE public.market_sessions (x int)';\n  again := pg_temp.folio_targets();", "appears")
        before = self.snapshot()
        proc = self.refused(path, "the set of DATA-02 tables changed while locking")
        self.assertEqual(self.snapshot(), before)


class RollbackHiddenObjectTests(DbCase):
    """A rollback must refuse anything its DROPs would silently remove: expression/partial indexes, extra CHECKs, statistics,
    column privileges and other dependents. The refusal changes nothing; removing the object lets the rollback proceed."""

    def check(self, rollback, fragment, mutate, undo):
        self.conn.execute(mutate)
        before = self.snapshot()
        self.refused(rollback, fragment)
        self.assertEqual(self.snapshot(), before, "refused rollback must change nothing")
        self.conn.execute(undo)

    def test_001_rollback_refuses_hidden_objects_on_provenance_columns_and_new_tables(self):
        self.apply(M001)
        dep_runs, acl_runs = "depend on a provenance column", "column privileges"
        cases = [
            ("expression index", dep_runs, "CREATE INDEX hidden_expr ON ml_collection_runs ((coalesce(provider_ref, '')))", "DROP INDEX hidden_expr"),
            ("partial index", dep_runs, "CREATE INDEX hidden_partial ON ml_collection_runs (id) WHERE trade_date IS NOT NULL", "DROP INDEX hidden_partial"),
            ("extra CHECK", dep_runs, "ALTER TABLE ml_collection_runs ADD CONSTRAINT hidden_check CHECK (params IS NULL OR jsonb_typeof(params) = 'object')",
             "ALTER TABLE ml_collection_runs DROP CONSTRAINT hidden_check"),
            ("extended statistics", dep_runs, "CREATE STATISTICS hidden_stat ON provider_ref, trade_date FROM ml_collection_runs", "DROP STATISTICS hidden_stat"),
            ("column ACL on a provenance column", acl_runs, f"GRANT SELECT (params) ON ml_collection_runs TO {OTHER_ROLE}",
             f"REVOKE ALL (params) ON ml_collection_runs FROM {OTHER_ROLE}"),
            ("column ACL on a new table", "column privileges", f"GRANT SELECT (name) ON instrument_facts TO {OTHER_ROLE}",
             f"REVOKE ALL (name) ON instrument_facts FROM {OTHER_ROLE}"),
            ("statistics on a new table", "dependent objects", "CREATE STATISTICS hidden_tbl_stat ON symbol, name FROM instrument_facts", "DROP STATISTICS hidden_tbl_stat"),
            ("view on a new table", "dependent objects", "CREATE VIEW hidden_view AS SELECT * FROM market_sessions", "DROP VIEW hidden_view"),
            ("publication of a new table", "dependent objects", "CREATE PUBLICATION hidden_pub FOR TABLE ml_quote_snapshots", "DROP PUBLICATION hidden_pub"),
            ("foreign key onto a new table", "dependent objects",
             "CREATE TABLE hidden_child (s text, o timestamptz, FOREIGN KEY (s, o) REFERENCES instrument_facts(symbol, observed_at))", "DROP TABLE hidden_child"),
        ]
        for label, fragment, mutate, undo in cases:
            with self.subTest(label):
                self.check(R001, fragment, mutate, undo)
        self.apply(R001)       # with every hidden object removed the rollback is clean again

    def test_002_rollback_refuses_hidden_objects_on_the_new_candidate_columns(self):
        self.apply(M002)
        dep = "depend on a migration-002 column"
        cases = [
            ("expression index", dep, "CREATE INDEX hidden_expr ON ml_strategy_candidates ((coalesce(horizon_style, '')))", "DROP INDEX hidden_expr"),
            ("partial index", dep, "CREATE INDEX hidden_partial ON ml_strategy_candidates (symbol) WHERE decision_class = 'ENTER'", "DROP INDEX hidden_partial"),
            ("extra CHECK", dep, "ALTER TABLE ml_strategy_candidates ADD CONSTRAINT hidden_check CHECK (pre_state IS NULL OR pre_state ? 'k' OR true)",
             "ALTER TABLE ml_strategy_candidates DROP CONSTRAINT hidden_check"),
            ("extended statistics", dep, "CREATE STATISTICS hidden_stat ON horizon_style, decision_class FROM ml_strategy_candidates", "DROP STATISTICS hidden_stat"),
            ("column ACL", "column privileges", f"GRANT SELECT (exclusion_code) ON ml_strategy_candidates TO {OTHER_ROLE}",
             f"REVOKE ALL (exclusion_code) ON ml_strategy_candidates FROM {OTHER_ROLE}"),
        ]
        for label, fragment, mutate, undo in cases:
            with self.subTest(label):
                self.check(R002, fragment, mutate, undo)
        self.apply(R002)

    def test_rollbacks_preserve_row_counts_and_hashes_of_every_existing_table(self):
        tables = base_tables(self.conn)
        columns = {t: list(column_map(self.conn, t)) for t in tables}
        before = fingerprint(self.conn, tables, columns)
        for name in (M001, M002, R002, R001, M001, M002):
            self.apply(name)
            self.assertEqual(fingerprint(self.conn, tables, columns), before, name)
        self.apply(R002)
        self.apply(R001)
        self.assertEqual(fingerprint(self.conn, tables, columns), before)
        self.assertEqual(catalog(self.conn, tables), catalog_baseline(self, tables))


def catalog_baseline(case, tables):
    """Structure of the tables as the pre-DATA-02 37-table baseline defines them (fresh database)."""
    name = "folio_mvp_test_b" + uuid4().hex[:12]
    with connect() as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        with connect(name) as fresh:
            fresh.execute(BASELINE_37_SQL.read_text(encoding="utf-8"))
            return catalog(fresh, tables)
    finally:
        with connect() as admin:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


if __name__ == "__main__":
    unittest.main()
