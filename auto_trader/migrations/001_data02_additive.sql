-- DATA-02 migration 001: purely additive, fixed schema public. NOT applied automatically.
-- schema.sql is applied at every app start, so this file must NOT be merged into it
-- until the operating-DB application is explicitly approved.
-- Run as the OWNER role of public.ml_collection_runs, with the real executor:
--     psql -X -v ON_ERROR_STOP=1 -f 001_data02_additive.sql
-- The file wraps itself in one transaction (\set ON_ERROR_STOP + BEGIN/COMMIT), so a failure at any point
-- leaves nothing behind, even without -1. Idempotent: a re-run only succeeds if every existing object
-- matches the definitions below exactly (schema, owner, ACL, columns, constraints, indexes). It never
-- touches an existing row, constraint or index; a partial or different installation is refused.
-- Concurrency: 001 apply and rollback serialize on ONE transaction-scoped advisory lock, READ COMMITTED is pinned (a stricter default would freeze
-- the snapshot before the lock wait) and the file refuses otherwise; targets are discovered, locked and re-discovered only after that.
\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL READ COMMITTED;
-- Pin READ COMMITTED even if the role/database/session default is REPEATABLE READ or SERIALIZABLE (those would freeze the
-- snapshot BEFORE the lock wait, so a row committed while we waited would stay invisible to the checks). With psql -1 the
-- BEGIN above is a harmless no-op warning and this statement still applies because no query has run yet.
SET TRANSACTION ISOLATION LEVEL READ COMMITTED;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '60s';
SET LOCAL search_path = pg_catalog, pg_temp;

-- Verifies one DATA-02 table in the FIXED public schema against its expected definition.
-- Returns NULL when it matches, otherwise a description of the first difference (fail closed).
CREATE FUNCTION pg_temp.folio_table_problem(p_name text, p_md5 text) RETURNS text LANGUAGE plpgsql AS $f$
DECLARE r pg_class%ROWTYPE; sig text;
BEGIN
  SELECT * INTO r FROM pg_class WHERE oid = to_regclass('public.' || quote_ident(p_name));
  IF NOT FOUND THEN RETURN p_name || ': missing'; END IF;
  IF r.relkind <> 'r' OR r.relpersistence <> 'p' OR r.relispartition THEN RETURN p_name || ': not a plain permanent table'; END IF;
  IF pg_get_userbyid(r.relowner) <> current_user THEN RETURN p_name || ': owner is ' || pg_get_userbyid(r.relowner) || ', not ' || current_user; END IF;
  IF r.relacl IS NOT NULL AND r.relacl::text <> acldefault('r', r.relowner)::text THEN RETURN p_name || ': has explicit privileges (ACL) ' || r.relacl::text; END IF;
  IF r.reloptions IS NOT NULL THEN RETURN p_name || ': has storage options'; END IF;
  IF r.relrowsecurity OR r.relforcerowsecurity OR EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = r.oid) THEN
    RETURN p_name || ': row level security is configured (rows could be hidden)'; END IF;
  IF r.relhasrules OR EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = r.oid AND NOT tgisinternal) THEN
    RETURN p_name || ': has rules or triggers'; END IF;
  IF EXISTS (SELECT 1 FROM pg_inherits WHERE inhrelid = r.oid OR inhparent = r.oid) THEN RETURN p_name || ': takes part in inheritance'; END IF;
  SELECT md5((SELECT coalesce(string_agg(a.attname || ':' || format_type(a.atttypid, a.atttypmod) || ':' || a.attnotnull::text || ':' ||
                    coalesce(pg_get_expr(d.adbin, d.adrelid), '') || ':' || a.attidentity::text || a.attgenerated::text, ',' ORDER BY a.attnum), '')
              FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
              WHERE a.attrelid = r.oid AND a.attnum > 0 AND NOT a.attisdropped)
        || '|' || (SELECT coalesce(string_agg(c.conname || ':' || c.contype::text || ':' || c.convalidated::text || ':' || pg_get_constraintdef(c.oid), ';' ORDER BY c.conname), '')
              FROM pg_constraint c WHERE c.conrelid = r.oid AND c.contype <> 'n')
        || '|' || (SELECT coalesce(string_agg(pg_get_indexdef(i.indexrelid), ';' ORDER BY i.indexrelid::regclass::text), '')
              FROM pg_index i WHERE i.indrelid = r.oid)) INTO sig;
  IF sig <> p_md5 THEN RETURN p_name || ': definition differs from migration 001 (signature ' || sig || ')'; END IF;
  RETURN NULL;
