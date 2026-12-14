-- PROPOSED ONLY - DO NOT APPLY to any operating DB without the user's explicit, separate DELETE approval and an independent re-review (DATA-05).
-- Removes the 8 legacy tables that no current FOLIO code reads or writes:
--   cash_transactions, executions, order_events, orders, signals, strategy_runs, positions, strategy_preset_market
-- It never touches any other table, row or constraint. There is NO CASCADE, no DELETE/TRUNCATE/RENAME: every table is removed
-- with its own `DROP TABLE ... RESTRICT`, children before parents, so PostgreSQL itself refuses if anything else still depends on it.
-- Run as the OWNER role of those tables (not a superuser) with the real executor, with the FOLIO app stopped:
--     psql -X -v ON_ERROR_STOP=1 -v folio_expect_manifest="cash_transactions=33:<sha256>,executions=32:<sha256>,..." -f 004_drop_legacy_paper_tables.sql
-- folio_expect_manifest is MANDATORY: for each of the 8 tables "name=<row count>:<sha256 hex>", taken from the ORIGINAL rows that the verified
-- backup holds. The hash of one table is   sha256( utf8( string_agg(t::text, E'\n' ORDER BY t::text) ) )   over `SELECT t FROM public.<name> t`
-- (empty table: the sha256 of the empty string). If any table differs in row count OR content (same count, changed rows) the file refuses.
-- Prerequisites refused when missing: DATA-02 migrations 001+002 applied exactly, the public table set is exactly the 34 preserved + 8 target
-- tables, every target exactly as defined by schema.sql (structure signature), no other object depending on them, no event triggers, the
-- only sequences owned by the targets are the 6 expected ones.
-- Single transaction (\set ON_ERROR_STOP + BEGIN/COMMIT): any failure leaves everything exactly as it was. Idempotent: when the 8 tables
-- are already gone it succeeds without changing anything; a partial state (1-7 tables) is refused.
-- Recovery after COMMIT is only possible from the protected backup (pg_restore of exactly these 8 tables; see the DATA-05 report).
-- Concurrency: serialized on the SAME transaction-scoped advisory locks as migrations 001 and 002 apply/rollback (keys 1, 2, then 4, always in
-- this order) so none of them can run at the same time; READ COMMITTED is pinned. The OIDs of the 8 targets are captured once, right after the
-- locks, and every later step (zero-table branch, locking, checks, DROP) works on those pinned OIDs: a table replaced meanwhile fails closed.
-- The 8 targets, accounts and stocks are locked ACCESS EXCLUSIVE and the other 32 preserved tables SHARE (no writer, no DDL; lock_timeout 3s), then
-- ALL 34 preserved tables are fingerprinted (row count + order-independent sha256 lanes over every column) before and after the drops and
-- must be identical.
\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL READ COMMITTED;
SET TRANSACTION ISOLATION LEVEL READ COMMITTED;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '30min';
SET LOCAL idle_in_transaction_session_timeout = '120s';
SET LOCAL search_path = pg_catalog, pg_temp;

-- Event triggers fire on DDL, including the CREATE FUNCTION / CREATE TEMP TABLE below and the DROPs: refuse BEFORE the first DDL statement
-- (this DO block is not DDL). The same check is repeated under the locks in folio_problems.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_event_trigger) THEN
    RAISE EXCEPTION 'migration refused: event triggers exist (they would run on this file''s DDL); nothing was changed'; END IF;
END $$;

\if :{?folio_expect_manifest}
\else
\set folio_expect_manifest ''
\endif
SELECT set_config('folio.expect_manifest', :'folio_expect_manifest', true);

