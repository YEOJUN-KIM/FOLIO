-- PROPOSED ONLY - DO NOT APPLY to any operating DB. Needs GPT/user contract approval.
-- It replaces existing CHECKs, which is outside the current approval scope. It exists only to
-- prove on an isolated test DB that v1 rows stay valid and v2 rows become possible. Apply after 002.
SET LOCAL lock_timeout = '3s';
ALTER TABLE ml_strategy_candidates DROP CONSTRAINT IF EXISTS ml_strategy_candidates_contract_version_check;
ALTER TABLE ml_strategy_candidates ADD CONSTRAINT ml_strategy_candidates_contract_version_check
  CHECK (contract_version IN ('v1','v2')) NOT VALID;
ALTER TABLE ml_strategy_candidates VALIDATE CONSTRAINT ml_strategy_candidates_contract_version_check;
-- v2 rows may omit MA-only inputs; v1 rows must keep them.
ALTER TABLE ml_strategy_candidates DROP CONSTRAINT IF EXISTS ml_strategy_candidates_short_period_check;
ALTER TABLE ml_strategy_candidates DROP CONSTRAINT IF EXISTS ml_strategy_candidates_long_period_check;
ALTER TABLE ml_strategy_candidates ALTER COLUMN short_period DROP NOT NULL;
ALTER TABLE ml_strategy_candidates ALTER COLUMN long_period DROP NOT NULL;
ALTER TABLE ml_strategy_candidates ADD CONSTRAINT ml_strategy_candidates_v1_ma_required
  CHECK (contract_version <> 'v1' OR (short_period IS NOT NULL AND long_period IS NOT NULL
         AND short_period > 0 AND long_period > short_period)) NOT VALID;
ALTER TABLE ml_strategy_candidates VALIDATE CONSTRAINT ml_strategy_candidates_v1_ma_required;
ALTER TABLE ml_strategy_candidates ADD CONSTRAINT ml_strategy_candidates_v2_required
  CHECK (contract_version <> 'v2' OR (decision_class IS NOT NULL AND horizon_style IS NOT NULL AND pre_state IS NOT NULL)) NOT VALID;
ALTER TABLE ml_strategy_candidates VALIDATE CONSTRAINT ml_strategy_candidates_v2_required;