END $f$;

-- Same, for the added columns (and their CHECK) on the pre-existing table public.ml_collection_runs.
CREATE FUNCTION pg_temp.folio_run_columns() RETURNS text LANGUAGE sql AS $f$
  SELECT coalesce(string_agg(a.attname || ':' || format_type(a.atttypid, a.atttypmod) || ':' || a.attnotnull::text || ':' ||
           coalesce(pg_get_expr(d.adbin, d.adrelid), '') || ':' || a.attidentity::text || a.attgenerated::text || ':' || a.attcollation::text, ',' ORDER BY a.attname), '')
  FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
  WHERE a.attrelid = 'public.ml_collection_runs'::regclass AND a.attnum > 0 AND NOT a.attisdropped
    AND a.attname IN ('params','price_adjustment','provider_ref','trade_date')
$f$;

-- Installation state of 001: 'none', 'full' or raises on a partial install. Also checks the executing role.
CREATE FUNCTION pg_temp.folio_state() RETURNS text LANGUAGE plpgsql AS $f$
DECLARE tabs int; cols int; runs pg_class%ROWTYPE;
BEGIN
  SELECT * INTO runs FROM pg_class WHERE oid = to_regclass('public.ml_collection_runs');
  IF NOT FOUND THEN RAISE EXCEPTION 'migration refused: public.ml_collection_runs does not exist'; END IF;
  IF pg_get_userbyid(runs.relowner) <> current_user THEN
    RAISE EXCEPTION 'migration refused: run as the owner of public.ml_collection_runs (owner %, current user %)', pg_get_userbyid(runs.relowner), current_user; END IF;
  IF runs.relkind <> 'r' OR runs.relrowsecurity OR runs.relforcerowsecurity OR EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = runs.oid)
     OR EXISTS (SELECT 1 FROM pg_inherits WHERE inhrelid = runs.oid OR inhparent = runs.oid) THEN
    RAISE EXCEPTION 'migration refused: public.ml_collection_runs is not a plain table or has row level security / inheritance'; END IF;
  SELECT count(*) INTO tabs FROM unnest(ARRAY['market_sessions','instrument_facts','ml_universe_members','ml_quote_snapshots','ml_collection_tasks']) t
    WHERE to_regclass('public.' || quote_ident(t)) IS NOT NULL;
  SELECT count(*) INTO cols FROM pg_attribute WHERE attrelid = runs.oid AND NOT attisdropped
    AND attname IN ('params','price_adjustment','provider_ref','trade_date');
  IF tabs = 0 AND cols = 0 THEN RETURN 'none'; END IF;
  IF tabs = 5 AND cols = 4 THEN RETURN 'full'; END IF;
  RAISE EXCEPTION 'migration refused: partial installation (% of 5 tables, % of 4 run columns present); resolve manually', tabs, cols;
END $f$;

-- Serializes migration 001 apply and rollback on ONE transaction-scoped advisory lock (same key in both files) and fails closed unless READ COMMITTED
-- is really in effect. Everything below (target discovery, locks, state and data checks) therefore happens AFTER this
-- point, with a fresh snapshot per statement, never from a view of the catalog or the data taken before the wait.
CREATE FUNCTION pg_temp.folio_serialize() RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'migration refused: transaction isolation is %, READ COMMITTED is required (do not wrap this file in another transaction)', current_setting('transaction_isolation'); END IF;
  PERFORM pg_advisory_xact_lock(1145132097, 1);   -- class 0x44415441 'DATA'; object 1 = migration 001 apply and rollback
