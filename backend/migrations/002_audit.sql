CREATE TABLE IF NOT EXISTS audit_events (
    event_id VARCHAR(128) PRIMARY KEY,
    org_id VARCHAR(128) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX ASYNC IF NOT EXISTS audit_org_date ON audit_events (org_id, created_at, event_id);