-- Target tables in drop order: children first. The md5 is the structure signature of the table as schema.sql creates it
-- (columns, defaults, identity, constraints, indexes) computed under this file's search_path; read-only catalog metadata of the operating DB gave the same 8 values as an isolated copy.
CREATE FUNCTION pg_temp.folio_targets() RETURNS TABLE(ord int, name text, md5 text) LANGUAGE sql AS $f$
  SELECT * FROM (VALUES
    (1, 'cash_transactions',      'fd0c33ec8300492aaa69adcbba70467b'),
    (2, 'executions',             '427512db9758694b564557645a974bd8'),
    (3, 'order_events',           'fa676187fb50301e331d09476c9d3594'),
    (4, 'orders',                 '542bb7290b38a2af5f54c7328ada6e5a'),
    (5, 'signals',                '03fe6864665c104ce42b3dfb9107e770'),
    (6, 'strategy_runs',          '9e812c2ae25a99f65dd9d0350d911975'),
    (7, 'positions',              '30c626855862d9bf032c5d757bafcdf3'),
    (8, 'strategy_preset_market', '93f3bacf6dbc10c1e104974bdbd3296a')) v(ord, name, md5)
$f$;

CREATE FUNCTION pg_temp.folio_present() RETURNS text[] LANGUAGE sql AS $f$
  SELECT coalesce(array_agg(name ORDER BY ord), '{}'::text[]) FROM pg_temp.folio_targets()
  WHERE to_regclass('public.' || quote_ident(name)) IS NOT NULL
$f$;

-- Same advisory locks as 001 and 002 apply/rollback, taken in the fixed order 1, 2, 4 (never reversed anywhere); fails closed unless READ COMMITTED.
CREATE FUNCTION pg_temp.folio_serialize() RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'migration refused: transaction isolation is %, READ COMMITTED is required (do not wrap this file in another transaction)', current_setting('transaction_isolation'); END IF;
  PERFORM pg_advisory_xact_lock(1145132097, 1);   -- class 0x44415441 'DATA'; object 1 = migration 001 apply and rollback
  PERFORM pg_advisory_xact_lock(1145132097, 2);   -- object 2 = migration 002 apply and rollback
  PERFORM pg_advisory_xact_lock(1145132097, 4);   -- object 4 = migration 004 (legacy table removal)
END $f$;

-- The 34 preserved tables (current feature, live, account, auth and DATA-02 data). Together with the 8 targets they are the whole public schema.
CREATE FUNCTION pg_temp.folio_protected() RETURNS text[] LANGUAGE sql AS $f$
  SELECT ARRAY['accounts','stocks','admin_users','application_owner','auth_sessions','broker_accounts','favorite_stocks','live_asset_history',
    'live_order_events','live_orders','live_strategies','live_strategy_symbols','long_term_analyses','long_term_recommendations',
    'long_term_watch_exclusions','long_term_watch_notes','long_term_watchlist','paper_account_state','risk_daily_snapshots','risk_settings',
    'user_broker_connections','user_paper_preferences','ml_collection_runs','ml_data_quality_reports','ml_macro_observations',
    'ml_market_indicator_candles','ml_raw_candles','ml_strategy_candidates','ml_strategy_decisions',
    'market_sessions','instrument_facts','ml_universe_members','ml_quote_snapshots','ml_collection_tasks']
$f$;