END $f$;

-- Existing DATA-02 tables in the FIXED public schema (sorted). Called only after the migration lock is held.
CREATE FUNCTION pg_temp.folio_targets() RETURNS text[] LANGUAGE sql AS $f$
  SELECT coalesce(array_agg(t ORDER BY t), '{}'::text[])
  FROM unnest(ARRAY['market_sessions','instrument_facts','ml_universe_members','ml_quote_snapshots','ml_collection_tasks']) t
  WHERE to_regclass('public.' || quote_ident(t)) IS NOT NULL
$f$;

-- Locks every fixed-public target (children first, then the parent: the same order a writer takes) so nothing
-- can change between the checks and the DDL of this same transaction. The target set is discovered AFTER the migration
-- lock is held, locked, and rediscovered under those locks: any difference (a table created or dropped meanwhile) fails closed.
CREATE FUNCTION pg_temp.folio_lock_all() RETURNS void LANGUAGE plpgsql AS $f$
DECLARE t text; found text[]; again text[];
BEGIN
  found := pg_temp.folio_targets();
  FOREACH t IN ARRAY found LOOP
    EXECUTE format('LOCK TABLE public.%I IN ACCESS EXCLUSIVE MODE', t);
  END LOOP;
  LOCK TABLE public.ml_collection_runs IN ACCESS EXCLUSIVE MODE;
  again := pg_temp.folio_targets();
  IF again IS DISTINCT FROM found THEN
    RAISE EXCEPTION 'migration refused: the set of DATA-02 tables changed while locking (% -> %)', found, again; END IF;
END $f$;

-- Problems with the added provenance columns of public.ml_collection_runs (NULL = exactly as migration 001 defines them).
CREATE FUNCTION pg_temp.folio_run_problem() RETURNS text LANGUAGE plpgsql AS $f$
DECLARE def text;
BEGIN
  IF pg_temp.folio_run_columns() <> 'params:jsonb:false:::0,price_adjustment:text:false:::100,provider_ref:text:false:::100,trade_date:date:false:::0' THEN
    RETURN 'ml_collection_runs: provenance columns differ from migration 001 (' || pg_temp.folio_run_columns() || ')'; END IF;
  SELECT pg_get_constraintdef(oid) INTO def FROM pg_constraint WHERE conrelid = 'public.ml_collection_runs'::regclass
    AND conname = 'ml_collection_runs_price_adjustment_check' AND convalidated;
  IF def IS DISTINCT FROM 'CHECK (((price_adjustment IS NULL) OR (price_adjustment = ANY (ARRAY[''ADJUSTED''::text, ''UNADJUSTED''::text, ''UNKNOWN''::text]))))' THEN
    RETURN 'ml_collection_runs: price_adjustment CHECK differs from migration 001 (' || coalesce(def, 'missing') || ')'; END IF;
  RETURN NULL;
END $f$;

SELECT pg_temp.folio_serialize();
SELECT pg_temp.folio_lock_all();
SELECT pg_temp.folio_state() AS state_before;

-- Trading calendar so a missing bar can be told apart from a holiday / short session.
-- No rows are created here; the holiday source is still undecided (no guessed calendar).
CREATE TABLE IF NOT EXISTS public.market_sessions (
    market TEXT NOT NULL CHECK (market <> ''),
    trade_date DATE NOT NULL,
    is_open BOOLEAN NOT NULL,
    session_kind TEXT NOT NULL CHECK (session_kind IN ('REGULAR','LATE_OPEN','EARLY_CLOSE','HOLIDAY')),
    open_at TIMESTAMPTZ,
    close_at TIMESTAMPTZ,
    expected_1m_bars INTEGER CHECK (expected_1m_bars IS NULL OR expected_1m_bars >= 0),
    source TEXT NOT NULL CHECK (source <> ''),
    verified_at TIMESTAMPTZ,            -- NULL = not verified against an authoritative source
    note TEXT,
    PRIMARY KEY (market, trade_date),
    CHECK ((is_open AND session_kind <> 'HOLIDAY' AND open_at IS NOT NULL AND close_at IS NOT NULL
            AND close_at > open_at AND expected_1m_bars IS NOT NULL AND expected_1m_bars > 0)
           OR (NOT is_open AND session_kind = 'HOLIDAY' AND COALESCE(expected_1m_bars, 0) = 0))
);

