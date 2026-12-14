-- DATA-02 migration 002: v1-compatible extension of public.ml_strategy_candidates (fixed schema). NOT applied automatically.
-- Adds four nullable columns (metadata-only, no table rewrite) and four CHECKs that apply only to them. The existing
-- CHECK (contract_version = 'v1'), NOT NULL MA columns and all existing rows are untouched, so every v1 reader/writer
-- keeps working. Run as the OWNER role of the table with the real executor:
--     psql -X -v ON_ERROR_STOP=1 -f 002_candidates_v1_extension.sql
-- Self-contained single transaction (\set ON_ERROR_STOP + BEGIN/COMMIT). Idempotent: a re-run only succeeds if the
-- existing columns/constraints match exactly; a partial or different installation is refused.
-- Locking: ACCESS EXCLUSIVE is taken first (lock_timeout 3s) and held to COMMIT while the CHECKs scan the table;
-- tables above folio_max_scan_rows (default 500000) are refused instead of blocking writers for long.
-- Concurrency: 002 apply and rollback serialize on ONE transaction-scoped advisory lock, READ COMMITTED is pinned (a stricter default would freeze
-- the snapshot before the lock wait) and the file refuses otherwise; the table is locked and inspected only after that.
\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL READ COMMITTED;
-- Pin READ COMMITTED even if the role/database/session default is REPEATABLE READ or SERIALIZABLE (those would freeze the
-- snapshot BEFORE the lock wait, so a row committed while we waited would stay invisible to the checks). With psql -1 the
-- BEGIN above is a harmless no-op warning and this statement still applies because no query has run yet.
SET TRANSACTION ISOLATION LEVEL READ COMMITTED;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '120s';
SET LOCAL search_path = pg_catalog, pg_temp;

-- Serializes migration 002 apply and rollback on ONE transaction-scoped advisory lock (same key in both files) and fails closed unless READ COMMITTED
-- is really in effect. Everything below (target discovery, locks, state and data checks) therefore happens AFTER this
-- point, with a fresh snapshot per statement, never from a view of the catalog or the data taken before the wait.
CREATE FUNCTION pg_temp.folio_serialize() RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
  IF current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'migration refused: transaction isolation is %, READ COMMITTED is required (do not wrap this file in another transaction)', current_setting('transaction_isolation'); END IF;
  PERFORM pg_advisory_xact_lock(1145132097, 2);   -- class 0x44415441 'DATA'; object 2 = migration 002 apply and rollback
END $f$;

-- Installation state of 002 ('none' / 'full'; raises on a partial install) plus prerequisite checks.
CREATE FUNCTION pg_temp.folio_state() RETURNS text LANGUAGE plpgsql AS $f$
DECLARE cols int; cons int; c pg_class%ROWTYPE;
BEGIN
  SELECT * INTO c FROM pg_class WHERE oid = to_regclass('public.ml_strategy_candidates');
  IF NOT FOUND THEN RAISE EXCEPTION 'migration refused: public.ml_strategy_candidates does not exist'; END IF;
  IF pg_get_userbyid(c.relowner) <> current_user THEN
    RAISE EXCEPTION 'migration refused: run as the owner of public.ml_strategy_candidates (owner %, current user %)', pg_get_userbyid(c.relowner), current_user; END IF;
  IF c.relkind <> 'r' OR c.relrowsecurity OR c.relforcerowsecurity OR EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = c.oid)
     OR EXISTS (SELECT 1 FROM pg_inherits WHERE inhrelid = c.oid OR inhparent = c.oid) THEN
    RAISE EXCEPTION 'migration refused: public.ml_strategy_candidates is not a plain table or has row level security / inheritance (rows could be hidden)'; END IF;
  SELECT count(*) INTO cols FROM pg_attribute WHERE attrelid = c.oid AND NOT attisdropped
    AND attname IN ('horizon_style','decision_class','exclusion_code','pre_state');
  SELECT count(*) INTO cons FROM pg_constraint WHERE conrelid = c.oid
    AND conname IN ('ml_strategy_candidates_horizon_style_check','ml_strategy_candidates_decision_class_check',
                    'ml_strategy_candidates_exclusion_code_check','ml_strategy_candidates_pre_state_check');
  IF cols = 0 AND cons = 0 THEN RETURN 'none'; END IF;
  IF cols = 4 AND cons = 4 THEN RETURN 'full'; END IF;
  RAISE EXCEPTION 'migration refused: partial installation (% of 4 columns, % of 4 constraints present); resolve manually', cols, cons;
END $f$;