-- Manifest hash of one ORIGINAL target table: '<rows>:<sha256 hex>' (the format of folio_expect_manifest).
CREATE FUNCTION pg_temp.folio_hash8(tbl oid) RETURNS text LANGUAGE plpgsql AS $f$
DECLARE r text;
BEGIN
  EXECUTE format('SELECT count(*)::text || '':'' || encode(sha256(convert_to(coalesce(string_agg(x::text, E''\n'' ORDER BY x::text), ''''), ''UTF8'')), ''hex'') FROM %s x', tbl::regclass) INTO r;
  RETURN r;
END $f$;

-- Streaming, order-independent fingerprint of one preserved table over EVERY column: '<rows>:<sum lane 1>:<sum lane 2>' where the lanes are
-- the two 64-bit halves of sha256(row text). Row text covers all columns, so a changed value, an added/removed row or column shows up.
CREATE FUNCTION pg_temp.folio_fp_table(tbl oid) RETURNS text LANGUAGE plpgsql AS $f$
DECLARE r text;
BEGIN
  EXECUTE format('SELECT count(*)::text || '':'' || coalesce(sum((''x'' || encode(substring(h from 1 for 8), ''hex''))::bit(64)::bigint::numeric), 0)::text || '':'' ||
                  coalesce(sum((''x'' || encode(substring(h from 9 for 8), ''hex''))::bit(64)::bigint::numeric), 0)::text
                  FROM (SELECT sha256(convert_to(x::text, ''UTF8'')) AS h FROM %s x) q', tbl::regclass) INTO r;
  RETURN r;
END $f$;

CREATE FUNCTION pg_temp.folio_fp_all() RETURNS jsonb LANGUAGE plpgsql AS $f$
DECLARE o jsonb := '{}'::jsonb; t text;
BEGIN
  FOREACH t IN ARRAY pg_temp.folio_protected() LOOP
    o := o || jsonb_build_object(t, pg_temp.folio_fp_table(to_regclass('public.' || quote_ident(t))::oid));
  END LOOP;
  RETURN o;
END $f$;

-- Prerequisite: exactly the 34-table target state after DATA-02 migrations 001 and 002 (no other table in public, nothing missing).
CREATE FUNCTION pg_temp.folio_prerequisites() RETURNS void LANGUAGE plpgsql AS $f$
DECLARE have text[]; want text[]; cols text; k text; d text; w text;
BEGIN
  SELECT array_agg(c.relname::text ORDER BY c.relname) INTO have FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r','p','f');
  SELECT array_agg(x ORDER BY x) INTO want FROM unnest(pg_temp.folio_protected() || ARRAY(SELECT name FROM folio_pin WHERE oid IS NOT NULL)) x;
  IF have IS DISTINCT FROM want THEN RAISE EXCEPTION 'migration refused: the public tables are not exactly the 34 preserved tables plus the legacy tables still present (have %, expected %)', have, want; END IF;
  -- 001: the four ml_collection_runs columns
  SELECT coalesce(string_agg(a.attname || ':' || format_type(a.atttypid, a.atttypmod) || ':' || a.attnotnull::text, ',' ORDER BY a.attname), '') INTO cols
    FROM pg_attribute a WHERE a.attrelid = 'public.ml_collection_runs'::regclass AND a.attnum > 0 AND NOT a.attisdropped
      AND a.attname IN ('params','price_adjustment','provider_ref','trade_date');
  IF cols <> 'params:jsonb:false,price_adjustment:text:false,provider_ref:text:false,trade_date:date:false' THEN
    RAISE EXCEPTION 'migration refused: migration 001 columns of ml_collection_runs are not exactly applied (%)', cols; END IF;
  -- 001: the price_adjustment CHECK exactly as migration 001 defines it (present and validated)
  SELECT pg_get_constraintdef(oid) INTO d FROM pg_constraint
    WHERE conrelid = 'public.ml_collection_runs'::regclass AND conname = 'ml_collection_runs_price_adjustment_check' AND convalidated AND contype = 'c';
  IF d IS DISTINCT FROM 'CHECK (((price_adjustment IS NULL) OR (price_adjustment = ANY (ARRAY[''ADJUSTED''::text, ''UNADJUSTED''::text, ''UNKNOWN''::text]))))' THEN
    RAISE EXCEPTION 'migration refused: ml_collection_runs price_adjustment CHECK differs from migration 001 (%)', coalesce(d, 'missing or not validated'); END IF;
  -- 002: the four ml_strategy_candidates columns and their CHECK constraints, exactly as migration 002 defines them
  SELECT coalesce(string_agg(a.attname || ':' || format_type(a.atttypid, a.atttypmod) || ':' || a.attnotnull::text || ':' ||
           coalesce(pg_get_expr(df.adbin, df.adrelid), '') || ':' || a.attidentity::text || a.attgenerated::text || ':' || a.attcollation::text, ',' ORDER BY a.attname), '')
    INTO cols
    FROM pg_attribute a LEFT JOIN pg_attrdef df ON df.adrelid = a.attrelid AND df.adnum = a.attnum
    WHERE a.attrelid = 'public.ml_strategy_candidates'::regclass AND a.attnum > 0 AND NOT a.attisdropped
      AND a.attname IN ('horizon_style','decision_class','exclusion_code','pre_state');
  IF cols <> 'decision_class:text:false:::100,exclusion_code:text:false:::100,horizon_style:text:false:::100,pre_state:jsonb:false:::0' THEN
    RAISE EXCEPTION 'migration refused: migration 002 columns are not exactly applied (%)', cols; END IF;
  FOR k, w IN SELECT * FROM (VALUES
    ('ml_strategy_candidates_horizon_style_check', 'CHECK (((horizon_style IS NULL) OR (horizon_style = ANY (ARRAY[''SCALP''::text, ''SWING''::text]))))'),
    ('ml_strategy_candidates_decision_class_check', 'CHECK (((decision_class IS NULL) OR (decision_class = ANY (ARRAY[''ENTER''::text, ''WATCH''::text, ''EXCLUDE''::text]))))'),
    ('ml_strategy_candidates_exclusion_code_check', 'CHECK (((exclusion_code IS NULL) OR ((NOT (decision_class IS DISTINCT FROM ''EXCLUDE''::text)) AND (exclusion_code <> ''''::text))))'),
    ('ml_strategy_candidates_pre_state_check', 'CHECK (((pre_state IS NULL) OR (jsonb_typeof(pre_state) = ''object''::text)))')) v(k, w) LOOP
    SELECT pg_get_constraintdef(oid) INTO d FROM pg_constraint
      WHERE conrelid = 'public.ml_strategy_candidates'::regclass AND conname = k AND convalidated AND contype = 'c';
    IF d IS DISTINCT FROM w THEN RAISE EXCEPTION 'migration refused: constraint % differs from migration 002 (%)', k, coalesce(d, 'missing or not validated'); END IF;
  END LOOP;