-- Point-in-time instrument facts. observed_at = OUR receipt time (never back-dated).
-- Unknown stays NULL; it is never coerced to false/0.
CREATE TABLE IF NOT EXISTS public.instrument_facts (
    symbol TEXT NOT NULL CHECK (symbol <> ''),
    observed_at TIMESTAMPTZ NOT NULL,
    name TEXT,
    market TEXT,
    currency TEXT,
    security_type TEXT,
    is_common_share BOOLEAN,
    status TEXT,
    krx_trading_suspended BOOLEAN,
    liquidation_trading BOOLEAN,
    source TEXT NOT NULL CHECK (source <> ''),
    collection_run_id BIGINT REFERENCES public.ml_collection_runs(id) ON DELETE SET NULL,
    raw_payload JSONB NOT NULL,
    PRIMARY KEY (symbol, observed_at)
);
CREATE INDEX IF NOT EXISTS instrument_facts_observed ON public.instrument_facts(observed_at);

-- Explicit sample/universe membership (which symbols a dataset/breadth figure is based on).
CREATE TABLE IF NOT EXISTS public.ml_universe_members (
    universe_key TEXT NOT NULL CHECK (universe_key <> ''),
    symbol TEXT NOT NULL CHECK (symbol <> ''),
    valid_from TIMESTAMPTZ NOT NULL,
    valid_to TIMESTAMPTZ,
    reason TEXT NOT NULL CHECK (reason IN ('FIXED','RANKING','MANUAL')),
    rank INTEGER CHECK (rank IS NULL OR rank > 0),
    observed_at TIMESTAMPTZ NOT NULL,
    collection_run_id BIGINT REFERENCES public.ml_collection_runs(id) ON DELETE SET NULL,
    PRIMARY KEY (universe_key, symbol, valid_from),
    CHECK (valid_to IS NULL OR valid_to > valid_from)
);
CREATE INDEX IF NOT EXISTS ml_universe_members_symbol ON public.ml_universe_members(symbol, valid_from);

-- Quote/orderbook snapshot taken at decision time only (not a tick store).
-- day_*_cum are provider-supplied cumulative figures; NULL when the provider did not
-- supply them. They are never derived from price*volume and have no default.
CREATE TABLE IF NOT EXISTS public.ml_quote_snapshots (
    source TEXT NOT NULL CHECK (source <> ''),
    symbol TEXT NOT NULL CHECK (symbol <> ''),
    observed_at TIMESTAMPTZ NOT NULL,
    price NUMERIC NOT NULL CHECK (price > 0),
    best_bid NUMERIC CHECK (best_bid IS NULL OR best_bid > 0),
    best_ask NUMERIC CHECK (best_ask IS NULL OR best_ask > 0),
    bid_qty NUMERIC CHECK (bid_qty IS NULL OR bid_qty >= 0),
    ask_qty NUMERIC CHECK (ask_qty IS NULL OR ask_qty >= 0),
    day_turnover_cum NUMERIC CHECK (day_turnover_cum IS NULL OR day_turnover_cum >= 0),
    day_volume_cum NUMERIC CHECK (day_volume_cum IS NULL OR day_volume_cum >= 0),
    provider_at TIMESTAMPTZ,
    available_at TIMESTAMPTZ NOT NULL,
    collected_at TIMESTAMPTZ NOT NULL,
    decision_key TEXT,
    raw_payload JSONB NOT NULL,
    PRIMARY KEY (source, symbol, observed_at),
    CHECK (observed_at <= available_at),
    CHECK (available_at <= collected_at),
    CHECK (best_bid IS NULL OR best_ask IS NULL OR best_ask >= best_bid)
);
CREATE INDEX IF NOT EXISTS ml_quote_snapshots_available ON public.ml_quote_snapshots(symbol, available_at);
CREATE INDEX IF NOT EXISTS ml_quote_snapshots_decision ON public.ml_quote_snapshots(decision_key) WHERE decision_key IS NOT NULL;

