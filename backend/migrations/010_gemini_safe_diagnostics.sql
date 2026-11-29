-- Contains only allowlisted reason/status/stage codes and an HTTP status integer.
-- Never persist provider messages, error bodies, URLs, headers or API keys.
ALTER TABLE gemini_usage ADD COLUMN IF NOT EXISTS last_diagnostic JSONB;
