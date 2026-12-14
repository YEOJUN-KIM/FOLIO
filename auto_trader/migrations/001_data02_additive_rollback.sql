-- Rollback of 001 (fixed schema public). Never discards data: it refuses when any target holds a row,
-- when RLS could hide rows, when the installation is partial, or when any object differs from migration 001.
-- All targets are ACCESS EXCLUSIVE locked FIRST, in the same transaction as the checks and the DROPs, so no
-- writer can slip a row in between the check and the DROP (a writer either commits before the lock, making the
-- rollback refuse, or waits and then finds the table gone). lock_timeout makes a busy table fail closed.
-- Run as the owner role of public.ml_collection_runs:
--     psql -X -v ON_ERROR_STOP=1 -f 001_data02_additive_rollback.sql
-- On the operating DB this needs explicit approval like any DDL.
-- Concurrency: 001 apply and rollback serialize on ONE transaction-scoped advisory lock, READ COMMITTED is pinned (a stricter default would freeze
-- the snapshot before the lock wait) and the file refuses otherwise; targets are discovered, locked and re-discovered only after that; also refuses expression/partial indexes, extra CHECKs, statistics, column privileges or other objects that DROP would silently remove.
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
DECLARE r pg_class%ROWTYPE; sig text; dep text;
BEGIN
  SELECT * INTO r FROM pg_class WHERE oid = to_regclass('public.' || quote_ident(p_name));
  IF NOT FOUND THEN RETURN p_name || ': missing'; END IF;
  IF r.relkind <> 'r' OR r.relpersistence <> 'p' OR r.relispartition THEN RETURN p_name || ': not a plain permanent table'; END IF;
  IF pg_get_userbyid(r.relowner) <> current_user THEN RETURN p_name || ': owner is ' || pg_get_userbyid(r.relowner) || ', not ' || current_user; END IF;
  IF r.relacl IS NOT NULL AND r.relacl::text <> acldefault('r', r.relowner)::text THEN RETURN p_name || ': has explicit privileges (ACL) ' || r.relacl::text; END IF;
  IF r.reloptions IS NOT NULL THEN RETURN p_name || ': has storage options'; END IF;
  IF r.relrowsecurity OR r.relforcerowsecurity OR EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = r.oid) THEN
    RETURN p_name || ': row level security is configured (rows could be hidden)'; END IF;
  IF EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = r.oid AND attnum > 0 AND NOT attisdropped AND attacl IS NOT NULL) THEN
    RETURN p_name || ': has column privileges (ACL) that removing the table would silently discard'; END IF;
  SELECT string_agg(pg_describe_object(d.classid, d.objid, d.objsubid), ', ') INTO dep FROM pg_depend d
    WHERE d.refclassid = 'pg_class'::regclass AND d.refobjid = r.oid
      AND NOT (d.classid = 'pg_type'::regclass AND d.deptype = 'i')
      AND NOT (d.classid = 'pg_attrdef'::regclass)
      AND NOT (d.classid = 'pg_class'::regclass AND EXISTS (SELECT 1 FROM pg_class c WHERE c.oid = d.objid AND c.relkind IN ('i','t')))
      AND NOT (d.classid = 'pg_constraint'::regclass AND EXISTS (SELECT 1 FROM pg_constraint c WHERE c.oid = d.objid AND c.conrelid = r.oid));
  IF dep IS NOT NULL THEN RETURN p_name || ': has dependent objects beyond its own columns/constraints/indexes (' || dep || ')'; END IF;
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
DECLARE def text; dep text;
BEGIN
  IF pg_temp.folio_run_columns() <> 'params:jsonb:false:::0,price_adjustment:text:false:::100,provider_ref:text:false:::100,trade_date:date:false:::0' THEN
    RETURN 'ml_collection_runs: provenance columns differ from migration 001 (' || pg_temp.folio_run_columns() || ')'; END IF;
  SELECT pg_get_constraintdef(oid) INTO def FROM pg_constraint WHERE conrelid = 'public.ml_collection_runs'::regclass
    AND conname = 'ml_collection_runs_price_adjustment_check' AND convalidated;
  IF def IS DISTINCT FROM 'CHECK (((price_adjustment IS NULL) OR (price_adjustment = ANY (ARRAY[''ADJUSTED''::text, ''UNADJUSTED''::text, ''UNKNOWN''::text]))))' THEN
    RETURN 'ml_collection_runs: price_adjustment CHECK differs from migration 001 (' || coalesce(def, 'missing') || ')'; END IF;
  IF EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'public.ml_collection_runs'::regclass AND NOT attisdropped AND attacl IS NOT NULL
             AND attname IN ('params','price_adjustment','provider_ref','trade_date')) THEN
    RETURN 'ml_collection_runs: a provenance column has column privileges (ACL) that removing the column would silently discard'; END IF;
  -- Anything but the one expected CHECK that depends on a provenance column (expression or partial index, extra CHECK,
  -- extended statistics, trigger column list, view, publication column list ...) would be dropped or broken by a rollback.
  SELECT string_agg(pg_describe_object(d.classid, d.objid, d.objsubid), ', ') INTO dep
    FROM pg_depend d JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
    WHERE d.refclassid = 'pg_class'::regclass AND d.refobjid = 'public.ml_collection_runs'::regclass AND NOT a.attisdropped
      AND a.attname IN ('params','price_adjustment','provider_ref','trade_date')
      AND NOT (d.classid = 'pg_constraint'::regclass AND d.objid IN (SELECT oid FROM pg_constraint
               WHERE conrelid = 'public.ml_collection_runs'::regclass AND conname = 'ml_collection_runs_price_adjustment_check'));
  IF dep IS NOT NULL THEN RETURN 'ml_collection_runs: objects depend on a provenance column (' || dep || ')'; END IF;
  RETURN NULL;
