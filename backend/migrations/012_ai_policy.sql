-- Independent UTC attempt budgets. No existing credentials, documents or counters changed.
CREATE TABLE IF NOT EXISTS ai_policy (
    id INTEGER PRIMARY KEY,
    daily_limit INTEGER NOT NULL DEFAULT 200,
    usage_day DATE NOT NULL,
    requests_used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS ai_user_policy (
    user_id UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    allow_system BOOLEAN NOT NULL DEFAULT FALSE,
    daily_limit INTEGER NOT NULL DEFAULT 20,
    usage_day DATE NOT NULL,
    requests_used INTEGER NOT NULL DEFAULT 0
);