END $f$;

-- NULL when every precondition holds; otherwise the first problems found. Called only after the locks are held, on the PINNED oids (folio_pin).
CREATE FUNCTION pg_temp.folio_problems() RETURNS text LANGUAGE plpgsql AS $f$
DECLARE r pg_class%ROWTYPE; t record; sig text; problems text[] := '{}'; oids oid[]; want jsonb := '{}'::jsonb; kv text; got text; seqs text[];
        expected_seqs text[] := ARRAY['cash_transactions_id_seq','executions_id_seq','order_events_id_seq','orders_id_seq','signals_id_seq','strategy_runs_id_seq'];
BEGIN
  SELECT array_agg(p.oid) INTO oids FROM pg_temp.folio_pin p;
  FOR t IN SELECT * FROM pg_temp.folio_targets() ORDER BY ord LOOP
    SELECT * INTO r FROM pg_class WHERE oid = (SELECT p.oid FROM pg_temp.folio_pin p WHERE p.name = t.name);
    IF NOT FOUND THEN problems := problems || (t.name || ': missing'); CONTINUE; END IF;
    IF r.relkind <> 'r' OR r.relpersistence <> 'p' OR r.relispartition THEN problems := problems || (t.name || ': not a plain permanent table'); END IF;
    IF pg_get_userbyid(r.relowner) <> current_user THEN problems := problems || (t.name || ': owner is ' || pg_get_userbyid(r.relowner) || ', not ' || current_user); END IF;
    IF r.relacl IS NOT NULL AND r.relacl::text <> acldefault('r', r.relowner)::text THEN problems := problems || (t.name || ': has explicit privileges (ACL)'); END IF;
    IF EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = r.oid AND attacl IS NOT NULL) THEN problems := problems || (t.name || ': has column privileges'); END IF;
    IF r.reloptions IS NOT NULL THEN problems := problems || (t.name || ': has storage options'); END IF;
    IF r.relrowsecurity OR r.relforcerowsecurity OR EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = r.oid) THEN problems := problems || (t.name || ': row level security is configured'); END IF;
    IF r.relhasrules OR EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = r.oid AND NOT tgisinternal) THEN problems := problems || (t.name || ': has rules or triggers'); END IF;
    IF EXISTS (SELECT 1 FROM pg_inherits WHERE inhrelid = r.oid OR inhparent = r.oid) THEN problems := problems || (t.name || ': takes part in inheritance'); END IF;
    IF EXISTS (SELECT 1 FROM pg_statistic_ext WHERE stxrelid = r.oid) THEN problems := problems || (t.name || ': has extended statistics'); END IF;
    IF EXISTS (SELECT 1 FROM pg_publication_rel WHERE prrelid = r.oid) THEN problems := problems || (t.name || ': is part of a publication'); END IF;
    SELECT md5((SELECT coalesce(string_agg(a.attname || ':' || format_type(a.atttypid, a.atttypmod) || ':' || a.attnotnull::text || ':' ||
                      coalesce(pg_get_expr(d.adbin, d.adrelid), '') || ':' || a.attidentity::text || a.attgenerated::text, ',' ORDER BY a.attnum), '')
                FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
                WHERE a.attrelid = r.oid AND a.attnum > 0 AND NOT a.attisdropped)
          || '|' || (SELECT coalesce(string_agg(c.conname || ':' || c.contype::text || ':' || c.convalidated::text || ':' || pg_get_constraintdef(c.oid), ';' ORDER BY c.conname), '')
                FROM pg_constraint c WHERE c.conrelid = r.oid AND c.contype <> 'n')
          || '|' || (SELECT coalesce(string_agg(pg_get_indexdef(i.indexrelid), ';' ORDER BY i.indexrelid::regclass::text), '')
                FROM pg_index i WHERE i.indrelid = r.oid)) INTO sig;
    IF sig <> t.md5 THEN problems := problems || (t.name || ': definition differs from schema.sql (signature ' || sig || ')'); END IF;
  END LOOP;
  -- Nothing outside the 8 tables may reference them (foreign keys), and they may only reference each other, accounts and stocks.
  FOR t IN SELECT conrelid::regclass::text AS child, confrelid::regclass::text AS parent, conname FROM pg_constraint
           WHERE contype = 'f' AND confrelid = ANY (oids) AND NOT (conrelid = ANY (oids)) LOOP
    problems := problems || ('foreign key ' || t.conname || ' on ' || t.child || ' references ' || t.parent); END LOOP;
  FOR t IN SELECT conrelid::regclass::text AS child, confrelid::regclass::text AS parent, conname FROM pg_constraint
           WHERE contype = 'f' AND conrelid = ANY (oids) AND NOT (confrelid = ANY (oids))
             AND confrelid NOT IN (to_regclass('public.accounts'), to_regclass('public.stocks')) LOOP
    problems := problems || ('foreign key ' || t.conname || ' on ' || t.child || ' references unexpected table ' || t.parent); END LOOP;
  -- Anything else that would block or be dropped by a RESTRICT drop is refused up front with a readable reason.
  IF EXISTS (SELECT 1 FROM pg_depend d JOIN pg_rewrite w ON d.classid = 'pg_rewrite'::regclass AND d.objid = w.oid
             WHERE d.refclassid = 'pg_class'::regclass AND d.refobjid = ANY (oids) AND NOT (w.ev_class = ANY (oids))) THEN
    problems := problems || ('a view or rule depends on a target table')::text; END IF;
  IF EXISTS (SELECT 1 FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('v','m')) THEN
    problems := problems || ('public contains views/materialized views (not expected)')::text; END IF;
  IF EXISTS (SELECT 1 FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace) THEN
    problems := problems || ('public contains functions/procedures (not expected; a function could reference the target tables)')::text; END IF;
  IF EXISTS (SELECT 1 FROM pg_trigger WHERE NOT tgisinternal AND tgrelid IN (to_regclass('public.accounts'), to_regclass('public.stocks'))) THEN
    problems := problems || ('accounts/stocks have user triggers')::text; END IF;
  -- Event triggers can run arbitrary code on DROP: none may exist.
  IF EXISTS (SELECT 1 FROM pg_event_trigger) THEN problems := problems || ('event triggers exist')::text; END IF;
  -- Sequences: the only ones owned by (or internally depending on) a target are the 6 expected serial/identity sequences, and nothing outside the targets uses them.
  SELECT array_agg(s.relname::text ORDER BY s.relname) INTO seqs
    FROM pg_depend d JOIN pg_class s ON s.oid = d.objid AND d.classid = 'pg_class'::regclass AND s.relkind = 'S'
    WHERE d.refclassid = 'pg_class'::regclass AND d.refobjid = ANY (oids) AND d.deptype IN ('a','i');
  IF seqs IS DISTINCT FROM expected_seqs THEN
    problems := problems || ('owned sequences of the targets are ' || coalesce(array_to_string(seqs, ','), 'none') || ', expected exactly ' || array_to_string(expected_seqs, ','))::text; END IF;
  IF EXISTS (SELECT 1 FROM pg_depend d JOIN pg_class s ON s.oid = d.refobjid AND d.refclassid = 'pg_class'::regclass AND s.relkind = 'S' AND s.relname = ANY (expected_seqs)
             JOIN pg_attrdef ad ON d.classid = 'pg_attrdef'::regclass AND ad.oid = d.objid
             WHERE NOT (ad.adrelid = ANY (oids))) THEN
    problems := problems || ('a column default outside the targets uses a legacy sequence')::text; END IF;
  -- Row contents must equal the verified backup manifest ('table=rows:sha256,...' for all 8 tables): same count AND same content.
  IF coalesce(current_setting('folio.expect_manifest', true), '') = '' THEN
    problems := problems || ('folio_expect_manifest is missing (psql -v folio_expect_manifest="table=rows:sha256,...")')::text;
  ELSE
    FOREACH kv IN ARRAY string_to_array(current_setting('folio.expect_manifest'), ',') LOOP
      IF kv !~ '^[a-z_]+=[0-9]+:[0-9a-f]{64}$' THEN problems := problems || ('folio_expect_manifest: malformed entry ' || quote_literal(left(kv, 60))); CONTINUE; END IF;
      IF want ? split_part(kv, '=', 1) THEN problems := problems || ('folio_expect_manifest: duplicate entry ' || split_part(kv, '=', 1)); CONTINUE; END IF;
      want := want || jsonb_build_object(split_part(kv, '=', 1), split_part(kv, '=', 2));
    END LOOP;
    IF (SELECT array_agg(key ORDER BY key) FROM jsonb_object_keys(want) key) IS DISTINCT FROM (SELECT array_agg(name ORDER BY name) FROM pg_temp.folio_targets()) THEN
      problems := problems || ('folio_expect_manifest must list exactly the 8 target tables')::text;
    ELSE
      FOR t IN SELECT p.name, p.oid FROM pg_temp.folio_pin p ORDER BY p.ord LOOP
        got := pg_temp.folio_hash8(t.oid);
        IF got <> (want ->> t.name) THEN
          problems := problems || (t.name || ': rows/sha256 are ' || got || ', the verified backup manifest has ' || (want ->> t.name) || ' (data changed since the backup was verified)'); END IF;
      END LOOP;
    END IF;
  END IF;
  IF cardinality(problems) > 0 THEN RETURN array_to_string(problems, '; '); END IF;
  RETURN NULL;
