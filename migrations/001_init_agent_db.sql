-- Faultward agent-db initial schema (PostgreSQL 16)
-- Isolated from target application databases.

CREATE TABLE IF NOT EXISTS incidents (
    incident_id              VARCHAR(64) PRIMARY KEY,
    status                   VARCHAR(32) NOT NULL CHECK (
        status IN (
            'triaging',
            'investigating',
            'verifying',
            'awaiting_approval',
            'executing',
            'resolved',
            'resolved_externally',
            'manual_required',
            'rolled_back',
            'rejected',
            'insufficient_evidence',
            'escalated'
        )
    ),
    severity                 VARCHAR(16) NOT NULL CHECK (
        severity IN ('critical', 'warning', 'info')
    ),
    earliest_alert_starts_at TIMESTAMPTZ NOT NULL,
    active_firing_count      INTEGER NOT NULL DEFAULT 1 CHECK (active_firing_count >= 0),
    alerts_resolved_at       TIMESTAMPTZ NULL,
    affected_services        JSONB NOT NULL DEFAULT '[]'::jsonb,
    alert_fingerprints       JSONB NOT NULL DEFAULT '[]'::jsonb,
    alert_payloads           JSONB NOT NULL DEFAULT '[]'::jsonb,
    evidence                 JSONB NOT NULL DEFAULT '[]'::jsonb,
    hypotheses               JSONB NOT NULL DEFAULT '[]'::jsonb,
    remediation_plan         JSONB NULL,
    total_tokens             INTEGER NOT NULL DEFAULT 0,
    cost_usd                 NUMERIC(10, 6) NOT NULL DEFAULT 0,
    expires_at               TIMESTAMPTZ NULL,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_incidents_status_created
    ON incidents (status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_incidents_recovery_scan
    ON incidents (status, updated_at)
    WHERE status IN ('triaging', 'investigating', 'verifying', 'executing');

CREATE TABLE IF NOT EXISTS alert_dedup (
    dedup_key   VARCHAR(128) PRIMARY KEY,
    fingerprint VARCHAR(64) NOT NULL,
    incident_id VARCHAR(64) NOT NULL REFERENCES incidents(incident_id) ON DELETE CASCADE,
    last_status VARCHAR(16) NOT NULL DEFAULT 'firing' CHECK (last_status IN ('firing', 'resolved')),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_alert_dedup_incident
    ON alert_dedup (incident_id);

CREATE TABLE IF NOT EXISTS approval_tickets (
    ticket_id      VARCHAR(64) PRIMARY KEY,
    incident_id    VARCHAR(64) NOT NULL REFERENCES incidents(incident_id) ON DELETE CASCADE,
    ticket_purpose VARCHAR(16) NOT NULL DEFAULT 'execute' CHECK (ticket_purpose IN ('execute', 'compensate')),
    action_type    VARCHAR(64) NOT NULL,
    target_service VARCHAR(64) NOT NULL,
    params_hash    VARCHAR(64) NOT NULL,
    approver       VARCHAR(64) NOT NULL,
    expires_at     TIMESTAMPTZ NOT NULL,
    consumed_at    TIMESTAMPTZ NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_tickets_incident
    ON approval_tickets (incident_id);

CREATE TABLE IF NOT EXISTS service_cooldowns (
    target_service   VARCHAR(64) PRIMARY KEY,
    last_incident_id VARCHAR(64) NOT NULL,
    last_action_type VARCHAR(64) NOT NULL,
    last_action_at   TIMESTAMPTZ NOT NULL,
    cooldown_until   TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id          BIGSERIAL PRIMARY KEY,
    incident_id VARCHAR(64) NOT NULL REFERENCES incidents(incident_id) ON DELETE CASCADE,
    node_name   VARCHAR(64) NOT NULL,
    event_type  VARCHAR(32) NOT NULL,
    payload     JSONB NOT NULL DEFAULT '{}'::jsonb,
    latency_ms  INTEGER NOT NULL DEFAULT 0,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_audit_incident_time
    ON audit_logs (incident_id, created_at ASC);
