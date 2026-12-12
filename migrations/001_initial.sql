BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS tenants (
    tenant_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    balance_micro_usd INTEGER NOT NULL CHECK(balance_micro_usd >= 0),
    token_limit INTEGER NOT NULL,
    rpm_limit INTEGER NOT NULL,
    concurrency_limit INTEGER NOT NULL,
    used_tokens INTEGER NOT NULL DEFAULT 0,
    reserved_tokens INTEGER NOT NULL DEFAULT 0,
    reserved_micro_usd INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS keys (
    key_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
    name TEXT NOT NULL,
    digest TEXT NOT NULL UNIQUE,
    masked_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    expires_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS prices (
    seq INTEGER PRIMARY KEY,
    pricing_version TEXT NOT NULL UNIQUE,
    model TEXT NOT NULL,
    input_micro_usd_per_token INTEGER NOT NULL,
    output_micro_usd_per_token INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS requests (
    request_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
    key_id TEXT NOT NULL REFERENCES keys(key_id),
    model TEXT NOT NULL,
    route TEXT NOT NULL,
    parent_request_id TEXT REFERENCES requests(request_id),
    idempotency_key TEXT,
    payload_hash TEXT,
    pricing_version TEXT NOT NULL REFERENCES prices(pricing_version),
    reserved_input INTEGER NOT NULL,
    reserved_output INTEGER NOT NULL,
    reserved_micro_usd INTEGER NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cached_tokens INTEGER,
    cost_micro_usd INTEGER,
    status TEXT NOT NULL,
    outcome TEXT,
    started INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE(tenant_id, route, idempotency_key)
);
CREATE INDEX IF NOT EXISTS requests_tenant_time ON requests(tenant_id, created_at, request_id);
CREATE INDEX IF NOT EXISTS requests_status ON requests(status);
CREATE TABLE IF NOT EXISTS daily_usage (
    tenant_id TEXT NOT NULL,
    key_id TEXT NOT NULL,
    model TEXT NOT NULL,
    day TEXT NOT NULL,
    requests INTEGER NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_micro_usd INTEGER NOT NULL,
    failures INTEGER NOT NULL,
    cancellations INTEGER NOT NULL,
    unknown_requests INTEGER NOT NULL,
    PRIMARY KEY(tenant_id, key_id, model, day)
);
CREATE TABLE IF NOT EXISTS adjustments (
    adjustment_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL REFERENCES tenants(tenant_id),
    idempotency_key TEXT NOT NULL,
    delta_micro_usd INTEGER NOT NULL,
    reason TEXT NOT NULL,
    balance_micro_usd INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(tenant_id, idempotency_key)
);
CREATE TABLE IF NOT EXISTS audit (
    audit_id INTEGER PRIMARY KEY,
    action TEXT NOT NULL,
    tenant_id TEXT,
    resource_id TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);
PRAGMA user_version = 1;
COMMIT;
