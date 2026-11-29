-- Per-key verified selection; changing GEMINI_MODEL invalidates cached choices.
ALTER TABLE gemini_usage ADD COLUMN IF NOT EXISTS resolved_model VARCHAR(150);
ALTER TABLE gemini_usage ADD COLUMN IF NOT EXISTS model_preference VARCHAR(64);
ALTER TABLE gemini_usage ADD COLUMN IF NOT EXISTS model_verified_at TIMESTAMPTZ;