-- NULL when the four columns and their CHECKs are exactly what migration 002 defines.
CREATE FUNCTION pg_temp.folio_problem() RETURNS text LANGUAGE plpgsql AS $f$
DECLARE cols text; k text; d text; want text; problems text[] := '{}';
BEGIN
  SELECT coalesce(string_agg(a.attname || ':' || format_type(a.atttypid, a.atttypmod) || ':' || a.attnotnull::text || ':' ||
           coalesce(pg_get_expr(df.adbin, df.adrelid), '') || ':' || a.attidentity::text || a.attgenerated::text || ':' || a.attcollation::text, ',' ORDER BY a.attname), '')
    INTO cols
    FROM pg_attribute a LEFT JOIN pg_attrdef df ON df.adrelid = a.attrelid AND df.adnum = a.attnum
    WHERE a.attrelid = 'public.ml_strategy_candidates'::regclass AND a.attnum > 0 AND NOT a.attisdropped
      AND a.attname IN ('horizon_style','decision_class','exclusion_code','pre_state');
  IF cols <> 'decision_class:text:false:::100,exclusion_code:text:false:::100,horizon_style:text:false:::100,pre_state:jsonb:false:::0' THEN problems := problems || ('columns differ from migration 002 (' || cols || ')'); END IF;
  FOR k, want IN SELECT * FROM (VALUES
    ('ml_strategy_candidates_horizon_style_check', 'CHECK (((horizon_style IS NULL) OR (horizon_style = ANY (ARRAY[''SCALP''::text, ''SWING''::text]))))'),
    ('ml_strategy_candidates_decision_class_check', 'CHECK (((decision_class IS NULL) OR (decision_class = ANY (ARRAY[''ENTER''::text, ''WATCH''::text, ''EXCLUDE''::text]))))'),
    ('ml_strategy_candidates_exclusion_code_check', 'CHECK (((exclusion_code IS NULL) OR ((NOT (decision_class IS DISTINCT FROM ''EXCLUDE''::text)) AND (exclusion_code <> ''''::text))))'),
    ('ml_strategy_candidates_pre_state_check', 'CHECK (((pre_state IS NULL) OR (jsonb_typeof(pre_state) = ''object''::text)))')) v(k, want) LOOP
    SELECT pg_get_constraintdef(oid) INTO d FROM pg_constraint
      WHERE conrelid = 'public.ml_strategy_candidates'::regclass AND conname = k AND convalidated AND contype = 'c';
    IF d IS DISTINCT FROM want THEN problems := problems || (k || ' differs from migration 002 (' || coalesce(d, 'missing or not validated') || ')'); END IF;
  END LOOP;
  IF EXISTS (SELECT 1 FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey::int2[])
             WHERE i.indrelid = 'public.ml_strategy_candidates'::regclass
               AND a.attname IN ('horizon_style','decision_class','exclusion_code','pre_state')) THEN
    problems := problems || 'an index uses a migration-002 column'; END IF;
  IF cardinality(problems) > 0 THEN RETURN array_to_string(problems, '; '); END IF;
  RETURN NULL;
END $f$;

SELECT pg_temp.folio_serialize();
LOCK TABLE public.ml_strategy_candidates IN ACCESS EXCLUSIVE MODE;
SELECT pg_temp.folio_state() AS state_before;

-- ADD CONSTRAINT scans the table while ACCESS EXCLUSIVE is held until COMMIT. The lock above is bounded by
-- lock_timeout and the scan by statement_timeout; this guard also refuses a table too large to scan quickly.
-- Override deliberately for a maintenance window:  psql -v folio_max_scan_rows=5000000 ...
\if :{?folio_max_scan_rows}
\else
\set folio_max_scan_rows 500000
\endif
SELECT set_config('folio.max_scan_rows', :'folio_max_scan_rows', true);
DO $$
DECLARE n bigint;
BEGIN
  IF pg_temp.folio_state() = 'none' THEN
    SELECT count(*) INTO n FROM public.ml_strategy_candidates;
    IF n > current_setting('folio.max_scan_rows')::bigint THEN
      RAISE EXCEPTION 'migration refused: ml_strategy_candidates has % rows (> %); the exclusive-lock scan could be too long', n, current_setting('folio.max_scan_rows'); END IF;
  END IF;
END $$;

ALTER TABLE public.ml_strategy_candidates ADD COLUMN IF NOT EXISTS horizon_style TEXT;
ALTER TABLE public.ml_strategy_candidates ADD COLUMN IF NOT EXISTS decision_class TEXT;
ALTER TABLE public.ml_strategy_candidates ADD COLUMN IF NOT EXISTS exclusion_code TEXT;
ALTER TABLE public.ml_strategy_candidates ADD COLUMN IF NOT EXISTS pre_state JSONB;
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.ml_strategy_candidates'::regclass AND conname = 'ml_strategy_candidates_horizon_style_check') THEN
    ALTER TABLE public.ml_strategy_candidates ADD CONSTRAINT ml_strategy_candidates_horizon_style_check
      CHECK (horizon_style IS NULL OR horizon_style IN ('SCALP','SWING'));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.ml_strategy_candidates'::regclass AND conname = 'ml_strategy_candidates_decision_class_check') THEN
    ALTER TABLE public.ml_strategy_candidates ADD CONSTRAINT ml_strategy_candidates_decision_class_check
      CHECK (decision_class IS NULL OR decision_class IN ('ENTER','WATCH','EXCLUDE'));
  END IF;
  -- IS NOT DISTINCT FROM: a NULL decision_class must NOT let an exclusion_code through (plain = would yield NULL = pass).
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.ml_strategy_candidates'::regclass AND conname = 'ml_strategy_candidates_exclusion_code_check') THEN
    ALTER TABLE public.ml_strategy_candidates ADD CONSTRAINT ml_strategy_candidates_exclusion_code_check
      CHECK (exclusion_code IS NULL OR (decision_class IS NOT DISTINCT FROM 'EXCLUDE' AND exclusion_code <> ''));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.ml_strategy_candidates'::regclass AND conname = 'ml_strategy_candidates_pre_state_check') THEN
    ALTER TABLE public.ml_strategy_candidates ADD CONSTRAINT ml_strategy_candidates_pre_state_check
      CHECK (pre_state IS NULL OR jsonb_typeof(pre_state) = 'object');
  END IF;
END $$;

-- Everything that exists now must be exactly what this migration defines.
DO $$
DECLARE p text := pg_temp.folio_problem();
BEGIN
  IF p IS NOT NULL THEN RAISE EXCEPTION 'migration refused: existing objects do not match migration 002: %', p; END IF;
END $$;

COMMIT;