END $f$;

SELECT pg_temp.folio_serialize();

-- Pin: the OIDs of the 8 targets are captured ONCE, after the advisory locks and before anything else (NULL oid = table absent). From the
-- zero-table (already removed) branch down to the DROPs every step uses these OIDs, never the names again.
CREATE TEMP TABLE folio_pin ON COMMIT DROP AS
  SELECT ord, name, to_regclass('public.' || quote_ident(name))::oid AS oid FROM pg_temp.folio_targets();
CREATE TEMP TABLE folio_mode ON COMMIT DROP AS
  SELECT count(oid)::int AS n_present FROM folio_pin;

-- Ownership of the referenced tables and of the executing role; the whole-or-nothing rule for the 8 targets.
DO $$
DECLARE o text; n int := (SELECT n_present FROM folio_mode);
BEGIN
  FOREACH o IN ARRAY ARRAY['accounts','stocks'] LOOP
    IF to_regclass('public.' || o) IS NULL THEN RAISE EXCEPTION 'migration refused: public.% does not exist', o; END IF;
    IF pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid = to_regclass('public.' || o))) <> current_user THEN
      RAISE EXCEPTION 'migration refused: run as the owner of public.% (current user %)', o, current_user; END IF;
  END LOOP;
  IF n NOT IN (0, 8) THEN
    RAISE EXCEPTION 'migration refused: partial state, only % of the 8 legacy tables exist (%); resolve manually', n,
      (SELECT array_agg(name ORDER BY ord) FROM folio_pin WHERE oid IS NOT NULL); END IF;
