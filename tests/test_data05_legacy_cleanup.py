"""DATA-05 checks: removal of the 8 legacy tables (proposed migration 004) and the approved schema.sql.

Runs ONLY against an isolated loopback test PostgreSQL, configured exactly like tests/test_data02_migration.py
(FOLIO_TEST_PG_PORT / FOLIO_TEST_PG_USER=folio_mvp_test_* / FOLIO_TEST_PG_PASSWORD / FOLIO_TEST_PSQL; the role needs CREATEDB).
In addition to those checks this module installs a connection guard at import time: any psycopg connection whose host is not
loopback or whose port is 5432/8000 (or differs from FOLIO_TEST_PG_PORT) raises before a socket is opened. Synthetic data only;
the application's settings/.env are never read (the data02 module imports them under its .env guard).
Run:  python -m unittest discover -s tests -p "test_data05_legacy_cleanup.py"
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import psycopg
from psycopg import errors, sql

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_data02_migration as d02  # noqa: E402  (installs the common isolation guard FIRST, then imports application modules under its .env guard)

PROPOSED = d02.MIGRATIONS / "proposed"
M004 = "proposed/004_drop_legacy_paper_tables.sql"
CURRENT_SCHEMA = d02.SCHEMA_SQL            # the approved auto_trader/schema.sql (34 tables, no legacy tables)
LEGACY = ("cash_transactions", "executions", "order_events", "orders", "signals", "strategy_runs", "positions", "strategy_preset_market")
OWNED_SEQUENCES = ("cash_transactions_id_seq", "executions_id_seq", "order_events_id_seq", "orders_id_seq", "signals_id_seq", "strategy_runs_id_seq")
FORBIDDEN_PORTS = d02.FORBIDDEN_PORTS
LOOPBACK = d02.LOOPBACK
# The connection / child-process guard lives in test_data02_migration (installed when that module is imported, before any application
# module is loaded). These aliases keep the DATA-05 checks below pointing at the one common implementation.
_guard_conninfo = d02.guard_conninfo
_install_connection_guard = d02.install_connection_guard
_install_connection_guard()


def psql_bin(name):
    return str(Path(d02.PgConfig.psql).with_name(name + (".exe" if os.name == "nt" else "")))


def expect_rows(conn):
    """The manifest a verified backup would list: 'table=rows:sha256' of the ORIGINAL rows (what the apply command passes as
    folio_expect_manifest). sha256 = sha256(utf8(string_agg(t::text, E'\\n' ORDER BY t::text))), empty table = sha256 of ''."""
    query = ("SELECT count(*)::text || ':' || encode(sha256(convert_to(coalesce(string_agg(x::text, E'\\n' ORDER BY x::text), ''), 'UTF8')), 'hex') "
             "FROM {} x")
    return ",".join(f"{t}={conn.execute(sql.SQL(query).format(sql.Identifier(t))).fetchone()[0]}" for t in sorted(LEGACY))


def fake_manifest(rows=1):
    return ",".join(f"{t}={rows}:{'0' * 64}" for t in sorted(LEGACY))


def strip_comments(text):
    return "\n".join(line.split("--", 1)[0] for line in text.splitlines())


class ConnectionGuardTests(unittest.TestCase):
    """The guard is checked WITHOUT opening any connection: its decision function is called directly, and both psycopg entry points
    are verified to be the guarded wrappers. (A test that really tried 5432 would itself break the no-5432 rule.)"""

    def test_guard_decision_refuses_operating_ports_non_loopback_and_foreign_ports(self):
        os.environ.setdefault("FOLIO_TEST_PG_PORT", "55471")
        allowed = os.environ["FOLIO_TEST_PG_PORT"]
        for kwargs in (dict(host="127.0.0.1", port=5432), dict(host="localhost", port=8000), dict(host="10.0.0.5", port=int(allowed)),
                       dict(host="127.0.0.1", port=1), dict(host="127.0.0.1"), dict(port=int(allowed)), dict()):
            with self.assertRaises(RuntimeError, msg=kwargs):
                _guard_conninfo((), dict(dbname="postgres", **kwargs))
        for text in ("host=127.0.0.1 port=5432 dbname=auto_trader", "dbname=auto_trader", "postgresql://127.0.0.1:5432/auto_trader"):
            with self.assertRaises(RuntimeError, msg=text):
                _guard_conninfo((text,), {})
        _guard_conninfo((), dict(host="127.0.0.1", port=int(allowed), dbname="x"))   # the isolated cluster itself is accepted

    def test_both_psycopg_entry_points_are_guarded(self):
        self.assertTrue(getattr(psycopg, "_folio_data05_guard", False))
        self.assertEqual(psycopg.connect.__name__, "guarded_module_connect")
        self.assertEqual(psycopg.Connection.connect.__func__.__name__, "guarded_classmethod")
        self.assertIs(d02.psycopg, psycopg)

    def test_conninfo_bypasses_are_refused(self):
        allowed = os.environ.setdefault("FOLIO_TEST_PG_PORT", "55471")
        base = dict(host="127.0.0.1", port=int(allowed), dbname="x")
        for extra in (dict(hostaddr="10.0.0.5"), dict(hostaddr="127.0.0.1"), dict(service="prod"), dict(passfile="x"), dict(options="-c a=b")):
            with self.assertRaises(RuntimeError, msg=extra):
                _guard_conninfo((), {**base, **extra})
        with self.assertRaises(RuntimeError):
            _guard_conninfo((f"host=127.0.0.1 port={allowed} hostaddr=10.1.1.1 dbname=x",), {})
        with self.assertRaises(RuntimeError):
            _guard_conninfo((f"host=127.0.0.1,10.0.0.9 port={allowed} dbname=x",), {})
        for var in ("PGHOSTADDR", "PGSERVICE", "PGHOST", "PGPORT"):
            with self.subTest(var), unittest.mock.patch.dict(os.environ, {var: "10.0.0.5"}):
                with self.assertRaises(RuntimeError):
                    _guard_conninfo((), base)

    def test_child_libpq_programs_are_pinned_and_cannot_be_redirected(self):
        allowed = os.environ.setdefault("FOLIO_TEST_PG_PORT", "55471")
        ok = ["psql", "-X", "-h", "127.0.0.1", "-p", allowed, "-U", "folio_mvp_test_a", "-d", "x", "-v", "folio_expect_manifest=orders=1:0", "-f", "a.sql"]
        d02.guard_child_argv(ok)
        for bad in (["psql", "-p", allowed], ["psql", "-h", "127.0.0.1"], ["psql", "-h", "10.0.0.5", "-p", allowed], ["pg_dump", "-h", "127.0.0.1", "-p", "5432"],
                    ["pg_restore", "-h", "localhost", "-p", "8000"], ["psql", "-h", "127.0.0.1", "-p", "1"],
                    ["psql", "-h", "127.0.0.1", "-p", allowed, "postgresql://10.0.0.5:5432/db"],
                    ["psql", "-h", "127.0.0.1", "-p", allowed, "-d", "host=10.0.0.5 dbname=x"],
                    ["psql", "-h", "127.0.0.1", "-p", allowed, "--host=10.0.0.5"]):
            with self.subTest(bad), self.assertRaises(RuntimeError):
                d02.guard_child_argv(bad)
        # the Popen hook itself refuses before any process starts
        with self.assertRaises(RuntimeError):
            subprocess.run(["psql", "-h", "127.0.0.1", "-p", "5432", "-c", "select 1"])
        self.assertEqual(subprocess.Popen.__init__.__name__, "guarded_popen")

    def test_child_environment_drops_every_inherited_libpq_variable(self):
        poisoned = {"PGHOSTADDR": "10.0.0.5", "PGHOST": "10.0.0.5", "PGPORT": "5432", "PGSERVICE": "prod", "PGSERVICEFILE": "x", "PGPASSFILE": "x",
                    "PGOPTIONS": "-c x=y", "PGDATABASE": "prod", "PGUSER": "prod", "PGSSLMODE": "require", "PGPASSWORD": "operating-secret"}
        with unittest.mock.patch.dict(os.environ, {**poisoned, "FOLIO_TEST_PG_PORT": "55471", "FOLIO_TEST_PG_USER": "folio_mvp_test_a"}):
            env = d02.child_env(password="synthetic")
        self.assertEqual((env["PGHOST"], env["PGPORT"], env["PGUSER"], env["PGPASSWORD"]), ("127.0.0.1", "55471", "folio_mvp_test_a", "synthetic"))
        for var in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGPASSFILE", "PGOPTIONS", "PGDATABASE"):
            self.assertNotIn(var, env, var)
        self.assertNotEqual(env.get("PGPASSWORD"), "operating-secret")

    def test_explicit_safe_pgoptions_survive_the_child_guard_and_everything_else_is_refused(self):
        allowed = os.environ.setdefault("FOLIO_TEST_PG_PORT", "55471")
        safe = "-c default_transaction_isolation=repeatable\\ read"
        for ok in (safe, "-c default_transaction_isolation=serializable", "-c search_path=decoy,public"):
            env = d02.guarded_child_env({"PGOPTIONS": ok, "PGPASSWORD": "synthetic", "PGHOST": "10.0.0.5", "PGPORT": "5432", "PGHOSTADDR": "10.0.0.5"})
            self.assertEqual(env["PGOPTIONS"], ok)
            self.assertEqual((env["PGHOST"], env["PGPORT"], env["PGPASSWORD"]), ("127.0.0.1", allowed, "synthetic"))   # host/port bypass stays closed
            self.assertNotIn("PGHOSTADDR", env)
        for bad in ("-c search_path=x -c role=postgres", "-c session_authorization=postgres", "-h 10.0.0.5", "-c default_transaction_isolation=serializable; x"):
            with self.subTest(bad), self.assertRaises(RuntimeError):
                d02.guarded_child_env({"PGOPTIONS": bad})
        with unittest.mock.patch.dict(os.environ, {"PGOPTIONS": "-c role=postgres", "PGHOST": "10.0.0.5"}):
            inherited = d02.guarded_child_env(None)                      # nothing passed explicitly: the inherited value is dropped, not trusted
        self.assertNotIn("PGOPTIONS", inherited)
        self.assertEqual(inherited["PGHOST"], "127.0.0.1")

    def test_guard_is_installed_before_any_application_module_is_imported(self):
        text = (Path(d02.__file__)).read_text(encoding="utf-8")
        self.assertLess(text.index("install_connection_guard()\n\nENV_ACCESS"), text.index('import_isolated("auto_trader.settings"'))
        own = Path(__file__).read_text(encoding="utf-8")
        self.assertLess(own.index("import test_data02_migration as d02"), own.index("PROPOSED = "))
        self.assertNotIn("def guarded" + "_module_connect", own, "one common guard implementation, no private copy")

    def test_test_settings_never_point_at_operating_services(self):
        d02.require_isolated()
        self.assertNotIn(int(d02.PgConfig.port), FORBIDDEN_PORTS)
        self.assertIn(d02.PgConfig.host, LOOPBACK)
        self.assertTrue(d02.PgConfig.user.startswith("folio_mvp_test_"))
        self.assertEqual(str(d02.PgConfig.port), os.environ["FOLIO_TEST_PG_PORT"])


class LegacyCase(d02.DbCase):
    """Throw-away DB = 37-table pre-DATA-02 baseline + seed + migrations 001 and 002 = the 42-table operating shape (synthetic)."""

    def setUp(self):
        super().setUp()
        self.apply(d02.M001)
        self.apply(d02.M002)
        self.assertEqual(len(d02.base_tables(self.conn)), 42)

    def state(self):
        tables = d02.base_tables(self.conn)
        return tables, d02.catalog(self.conn, tables), d02.fingerprint(self.conn, tables)

    def variant004(self, old, new, label):
        text = (d02.MIGRATIONS / M004).read_text(encoding="utf-8")
        self.assertEqual(text.count(old), 1, old)
        path = self.tmp / f"{label}-004.sql"
        path.write_text(text.replace(old, new), encoding="utf-8")
        return path

    def apply004(self, expect=None, args=None, **kw):
        expect = expect_rows(self.conn) if expect is None else expect
        return self.run_file(M004, args=args if args is not None else ("-v", "ON_ERROR_STOP=1", "-v", f"folio_expect_manifest={expect}"), **kw)

    def must_drop(self, **kw):
        proc = self.apply004(**kw)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def must_refuse(self, contains=None, **kw):
        before = self.state()
        proc = self.apply004(**kw)
        self.assertNotEqual(proc.returncode, 0, "expected a refusal:\n" + proc.stdout)
        if contains:
            self.assertIn(contains, proc.stderr)
        self.assertEqual(self.state(), before, "a refused run must change nothing")
        return proc


class DropMigrationTests(LegacyCase):
    def test_removes_exactly_the_8_legacy_tables_and_changes_nothing_else(self):
        tables, cat, fp = self.state()
        kept = [t for t in tables if t not in LEGACY]
        self.assertEqual(len(kept), 34)
        self.assertEqual(len(LEGACY), 8)
        sequences_before = {r[0] for r in self.conn.execute("SELECT relname FROM pg_class WHERE relkind='S' AND relnamespace='public'::regnamespace")}
        self.must_drop()
        tables_after, cat_after, fp_after = self.state()
        self.assertEqual(tables_after, kept)
        self.assertEqual(len(tables_after), 34)
        self.assertEqual({t: fp_after[t] for t in kept}, {t: fp[t] for t in kept}, "every preserved table keeps all rows byte for byte")
        self.assertEqual({t: cat_after[t] for t in kept}, {t: cat[t] for t in kept}, "every preserved table keeps its structure")
        sequences_after = {r[0] for r in self.conn.execute("SELECT relname FROM pg_class WHERE relkind='S' AND relnamespace='public'::regnamespace")}
        self.assertEqual(sequences_before - sequences_after, set(OWNED_SEQUENCES))
        self.assertEqual(sequences_after - sequences_before, set())
        for protected in ("accounts", "stocks", "risk_daily_snapshots", "live_orders", "live_order_events", "broker_accounts", "admin_users",
                          "auth_sessions", "paper_account_state", "ml_strategy_decisions", "ml_strategy_candidates", "ml_raw_candles"):
            self.assertIn(protected, tables_after)
        # the accounts/stocks foreign-key triggers of the dropped tables are gone, the tables still accept and reject rows normally
        self.conn.execute("INSERT INTO stocks VALUES ('T900','After drop','KOSPI')")
        self.conn.execute("DELETE FROM stocks WHERE symbol='T900'")

    def test_idempotent_when_already_removed(self):
        exp = expect_rows(self.conn)
        self.must_drop()
        first = self.state()
        proc = self.must_drop(expect=exp)      # the operator repeats the same command; the tables are gone, so nothing is checked or changed
        self.assertIn("already removed", proc.stderr)
        self.assertEqual(self.state(), first)

    def test_migration_text_has_no_cascade_delete_truncate_rename_and_drops_exactly_the_8_in_dependency_order(self):
        code = strip_comments((d02.MIGRATIONS / M004).read_text(encoding="utf-8"))
        for word in ("CASCADE", "DELETE", "TRUNCATE", "RENAME", "ALTER TABLE", "DROP SCHEMA", "DROP DATABASE", "DROP OWNED"):
            self.assertNotRegex(code, rf"(?i)\b{word}\b", word)
        self.assertEqual(re.findall(r"(?i)\bDROP\s+([A-Z]+)\s+(%s|\S+)\s+(\w+)", code.replace("ON COMMIT DROP", "")),
                         [("TABLE", "%s", "RESTRICT")], "exactly one DROP statement: DROP TABLE %s RESTRICT, executed per pinned oid")
        self.assertEqual(code.count("DROP TABLE %s RESTRICT"), 1)
        order = re.findall(r"\(\d, '(\w+)',\s+'[0-9a-f]{32}'\)", code)
        self.assertEqual(order, ["cash_transactions", "executions", "order_events", "orders", "signals", "strategy_runs", "positions", "strategy_preset_market"])
        pos = {n: i for i, n in enumerate(order)}
        for child, parent in (("executions", "orders"), ("order_events", "orders"), ("cash_transactions", "orders"), ("orders", "signals"), ("signals", "strategy_runs")):
            self.assertLess(pos[child], pos[parent], f"{child} must be dropped before {parent}")
        self.assertNotIn("folio_expect_rows", code, "the row-count-only contract is replaced by the sha256 manifest")
        locks = re.findall(r"pg_advisory_xact_lock\((\d+), (\d)\)", code)
        self.assertEqual(locks, [("1145132097", "1"), ("1145132097", "2"), ("1145132097", "4")], "same keys as migrations 001/002 and always in the order 1, 2, 4")
        for name in (d02.M001, d02.R001, d02.M002, d02.R002):
            text = (d02.MIGRATIONS / name).read_text(encoding="utf-8")
            self.assertIn("pg_advisory_xact_lock(1145132097, %s)" % ("1" if name.startswith("001") else "2"), text, name)
        self.assertIn("CREATE TEMP TABLE folio_pin", code)
        self.assertNotRegex(code, r"(?i)DROP TABLE public\.", "drops go through the pinned oid, never through a name")
        self.assertIn("COMMIT;", code)
        self.assertEqual(code.count("BEGIN ISOLATION LEVEL READ COMMITTED"), 1)

    def test_signatures_in_the_migration_match_the_schema_sql_definition(self):
        # The migration refuses a table whose structure differs from schema.sql; prove it accepts exactly what schema.sql creates.
        self.must_drop()

    def test_manifest_is_mandatory_and_must_match_the_backup_rows_and_content(self):
        exp = expect_rows(self.conn)
        self.must_refuse("folio_expect_manifest is missing", args=("-v", "ON_ERROR_STOP=1"))
        self.must_refuse("folio_expect_manifest is missing", expect="")
        changed = exp.replace("orders=1:", "orders=2:")
        self.assertNotEqual(changed, exp)
        self.must_refuse("orders: rows/sha256 are 1:", expect=changed)
        self.must_refuse("must list exactly the 8 target tables", expect=exp.rsplit(",", 1)[0])
        self.must_refuse("malformed entry", expect=exp + ",x;DROP TABLE accounts=1:0")
        self.must_refuse("malformed entry", expect=exp.replace("orders=1:", "orders=1"))
        self.must_refuse("duplicate entry orders", expect=exp + "," + [e for e in exp.split(",") if e.startswith("orders=")][0])
        # data written after the backup was verified: one more row than the backup holds
        self.conn.execute("INSERT INTO strategy_runs(settings) VALUES ('{}')")
        self.must_refuse("strategy_runs: rows/sha256 are 2:", expect=exp)
        self.must_drop(expect=expect_rows(self.conn))

    def test_same_row_count_with_changed_content_is_refused(self):
        exp = expect_rows(self.conn)
        for label, statement in (("update a text column", "UPDATE signals SET reason = reason || ' (edited)'"),
                                 ("update a number", "UPDATE executions SET price = price + 1"),
                                 ("update a json column", "UPDATE strategy_runs SET settings = '{\"changed\":true}'"),
                                 ("append one blank", "UPDATE order_events SET message = message || ' '")):
            with self.subTest(label):
                before_count = self.conn.execute("SELECT count(*) FROM signals").fetchone()[0]
                self.conn.execute(statement)
                self.assertEqual(self.conn.execute("SELECT count(*) FROM signals").fetchone()[0], before_count)
                self.must_refuse("rows/sha256 are", expect=exp)
                exp = expect_rows(self.conn)    # a refreshed manifest of the changed data would be accepted again...
        self.must_drop(expect=exp)              # ...proving only the manifest, not the data, decides

    def test_every_one_of_the_34_preserved_tables_is_fingerprinted_before_and_after(self):
        path = self.variant004("EXECUTE format('DROP TABLE %s RESTRICT', t.oid::regclass);",
                               "EXECUTE format('DROP TABLE %s RESTRICT', t.oid::regclass);\n    IF t.name = 'positions' THEN UPDATE public.long_term_watch_notes SET note = note || 'x'; END IF;", "touch-preserved")
        before = self.state()
        proc = self.run_file(path, args=("-v", "ON_ERROR_STOP=1", "-v", f"folio_expect_manifest={expect_rows(self.conn)}"))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("post-check failed: a preserved table changed (long_term_watch_notes)", proc.stderr)
        self.assertEqual(self.state(), before)

    def test_common_advisory_locks_with_migrations_001_and_002(self):
        for key in (1, 2, 4):
            with self.subTest(key=key):
                holder = self.new_conn(autocommit=False)
                holder.execute("SELECT pg_advisory_xact_lock(1145132097, %s)", (key,))   # what 001/002 apply+rollback (or another 004) hold
                try:
                    proc = self.must_refuse("lock timeout")
                finally:
                    holder.rollback()
                    holder.close()

    def test_unexpected_owned_sequence_and_event_trigger_are_refused(self):
        self.conn.execute("CREATE SEQUENCE ext_seq OWNED BY positions.quantity")
        try:
            self.must_refuse("owned sequences of the targets are")
        finally:
            self.conn.execute("DROP SEQUENCE ext_seq")
        self.conn.execute("CREATE SCHEMA ext_evt")
        self.conn.execute("CREATE FUNCTION ext_evt.f() RETURNS event_trigger LANGUAGE plpgsql AS 'BEGIN NULL; END'")
        try:
            self.conn.execute("CREATE EVENT TRIGGER ext_et ON ddl_command_end EXECUTE FUNCTION ext_evt.f()")
        except errors.InsufficientPrivilege:
            self.skipTest("the test role may not create event triggers (superuser only)")
        try:
            self.must_refuse("event triggers exist")
        finally:
            self.conn.execute("DROP EVENT TRIGGER ext_et")

    def test_event_trigger_check_runs_before_the_first_ddl_statement(self):
        text = strip_comments((d02.MIGRATIONS / M004).read_text(encoding="utf-8"))
        first_check = text.index("pg_event_trigger")
        first_ddl = min(text.index(k) for k in ("CREATE FUNCTION", "CREATE TEMP TABLE"))
        self.assertLess(first_check, first_ddl, "the event-trigger refusal must precede every DDL statement of the file")
        superuser = os.environ.get("FOLIO_TEST_PG_SUPERUSER", "")
        if not superuser.startswith("folio_mvp_test_"):
            self.skipTest("FOLIO_TEST_PG_SUPERUSER (a folio_mvp_test_* superuser of the isolated cluster) is needed to create an event trigger")
        with psycopg.connect(host=d02.PgConfig.host, port=int(d02.PgConfig.port), dbname=self.dbname, user=superuser,
                             password=os.environ.get("FOLIO_TEST_PG_SUPERUSER_PASSWORD", ""), connect_timeout=5, autocommit=True) as su:
            su.execute("CREATE FUNCTION public.ext_fired() RETURNS event_trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'EVENT-TRIGGER-FIRED'; END $$")
            su.execute("CREATE EVENT TRIGGER ext_et_start ON ddl_command_start EXECUTE FUNCTION public.ext_fired()")
            try:
                # the owner role's own DDL would now fail, so the state is snapshotted through the superuser-free helper only after the run
                proc = self.apply004()
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("event triggers exist", proc.stderr)
                self.assertNotIn("EVENT-TRIGGER-FIRED", proc.stderr, "no DDL of the migration may run while an event trigger exists")
            finally:
                su.execute("DROP EVENT TRIGGER ext_et_start")
                su.execute("DROP FUNCTION public.ext_fired()")
        self.assertEqual(len(d02.base_tables(self.conn)), 42)

    def test_price_adjustment_check_of_migration_001_is_verified_under_the_locks(self):
        self.conn.execute("ALTER TABLE ml_collection_runs DROP CONSTRAINT ml_collection_runs_price_adjustment_check")
        self.must_refuse("price_adjustment CHECK differs from migration 001")
        self.conn.execute("ALTER TABLE ml_collection_runs ADD CONSTRAINT ml_collection_runs_price_adjustment_check CHECK (price_adjustment IS NULL OR price_adjustment IN ('ADJUSTED'))")
        self.must_refuse("price_adjustment CHECK differs from migration 001")
        self.conn.execute("ALTER TABLE ml_collection_runs DROP CONSTRAINT ml_collection_runs_price_adjustment_check")
        self.conn.execute("ALTER TABLE ml_collection_runs ADD CONSTRAINT ml_collection_runs_price_adjustment_check "
                          "CHECK (price_adjustment IS NULL OR price_adjustment IN ('ADJUSTED','UNADJUSTED','UNKNOWN')) NOT VALID")
        self.must_refuse("price_adjustment CHECK differs from migration 001")
        self.conn.execute("ALTER TABLE ml_collection_runs DROP CONSTRAINT ml_collection_runs_price_adjustment_check")
        self.conn.execute("ALTER TABLE ml_collection_runs ADD CONSTRAINT ml_collection_runs_price_adjustment_check "
                          "CHECK (price_adjustment IS NULL OR price_adjustment IN ('ADJUSTED','UNADJUSTED','UNKNOWN'))")
        self.must_drop()

    def test_already_removed_state_still_requires_the_exact_34_tables(self):
        self.must_drop()
        self.conn.execute("CREATE TABLE ext_extra(id INT)")
        self.must_refuse("public tables are not exactly", expect=fake_manifest())
        self.conn.execute("DROP TABLE ext_extra")
        self.conn.execute("CREATE SEQUENCE orders_id_seq")
        self.must_refuse("a legacy sequence exists although the legacy tables are gone", expect=fake_manifest())

    def test_refuses_every_unsafe_state_and_changes_nothing(self):
        other = d02.OTHER_ROLE
        owner = d02.PgConfig.user
        cases = [
            ("other owner", f"ALTER TABLE signals OWNER TO {other}", f"ALTER TABLE signals OWNER TO {owner}", "signals: owner is"),
            ("extra table ACL", f"GRANT SELECT ON orders TO {other}", f"REVOKE ALL ON orders FROM {other}", "orders: has explicit privileges"),
            ("column ACL", f"GRANT SELECT (reason) ON signals TO {other}", f"REVOKE ALL (reason) ON signals FROM {other}", "signals: has column privileges"),
            ("row level security", "ALTER TABLE executions ENABLE ROW LEVEL SECURITY", "ALTER TABLE executions DISABLE ROW LEVEL SECURITY", "row level security"),
            ("external foreign key", "CREATE TABLE ext_ref(order_id BIGINT REFERENCES orders(id))", "DROP TABLE ext_ref", "public tables are not exactly"),
            ("view on a target", "CREATE VIEW v_orders AS SELECT id FROM orders", "DROP VIEW v_orders", "view"),
            ("extra column", "ALTER TABLE orders ADD COLUMN extra INTEGER", "ALTER TABLE orders DROP COLUMN extra", "orders: definition differs"),
            ("extra index", "CREATE INDEX ext_idx ON signals(symbol)", "DROP INDEX ext_idx", "signals: definition differs"),
            ("extended statistics", "CREATE STATISTICS ext_st ON symbol, side FROM signals", "DROP STATISTICS ext_st", "extended statistics"),
            ("inheritance child", "CREATE TABLE ext_child () INHERITS (signals)", "DROP TABLE ext_child", "public tables are not exactly"),
            ("user function", "CREATE FUNCTION public.ext_f() RETURNS int LANGUAGE sql AS 'SELECT 1'", "DROP FUNCTION public.ext_f()", "functions/procedures"),
            ("user trigger on accounts", "CREATE FUNCTION public.ext_t() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NEW; END'; "
             "CREATE TRIGGER ext_trg BEFORE UPDATE ON accounts FOR EACH ROW EXECUTE FUNCTION public.ext_t()",
             "DROP TRIGGER ext_trg ON accounts; DROP FUNCTION public.ext_t()", "accounts/stocks have user triggers"),
            ("missing protected table", "ALTER TABLE favorite_stocks RENAME TO favorite_stocks_x", "ALTER TABLE favorite_stocks_x RENAME TO favorite_stocks",
             "public tables are not exactly"),
            ("partial state (positions already gone)", "DROP TABLE positions", None, "partial state, only 7 of the 8"),
        ]
        for label, setup, teardown, message in cases:
            with self.subTest(label):
                self.conn.execute(setup)
                try:
                    self.must_refuse(message, expect=expect_rows(self.conn) if "positions already gone" not in label else
                                     fake_manifest())
                finally:
                    if teardown:
                        self.conn.execute(teardown)
                if teardown is None:
                    return  # the partial-state case is destructive for the fixture; it must stay last

    def test_default_through_an_owned_sequence_is_stopped_by_restrict_and_rolled_back(self):
        self.conn.execute("CREATE SCHEMA ext_other")  # outside public, so the exact-table-set check cannot pre-empt the RESTRICT path
        self.conn.execute("CREATE TABLE ext_other.ext_default(id BIGINT DEFAULT nextval('public.orders_id_seq'))")
        proc = self.must_refuse()
        self.assertRegex(proc.stderr, r"(?i)cannot drop|depend|uses a legacy sequence")

    def test_missing_data02_prerequisites_are_refused(self):
        self.apply(d02.R002)
        self.apply(d02.R001)
        self.assertEqual(len(d02.base_tables(self.conn)), 37)
        self.must_refuse("public tables are not exactly")

    def test_requires_the_owner_role(self):
        self.conn.execute(f"ALTER TABLE accounts OWNER TO {d02.OTHER_ROLE}")
        self.must_refuse("run as the owner of public.accounts")

    def test_busy_table_fails_within_lock_timeout_and_nothing_is_dropped(self):
        for blocker in ("accounts", "orders", "stocks"):
            with self.subTest(blocker):
                holder = self.new_conn(autocommit=False)
                holder.execute(sql.SQL("LOCK TABLE {} IN ACCESS SHARE MODE").format(sql.Identifier(blocker)))  # an ordinary reader inside a transaction
                try:
                    proc = self.must_refuse()
                    self.assertIn("lock timeout", proc.stderr)
                finally:
                    holder.rollback()
                    holder.close()

    def test_failure_after_some_drops_rolls_everything_back(self):
        before = self.state()
        path = self.variant004("EXECUTE format('DROP TABLE %s RESTRICT', t.oid::regclass);",
                               "IF t.name = 'orders' THEN PERFORM 1/0; END IF; EXECUTE format('DROP TABLE %s RESTRICT', t.oid::regclass);", "fail-mid")
        proc = self.run_file(path, args=("-v", "ON_ERROR_STOP=1", "-v", f"folio_expect_manifest={expect_rows(self.conn)}"))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("division by zero", proc.stderr)
        self.assertEqual(self.state(), before, "cash_transactions/executions/order_events were dropped inside the transaction and must come back")
        path = self.variant004("IF seq_after IS DISTINCT FROM seq_expected THEN RAISE", "IF TRUE OR seq_after IS DISTINCT FROM seq_expected THEN RAISE", "fail-post")
        proc = self.run_file(path, args=("-v", "ON_ERROR_STOP=1", "-v", f"folio_expect_manifest={expect_rows(self.conn)}"))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("post-check failed", proc.stderr)
        self.assertEqual(self.state(), before, "a failing post-condition must undo all 8 drops")

    def test_executor_variants_are_all_atomic(self):
        exp = expect_rows(self.conn)
        before = self.state()
        proc = self.run_file(M004, args=("-v", "folio_expect_manifest=orders=9:0"))  # no ON_ERROR_STOP, no -1: the file protects itself
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(self.state(), before)
        proc = self.run_file(M004, args=("-1", "-v", "ON_ERROR_STOP=1", "-v", f"folio_expect_manifest={exp}"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(d02.base_tables(self.conn)), 34)

    def test_repeatable_read_default_is_pinned_back_to_read_committed(self):
        self.conn.execute(f"ALTER DATABASE {self.dbname} SET default_transaction_isolation = 'repeatable read'")
        proc = self.apply004()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(d02.base_tables(self.conn)), 34)

    def test_concurrent_writer_is_blocked_then_refused_never_lost(self):
        # An uncommitted INSERT into a legacy table holds a lock: the migration waits at most lock_timeout, refuses, and the row survives.
        exp = expect_rows(self.conn)
        writer = self.new_conn(autocommit=False)
        writer.execute("INSERT INTO strategy_runs(settings) VALUES ('{\"late\":true}')")
        try:
            self.must_refuse("lock timeout")
        finally:
            writer.commit()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM strategy_runs").fetchone()[0], 2)
        self.must_refuse("strategy_runs: rows/sha256 are 2:", expect=exp)


class EmptyDbCase(d02.DbCase):
    """Like DbCase but WITHOUT applying any schema (the current schema.sql is applied by the test)."""
    seeded = False

    def setUp(self):
        d02.require_isolated()
        self.dbname = "folio_mvp_test_t" + os.urandom(6).hex()
        self.extra = []
        self.tmp = Path(tempfile.mkdtemp(prefix="folio-mig-"))
        with d02.connect() as admin:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(self.dbname)))
        self.addCleanup(self.drop)
        self.conn = self.new_conn()
        self.conn.execute(sql.SQL("GRANT CREATE ON SCHEMA public TO {}").format(sql.Identifier(d02.OTHER_ROLE)))


class MigratedEmptyCase(LegacyCase):
    seeded = False


class ProposedSchemaTests(unittest.TestCase):
    def setUp(self):
        d02.require_isolated()

    def case(self, cls):
        case = cls("runTest")
        case.setUp()
        self.addCleanup(case.doCleanups)
        return case

    def new_case(self, seeded):
        return self.case(LegacyCase if seeded else MigratedEmptyCase)

    def fresh_proposed_db(self):
        return self.case(EmptyDbCase)

    def apply_proposed(self, conn):
        conn.execute(CURRENT_SCHEMA.read_text(encoding="utf-8"))   # exactly what the application does at start

    def test_proposed_text_never_creates_a_legacy_table_or_uses_migration_only_syntax(self):
        text = CURRENT_SCHEMA.read_text(encoding="utf-8")
        code = strip_comments(text)
        for name in LEGACY:
            self.assertNotRegex(code, rf"(?i)\b(CREATE\s+TABLE|ALTER\s+TABLE|CREATE\s+INDEX|REFERENCES|ON)\s+(IF\s+NOT\s+EXISTS\s+)?(public\.)?{name}\b", name)
        self.assertNotRegex(code, r"(?<![\w])orders_account_time")
        for needle in ("\\set", "\\if", "BEGIN ISOLATION", "pg_temp", "pg_advisory", "DROP TABLE"):
            self.assertNotIn(needle, code, needle)
        self.assertNotRegex(code, r"(?is)\bDROP\b[^;]*\bCASCADE\b")
        self.assertNotRegex(code, r"(?i)\b(DELETE\s+FROM|TRUNCATE)\b")
        current_tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", d02.BASELINE_37_SQL.read_text(encoding="utf-8")))
        proposed_tables = {t for t in re.findall(r"CREATE TABLE IF NOT EXISTS (?:public\.)?(\w+)", code)}
        self.assertEqual(current_tables - proposed_tables, set(LEGACY))
        self.assertEqual(proposed_tables - current_tables, set(d02.NEW_TABLES))
        self.assertEqual(len(proposed_tables), 34)
        self.assertEqual(len(current_tables), 37)

    def test_baseline_fixture_keeps_the_37_table_pre_data02_shape_separate_from_the_34_table_schema(self):
        baseline = d02.BASELINE_37_SQL.read_text(encoding="utf-8")
        self.assertEqual(len(set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", baseline))), 37)
        for name in LEGACY:
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {name} (", baseline)
        for name in d02.NEW_TABLES:
            self.assertNotIn(name, baseline)
        current = strip_comments(CURRENT_SCHEMA.read_text(encoding="utf-8"))
        for name in LEGACY:
            self.assertNotIn(f"CREATE TABLE IF NOT EXISTS {name} (", current)

    def test_fresh_database_gets_34_tables_and_no_legacy_table(self):
        case = self.fresh_proposed_db()
        self.apply_proposed(case.conn)
        tables = d02.base_tables(case.conn)
        self.assertEqual(len(tables), 34)
        self.assertEqual(set(tables) & set(LEGACY), set())
        self.assertTrue(set(d02.NEW_TABLES) <= set(tables))
        self.assertEqual({r[0] for r in case.conn.execute("SELECT relname FROM pg_class WHERE relkind='S' AND relnamespace='public'::regnamespace")} & set(OWNED_SEQUENCES), set())
        cols = {r[0] for r in case.conn.execute("SELECT column_name FROM information_schema.columns WHERE table_name='ml_strategy_candidates'")}
        self.assertTrue(set(d02.CAND_NEW_COLUMNS) <= cols)

    def test_repeated_application_start_changes_nothing(self):
        case = self.fresh_proposed_db()
        self.apply_proposed(case.conn)
        first = (d02.base_tables(case.conn), d02.catalog(case.conn, d02.base_tables(case.conn)))
        for _ in range(3):
            self.apply_proposed(case.conn)
        self.assertEqual((d02.base_tables(case.conn), d02.catalog(case.conn, d02.base_tables(case.conn))), first)

    def test_proposed_schema_is_structurally_identical_to_current_plus_001_plus_002_minus_the_8(self):
        case = self.fresh_proposed_db()
        self.apply_proposed(case.conn)
        migrated = self.new_case(seeded=False)       # 37-table baseline + 001 + 002 + 004 on an empty DB
        migrated.apply(d02.M001)
        migrated.apply(d02.M002)
        migrated.must_drop(expect=expect_rows(migrated.conn))
        names = d02.base_tables(migrated.conn)
        self.assertEqual(names, d02.base_tables(case.conn))
        self.assertEqual(d02.catalog(case.conn, names), d02.catalog(migrated.conn, names))
        for conn in (case.conn, migrated.conn):
            self.assertEqual(sorted(r[0] for r in conn.execute("SELECT conname || ':' || pg_get_constraintdef(oid) FROM pg_constraint WHERE connamespace='public'::regnamespace")),
                             sorted(r[0] for r in migrated.conn.execute("SELECT conname || ':' || pg_get_constraintdef(oid) FROM pg_constraint WHERE connamespace='public'::regnamespace")))

    def test_migrations_001_and_002_accept_a_schema_created_by_the_proposed_file(self):
        case = self.fresh_proposed_db()
        self.apply_proposed(case.conn)
        before = (d02.base_tables(case.conn), d02.catalog(case.conn, d02.base_tables(case.conn)))
        for name in (d02.M001, d02.M002):
            proc = case.run_file(name)
            self.assertEqual(proc.returncode, 0, proc.stderr)   # their exact-definition checks pass: no drift between the file and 001/002
        self.assertEqual((d02.base_tables(case.conn), d02.catalog(case.conn, d02.base_tables(case.conn))), before)

    def test_existing_database_path_never_recreates_legacy_tables_while_the_current_file_would(self):
        case = self.new_case(seeded=True)
        before = case.state()
        self.apply_proposed(case.conn)                       # new schema on a not-yet-cleaned DB: legacy untouched, nothing else changes
        self.assertEqual(case.state(), before)
        case.must_drop()
        after = case.state()
        self.assertEqual(len(after[0]), 34)
        for _ in range(2):
            self.apply_proposed(case.conn)                   # app restarts after the cleanup
            self.assertEqual(case.state(), after)
        self.assertEqual(set(d02.base_tables(case.conn)) & set(LEGACY), set())
        case.conn.execute(d02.BASELINE_37_SQL.read_text(encoding="utf-8"))   # the FORMER 37-table file: shows what an old app/branch would recreate
        self.assertEqual(set(d02.base_tables(case.conn)) & set(LEGACY), set(LEGACY))

    def test_proposed_schema_keeps_the_first_two_data02_contracts(self):
        case = self.fresh_proposed_db()
        self.apply_proposed(case.conn)
        with self.assertRaises(errors.CheckViolation):
            case.conn.execute("INSERT INTO ml_strategy_candidates(candidate_key,contract_version,engine_instance_id,invocation_sequence,run_id,strategy_version,"
                              "execution_mode,symbol,quote_observed_at,decision_at,available_at,collected_at,quote_price,quote_source,short_period,long_period,"
                              "history_count,entry_armed_before,confirmation_count_before,position_quantity_before,entry_evaluation_performed,metadata,exclusion_code) "
                              "VALUES ('k','v1','e',1,'r','v','PAPER','T',now(),now(),now(),now(),1,'q',5,20,0,false,0,0,false,'{}','X')")
        with self.assertRaises(errors.CheckViolation):
            case.conn.execute("INSERT INTO ml_strategy_candidates(candidate_key,contract_version,engine_instance_id,invocation_sequence,run_id,strategy_version,"
                              "execution_mode,symbol,quote_observed_at,decision_at,available_at,collected_at,quote_price,quote_source,short_period,long_period,"
                              "history_count,entry_armed_before,confirmation_count_before,position_quantity_before,entry_evaluation_performed,metadata) "
                              "VALUES ('k2','v2','e',2,'r','v','PAPER','T',now(),now(),now(),now(),1,'q',5,20,0,false,0,0,false,'{}')")


class ApplicationInitializeTests(unittest.TestCase):
    """The REAL application initialize() (auto_trader.database) against throw-away isolated databases: settings are replaced by the
    isolated test connection (no .env, no operating DB); no worker, API client or server is started."""

    def setUp(self):
        d02.require_isolated()

    def case(self, cls):
        case = cls("runTest")
        case.setUp()
        self.addCleanup(case.doCleanups)
        return case

    def run_initialize(self, case):
        import types
        database = sys.modules["auto_trader.database"]
        fake = types.SimpleNamespace(postgres_host=d02.PgConfig.host, postgres_port=int(d02.PgConfig.port), postgres_db=case.dbname,
                                     postgres_user=d02.PgConfig.user, postgres_password=d02.PgConfig.password)
        with unittest.mock.patch.object(database, "settings", fake):
            database.initialize()

    def test_repeated_initialize_on_a_cleaned_database_never_recreates_the_legacy_tables(self):
        case = self.case(LegacyCase)
        case.must_drop()
        after = case.state()
        self.assertEqual(len(after[0]), 34)
        for _ in range(3):
            self.run_initialize(case)
            self.assertEqual(case.state(), after)
        self.assertEqual(set(d02.base_tables(case.conn)) & set(LEGACY), set())
        self.assertEqual({r[0] for r in case.conn.execute("SELECT relname FROM pg_class WHERE relkind='S' AND relnamespace='public'::regnamespace")} & set(OWNED_SEQUENCES), set())

    def test_initialize_on_a_fresh_database_creates_34_tables_and_is_repeatable(self):
        case = self.case(EmptyDbCase)
        self.run_initialize(case)
        first = (d02.base_tables(case.conn), d02.catalog(case.conn, d02.base_tables(case.conn)))
        self.assertEqual(len(first[0]), 34)
        self.assertEqual(set(first[0]) & set(LEGACY), set())
        self.run_initialize(case)
        self.assertEqual((d02.base_tables(case.conn), d02.catalog(case.conn, d02.base_tables(case.conn))), first)

    def test_initialize_on_a_not_yet_cleaned_database_changes_nothing_and_leaves_the_legacy_rows(self):
        case = self.case(LegacyCase)
        before = case.state()
        self.run_initialize(case)
        self.assertEqual(case.state(), before)


class RecoveryTests(LegacyCase):
    """The only way back after the COMMIT is the protected backup. Proves the documented recipe on synthetic data: take a full
    dump, apply 004, restore exactly the 8 tables from that dump with a pg_restore list file, compare every row and structure."""

    def run_tool(self, tool, *args):
        proc = subprocess.run([psql_bin(tool), "-h", d02.PgConfig.host, "-p", d02.PgConfig.port, "-U", d02.PgConfig.user, *args],
                              capture_output=True, text=True, timeout=180, env=self.psql_env())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def test_restore_of_the_8_tables_from_a_full_dump_is_complete(self):
        if os.name == "posix" and self.tmp.stat().st_mode & 0o077:
            self.skipTest("the dump staging directory is not private (mode must be 0700): not a protected temporary location")
        dump = self.tmp / "full.dump"
        self.assertEqual(dump.parent, self.tmp, "the dump is staged only inside the private per-test directory")
        self.run_tool("pg_dump", "-d", self.dbname, "-Fc", "-f", str(dump))
        dump_sha = hashlib.sha256(dump.read_bytes()).hexdigest()
        legacy_tables, legacy_cat, legacy_fp = self.state()
        legacy_state = ({t: legacy_fp[t] for t in LEGACY}, {t: legacy_cat[t] for t in LEGACY})
        seq_before = {r[0]: r[1] for r in self.conn.execute("SELECT sequencename,last_value FROM pg_sequences WHERE schemaname='public'")}
        owners_before = dict(self.conn.execute("SELECT relname, pg_get_userbyid(relowner) FROM pg_class WHERE relnamespace='public'::regnamespace AND relname = ANY(%s)", (list(LEGACY),)).fetchall())
        self.must_drop()
        self.assertEqual(set(d02.base_tables(self.conn)) & set(LEGACY), set())
        self.assertEqual(hashlib.sha256(dump.read_bytes()).hexdigest(), dump_sha, "the dump is byte-identical after the migration (it is the only way back)")
        listing = self.run_tool("pg_restore", "-l", str(dump)).stdout.splitlines()
        names = "|".join(LEGACY)
        keep = [ln for ln in listing if not ln.startswith(";") and re.search(rf" public ({names})(_id_seq)?(\s|$)", ln) or "INDEX public orders_account_time" in ln]
        self.assertGreaterEqual(len(keep), 40)
        # TOC evidence: every kind of entry the 8 tables need is in the selection, nothing of any preserved table is.
        kinds = [re.sub(r"^\d+; \d+ \d+ ", "", ln) for ln in keep]
        for table in LEGACY:
            self.assertTrue(any(k.startswith(f"TABLE public {table} ") for k in kinds), f"TABLE {table}")
            self.assertTrue(any(k.startswith(f"TABLE DATA public {table} ") for k in kinds), f"TABLE DATA {table}")
            self.assertTrue(any(k.startswith(f"CONSTRAINT public {table} ") for k in kinds), f"primary key of {table}")
        for seq in OWNED_SEQUENCES:
            for kind in ("SEQUENCE", "SEQUENCE SET"):  # identity sequences have no separate "SEQUENCE OWNED BY" TOC entry (only serial ones do)
                self.assertTrue(any(k.startswith(f"{kind} public {seq} ") for k in kinds), f"{kind} {seq}")
        fk_lines = [k for k in kinds if k.startswith("FK CONSTRAINT public ")]
        self.assertEqual(len(fk_lines), 11, "all 11 foreign keys (including the ones to the preserved parents accounts/stocks) are selected")
        preserved = [t for t in d02.base_tables(self.conn) if t not in LEGACY]
        for table in preserved:
            self.assertFalse(any(re.match(rf"(TABLE|TABLE DATA|CONSTRAINT|INDEX|SEQUENCE[ A-Z]*) public {table} ", k) for k in kinds), f"{table} must not be restored")
        lst = self.tmp / "restore-8.lst"
        lst.write_text("\n".join(keep) + "\n", encoding="utf-8")
        self.run_tool("pg_restore", "-d", self.dbname, "--single-transaction", "--exit-on-error", "-L", str(lst), str(dump))
        tables, cat, fp = self.state()
        self.assertEqual(len(tables), 42)
        self.assertEqual(({t: fp[t] for t in LEGACY}, {t: cat[t] for t in LEGACY}), legacy_state, "rows and structure of all 8 tables are back")
        seq_after = {r[0]: r[1] for r in self.conn.execute("SELECT sequencename,last_value FROM pg_sequences WHERE schemaname='public'")}
        self.assertEqual(seq_after, seq_before, "identity counters are restored too (new ids cannot collide with restored rows)")
        owners_after = dict(self.conn.execute("SELECT relname, pg_get_userbyid(relowner) FROM pg_class WHERE relnamespace='public'::regnamespace AND relname = ANY(%s)", (list(LEGACY),)).fetchall())
        self.assertEqual(owners_after, owners_before, "the owning role of every restored table is the original one")
        self.assertEqual(hashlib.sha256(dump.read_bytes()).hexdigest(), dump_sha)
        sig = self.conn.execute("SELECT count(*) FROM pg_constraint WHERE contype='f' AND conrelid = ANY(%s::regclass[])", ([f"public.{t}" for t in LEGACY],)).fetchone()[0]
        self.assertEqual(sig, 11, "all 11 foreign keys of the 8 tables are back")
        self.must_drop()    # and the cleanup can be applied again on the restored state (same signature)


if __name__ == "__main__":
    unittest.main()
