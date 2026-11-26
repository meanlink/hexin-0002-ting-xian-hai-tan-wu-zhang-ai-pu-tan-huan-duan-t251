-- Retracting a field verdict, provenance for model inference, and the
-- snapshot a signed order keeps even if its evidence is later withdrawn.

CREATE TABLE IF NOT EXISTS sandmat_meta (
    meta_key VARCHAR(40) PRIMARY KEY,
    meta_value VARCHAR(120) NOT NULL
);

INSERT IGNORE INTO sandmat_meta (meta_key, meta_value) VALUES ('evidence_epoch', '0');

ALTER TABLE roll_trials
    ADD COLUMN observed_retracted_result VARCHAR(12) NULL,
    ADD COLUMN observed_retracted_at VARCHAR(25) NULL,
    ADD COLUMN observed_retracted_by VARCHAR(150) NULL,
    ADD COLUMN observed_retract_reason VARCHAR(220) NULL,
    ADD COLUMN prediction_state VARCHAR(12) NOT NULL DEFAULT 'valid',
    ADD COLUMN prediction_note VARCHAR(220) NULL,
    ADD COLUMN prediction_samples TEXT NULL,
    ADD COLUMN prediction_epoch INT NULL;

ALTER TABLE mat_orders
    ADD COLUMN hold_reason VARCHAR(220) NULL,
    ADD COLUMN signed_clear_probability DECIMAL(7,6) NULL,
    ADD COLUMN signed_predicted_result VARCHAR(12) NULL,
    ADD COLUMN signed_observed_result VARCHAR(12) NULL,
    ADD COLUMN signed_sample_count INT NULL;

-- Orders signed before this migration keep the conclusions they were signed with.
UPDATE mat_orders o
JOIN roll_trials t ON t.code = o.trial_code
SET o.signed_clear_probability = t.clear_probability,
    o.signed_predicted_result = t.predicted_result,
    o.signed_observed_result = t.observed_result,
    o.signed_sample_count = t.sample_count
WHERE o.state IN ('approved', 'handed')
  AND o.signed_clear_probability IS NULL;

-- Inferences made before provenance was stored cannot prove which samples they
-- used, so they are treated as invalid until re-run (see 需求：查不到样本来源的推演立即失效).
UPDATE roll_trials
SET prediction_state = 'invalid',
    prediction_note = '历史推演未记录拟合样本，需重新推演'
WHERE predicted_result IS NOT NULL
  AND (prediction_samples IS NULL OR prediction_samples = '');