END $$;

-- Locks: targets children first (ACCESS EXCLUSIVE), accounts/stocks (ACCESS EXCLUSIVE, the targets' parents), every other preserved table
-- SHARE (no writer, no DDL, readers continue). Targets are locked by the pinned OID; afterwards the names must still resolve to the same OIDs
-- and the set of public tables must be unchanged - any difference fails closed. A table dropped meanwhile makes LOCK fail.
DO $$
DECLARE t record; p text; again oid[]; pinned oid[]; tabs_before text[]; tabs_after text[];
BEGIN
  SELECT array_agg(c.relname::text ORDER BY c.relname) INTO tabs_before FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r','p','f');
  FOR t IN SELECT oid FROM folio_pin WHERE oid IS NOT NULL ORDER BY ord LOOP
    EXECUTE format('LOCK TABLE %s IN ACCESS EXCLUSIVE MODE', t.oid::regclass); END LOOP;
  LOCK TABLE public.accounts, public.stocks IN ACCESS EXCLUSIVE MODE;
  FOREACH p IN ARRAY pg_temp.folio_protected() LOOP
    IF p NOT IN ('accounts','stocks') AND to_regclass('public.' || quote_ident(p)) IS NOT NULL THEN
      EXECUTE format('LOCK TABLE public.%I IN SHARE MODE', p); END IF;
  END LOOP;
  SELECT array_agg(coalesce(to_regclass('public.' || quote_ident(name))::oid, 0::oid) ORDER BY ord) INTO again FROM folio_pin;
  SELECT array_agg(coalesce(oid, 0::oid) ORDER BY ord) INTO pinned FROM folio_pin;
  IF again IS DISTINCT FROM pinned THEN RAISE EXCEPTION 'migration refused: the legacy tables changed while locking (pinned % -> now %)', pinned, again; END IF;
  SELECT array_agg(c.relname::text ORDER BY c.relname) INTO tabs_after FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r','p','f');
  IF tabs_after IS DISTINCT FROM tabs_before THEN RAISE EXCEPTION 'migration refused: the set of public tables changed while locking'; END IF;
END $$;

-- Preconditions under the locks: exact prerequisites first, then the checks of the targets, manifest, sequences and event triggers.
DO $$
DECLARE p text; n int := (SELECT n_present FROM folio_mode);
BEGIN
  PERFORM pg_temp.folio_prerequisites();   -- also exact when nothing is left to remove: the 34 preserved tables, nothing else
  IF n = 0 THEN
    IF EXISTS (SELECT 1 FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'S'
               AND relname IN ('cash_transactions_id_seq','executions_id_seq','order_events_id_seq','orders_id_seq','signals_id_seq','strategy_runs_id_seq')) THEN
      RAISE EXCEPTION 'migration refused: a legacy sequence exists although the legacy tables are gone'; END IF;
    RAISE NOTICE 'DATA-05: the 8 legacy tables are already removed; nothing to do';
    RETURN;
  END IF;
  p := pg_temp.folio_problems();
  IF p IS NOT NULL THEN RAISE EXCEPTION 'migration refused: %', p; END IF;
END $$;

-- Evidence taken under the locks, compared after the drops: the table set, the sequence set and the fingerprint of ALL 34 preserved tables.
CREATE TEMP TABLE folio_before ON COMMIT DROP AS
  SELECT (SELECT array_agg(tablename::text ORDER BY tablename) FROM pg_tables WHERE schemaname = 'public') AS tables,
         (SELECT array_agg(relname::text ORDER BY relname) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'S') AS sequences,
         pg_temp.folio_fp_all() AS fp,
         (SELECT n_present FROM folio_mode) AS n_present;

-- The removal itself: explicit targets, explicit order, RESTRICT (no CASCADE), by the pinned OID (re-checked against the name right before each drop).
SELECT CASE WHEN n_present = 8 THEN 'removing 8 legacy tables' ELSE 'nothing to remove' END AS action FROM folio_before;
DO $$
DECLARE t record;
BEGIN
  IF (SELECT n_present FROM folio_before) <> 8 THEN RETURN; END IF;
  FOR t IN SELECT ord, name, oid FROM folio_pin ORDER BY ord LOOP
    IF to_regclass('public.' || quote_ident(t.name))::oid IS DISTINCT FROM t.oid THEN
      RAISE EXCEPTION 'migration refused: % is no longer the table that was locked (pinned oid %)', t.name, t.oid; END IF;
    EXECUTE format('DROP TABLE %s RESTRICT', t.oid::regclass);
  END LOOP;
END $$;

-- Post-conditions: exactly the 8 tables (and their owned sequences) are gone; every one of the 34 preserved tables is identical to what it was.
DO $$
DECLARE b folio_before%ROWTYPE; after text[]; expected text[]; seq_after text[]; seq_expected text[]; fp_after jsonb;
BEGIN
  SELECT * INTO b FROM folio_before;
  IF cardinality(pg_temp.folio_present()) <> 0 THEN RAISE EXCEPTION 'post-check failed: legacy tables still exist'; END IF;
  SELECT array_agg(tablename::text ORDER BY tablename) INTO after FROM pg_tables WHERE schemaname = 'public';
  SELECT array_agg(x ORDER BY x) INTO expected FROM unnest(b.tables) x WHERE x NOT IN (SELECT name FROM pg_temp.folio_targets());
  IF b.n_present = 8 AND after IS DISTINCT FROM expected THEN RAISE EXCEPTION 'post-check failed: table set is % (expected %)', after, expected; END IF;
  IF b.n_present = 0 AND after IS DISTINCT FROM b.tables THEN RAISE EXCEPTION 'post-check failed: a no-op run changed the table set'; END IF;
  SELECT array_agg(relname::text ORDER BY relname) INTO seq_after FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'S';
  SELECT array_agg(x ORDER BY x) INTO seq_expected FROM unnest(b.sequences) x
    WHERE NOT (b.n_present = 8 AND x IN ('cash_transactions_id_seq','executions_id_seq','order_events_id_seq','orders_id_seq','signals_id_seq','strategy_runs_id_seq'));
  IF seq_after IS DISTINCT FROM seq_expected THEN RAISE EXCEPTION 'post-check failed: sequence set is % (expected %)', seq_after, seq_expected; END IF;
  fp_after := pg_temp.folio_fp_all();
  IF fp_after IS DISTINCT FROM b.fp THEN
    RAISE EXCEPTION 'post-check failed: a preserved table changed (%)', (SELECT string_agg(k, ',') FROM jsonb_object_keys(b.fp) k WHERE b.fp -> k IS DISTINCT FROM fp_after -> k); END IF;
END $$;

COMMIT;