END $f$;

SELECT pg_temp.folio_serialize();
SELECT pg_temp.folio_lock_all();
DO $$
DECLARE t text; h text; p text; problems text[] := '{}'; n boolean; state text;
BEGIN
  state := pg_temp.folio_state();            -- raises on a partial install
  IF state = 'none' THEN RAISE NOTICE 'nothing to roll back: migration 001 is not installed'; RETURN; END IF;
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
  IF EXISTS (SELECT 1 FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey::int2[])
             WHERE i.indrelid = 'public.ml_collection_runs'::regclass AND a.attname IN ('params','price_adjustment','provider_ref','trade_date')) THEN
    problems := problems || 'ml_collection_runs: an index uses a provenance column'::text; END IF;
  IF cardinality(problems) > 0 THEN
    RAISE EXCEPTION 'rollback refused: existing objects do not match migration 001: %', array_to_string(problems, '; '); END IF;
  -- All targets are locked and verified (no RLS, so counts are real): only now look at the data.
  FOREACH t IN ARRAY ARRAY['market_sessions','instrument_facts','ml_universe_members','ml_quote_snapshots','ml_collection_tasks'] LOOP
    EXECUTE format('SELECT EXISTS (SELECT 1 FROM public.%I)', t) INTO n;
    IF n THEN RAISE EXCEPTION 'rollback refused: % holds rows', t; END IF;
  END LOOP;
  IF EXISTS (SELECT 1 FROM public.ml_collection_runs WHERE params IS NOT NULL OR price_adjustment IS NOT NULL OR provider_ref IS NOT NULL OR trade_date IS NOT NULL) THEN
    RAISE EXCEPTION 'rollback refused: ml_collection_runs provenance columns hold data'; END IF;
  DROP TABLE public.ml_collection_tasks;
  DROP TABLE public.ml_quote_snapshots;
  DROP TABLE public.ml_universe_members;
  DROP TABLE public.instrument_facts;
  DROP TABLE public.market_sessions;
  ALTER TABLE public.ml_collection_runs DROP COLUMN trade_date;
  ALTER TABLE public.ml_collection_runs DROP COLUMN provider_ref;
  ALTER TABLE public.ml_collection_runs DROP COLUMN price_adjustment;   -- also drops its CHECK
  ALTER TABLE public.ml_collection_runs DROP COLUMN params;
END $$;

COMMIT;
