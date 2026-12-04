-- Rule sets are immutable once published. A new version is a new row.
CREATE TABLE IF NOT EXISTS rule_sets (
    version      INT          PRIMARY KEY,
    doc          JSONB        NOT NULL,
    checksum     TEXT         NOT NULL,
    activate_at  TIMESTAMPTZ  NOT NULL,
    published_at TIMESTAMPTZ  NOT NULL DEFAULT now(),
    note         TEXT
);

-- Every quote stores the exact input (cart + customer facts) and output,
-- so it can be replayed under its version and audited months later.
-- Partitioned by month: retention drops whole partitions (instant, no bloat)
-- and time-window queries (/simulate) touch only the months they need.
-- The primary key must include the partition key; quote ids are random UUIDs.
CREATE TABLE IF NOT EXISTS quotes (
    id          UUID         NOT NULL,
    version     INT          NOT NULL REFERENCES rule_sets(version),
    request     JSONB        NOT NULL,
    result      JSONB        NOT NULL,
    total       BIGINT       NOT NULL,
    replica     TEXT,
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (id, created_at)
) PARTITION BY RANGE (created_at);
CREATE INDEX IF NOT EXISTS quotes_id ON quotes (id);
CREATE INDEX IF NOT EXISTS quotes_created_at ON quotes (created_at);
-- Catches anything outside the monthly partitions (e.g. a skewed clock).
CREATE TABLE IF NOT EXISTS quotes_default PARTITION OF quotes DEFAULT;

-- One row per (customer, limited offer): the "latch" that makes
-- once-per-N-days safe across replicas. Taken with a conditional upsert.
CREATE TABLE IF NOT EXISTS offer_claims (
    customer_id  TEXT         NOT NULL,
    rule_id      TEXT         NOT NULL,
    order_id     UUID         NOT NULL,
    status       TEXT         NOT NULL CHECK (status IN ('held', 'confirmed', 'released')),
    claimed_at   TIMESTAMPTZ  NOT NULL,
    hold_until   TIMESTAMPTZ,
    window_days  INT          NOT NULL,
    PRIMARY KEY (customer_id, rule_id)
);
CREATE INDEX IF NOT EXISTS offer_claims_order ON offer_claims (order_id);

-- Append-only audit of every claim attempt (won or lost).
CREATE TABLE IF NOT EXISTS claim_log (
    id           BIGSERIAL    PRIMARY KEY,
    customer_id  TEXT         NOT NULL,
    rule_id      TEXT         NOT NULL,
    order_id     UUID         NOT NULL,
    outcome      TEXT         NOT NULL,
    at           TIMESTAMPTZ  NOT NULL DEFAULT clock_timestamp()
);

-- An order redeems exactly one quote (quote_id UNIQUE = natural idempotency key).
CREATE TABLE IF NOT EXISTS orders (
    id           UUID         PRIMARY KEY,
    quote_id     UUID         NOT NULL UNIQUE,  -- no FK: quotes is partitioned; orders keep their own price copy
    customer_id  TEXT,
    status       TEXT         NOT NULL CHECK (status IN ('pending', 'confirmed', 'cancelled', 'returned')),
    version      INT          NOT NULL,
    request      JSONB        NOT NULL,
    result       JSONB        NOT NULL,
    total        BIGINT       NOT NULL,
    lost_offers  JSONB        NOT NULL DEFAULT '[]',
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- Returns of confirmed orders. Refunds come from the order's stored line
-- allocations, so they are exact and can never exceed what was paid.
CREATE TABLE IF NOT EXISTS order_returns (
    id               UUID         PRIMARY KEY,
    order_id         UUID         NOT NULL REFERENCES orders(id),
    idempotency_key  TEXT         NOT NULL,
    lines            JSONB        NOT NULL,   -- [{"line_id", "qty", "refund"}]
    refund           BIGINT       NOT NULL,
    created_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (order_id, idempotency_key)
);

-- Marketing drafts: draft -> simulated -> published. The approver must be a
-- different person from the author (four-eyes), and must have seen a simulation.
CREATE TABLE IF NOT EXISTS rule_drafts (
    id           UUID         PRIMARY KEY,
    doc          JSONB        NOT NULL,
    author       TEXT         NOT NULL,
    note         TEXT,
    lint         JSONB        NOT NULL,
    status       TEXT         NOT NULL CHECK (status IN ('draft', 'simulated', 'published')),
    simulation   JSONB,
    approver     TEXT,
    version      INT          REFERENCES rule_sets(version),
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ  NOT NULL DEFAULT now()
);
