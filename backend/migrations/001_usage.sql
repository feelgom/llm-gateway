CREATE TABLE IF NOT EXISTS usage_events (
    attempt_id VARCHAR(128) PRIMARY KEY,
    revision BIGINT NOT NULL,
    org_id VARCHAR(128) NOT NULL,
    team_id VARCHAR(128) NOT NULL,
    key_id VARCHAR(128) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    known_cost BIGINT,
    reserved_cost BIGINT NOT NULL,
    input_tokens BIGINT,
    output_tokens BIGINT,
    cache_read_tokens BIGINT,
    cache_write_tokens BIGINT,
    reasoning_tokens BIGINT,
    payload TEXT NOT NULL
);
CREATE INDEX ASYNC IF NOT EXISTS usage_org_date ON usage_events (org_id, created_at, attempt_id);
CREATE INDEX ASYNC IF NOT EXISTS usage_team_date ON usage_events (org_id, team_id, created_at, attempt_id);
CREATE INDEX ASYNC IF NOT EXISTS usage_key_date ON usage_events (org_id, key_id, created_at, attempt_id);