-- Collection task state / gap-repair bookkeeping (does not alter existing RUNNING runs).
CREATE TABLE IF NOT EXISTS public.ml_collection_tasks (
    kind TEXT NOT NULL CHECK (kind IN ('STOCK_CANDLE','INDICATOR_CANDLE','MACRO','QUOTE_SNAPSHOT')),
    source TEXT NOT NULL CHECK (source <> ''),
    symbol TEXT NOT NULL CHECK (symbol <> ''),
    interval TEXT NOT NULL CHECK (interval <> ''),
    trade_date DATE NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDING','RUNNING','DONE','PARTIAL','FAILED','ABANDONED')),
    expected_count INTEGER CHECK (expected_count IS NULL OR expected_count >= 0),
    got_count INTEGER CHECK (got_count IS NULL OR got_count >= 0),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error TEXT,
    lease_until TIMESTAMPTZ,
    collection_run_id BIGINT REFERENCES public.ml_collection_runs(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, source, symbol, interval, trade_date),
    CHECK (status <> 'RUNNING' OR lease_until IS NOT NULL),
    CHECK (status <> 'FAILED' OR last_error IS NOT NULL),
    CHECK (status <> 'DONE' OR (expected_count IS NOT NULL AND got_count IS NOT NULL AND got_count >= expected_count)),
    CHECK (status <> 'PARTIAL' OR (expected_count IS NOT NULL AND got_count IS NOT NULL AND got_count < expected_count))
);
CREATE INDEX IF NOT EXISTS ml_collection_tasks_open ON public.ml_collection_tasks(status, trade_date)
    WHERE status IN ('PENDING','RUNNING','PARTIAL','FAILED');

-- Nullable provenance on existing runs. No default, so no table rewrite; legacy rows stay NULL = unknown.
ALTER TABLE public.ml_collection_runs ADD COLUMN IF NOT EXISTS params JSONB;
ALTER TABLE public.ml_collection_runs ADD COLUMN IF NOT EXISTS price_adjustment TEXT
    CHECK (price_adjustment IS NULL OR price_adjustment IN ('ADJUSTED','UNADJUSTED','UNKNOWN'));
ALTER TABLE public.ml_collection_runs ADD COLUMN IF NOT EXISTS provider_ref TEXT;
ALTER TABLE public.ml_collection_runs ADD COLUMN IF NOT EXISTS trade_date DATE;

-- Everything that exists now must be exactly what this migration defines.
DO $$
DECLARE t text; h text; p text; problems text[] := '{}';
BEGIN
  FOR t, h IN SELECT * FROM (VALUES
    ('market_sessions', '87be755e3e84c7072ba6f1e1263c200f'),
    ('instrument_facts', '0c7fd8f5322c54bd65cd69805518d21d'),
    ('ml_universe_members', 'd380ade08ef4288521fc11ac08b418af'),
    ('ml_quote_snapshots', '7a0360ae9af8ed82edc14e8874805517'),
    ('ml_collection_tasks', 'a352a34337802663619220d0d7670d12')) v(t, h) LOOP
    p := pg_temp.folio_table_problem(t, h);
    IF p IS NOT NULL THEN problems := problems || p; END IF;
  END LOOP;
  p := pg_temp.folio_run_problem();
  IF p IS NOT NULL THEN problems := problems || p; END IF;
  IF cardinality(problems) > 0 THEN
    RAISE EXCEPTION 'migration refused: existing objects do not match migration 001: %', array_to_string(problems, '; '); END IF;
END $$;

COMMIT;
