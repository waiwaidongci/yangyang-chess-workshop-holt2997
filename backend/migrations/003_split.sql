-- Per-class split planning and two-class sign-off on top of an approved run.
--
-- A split plan covers the same six forecast weeks as its approved run.  Every
-- plan belongs to a chain: a new version of the same weekly handoff keeps the
-- numbers of any class that already signed in the chain.  At most one version
-- per chain is in force at a time; a version that cannot reconcile every week is
-- stored as `paused` and leaves the in-force version untouched.

CREATE TABLE split_plans (
    id uuid PRIMARY KEY,
    chain_id uuid NOT NULL,
    version integer NOT NULL CHECK (version >= 1),
    run_id uuid NOT NULL REFERENCES runs(id),
    dataset_id uuid NOT NULL REFERENCES datasets(id),
    damping double precision NOT NULL CHECK (damping BETWEEN 0.7 AND 0.97),
    class_datasets jsonb NOT NULL CHECK (jsonb_typeof(class_datasets) = 'object'),
    forecast_slots integer[] NOT NULL CHECK (cardinality(forecast_slots) = 6),
    gate jsonb NOT NULL CHECK (jsonb_typeof(gate) = 'object'),
    basis jsonb NOT NULL CHECK (jsonb_typeof(basis) = 'object'),
    weeks jsonb NOT NULL CHECK (jsonb_typeof(weeks) = 'array' AND jsonb_array_length(weeks) = 6),
    state text NOT NULL CHECK (state IN ('active','superseded','paused')),
    request_key text,
    request_digest char(64) NOT NULL,
    created_by uuid NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (chain_id, version),
    UNIQUE (created_by, request_key)
);

-- Only a ready version can be in force.  A paused recompute cannot displace the
-- version currently being handed off, so a week that cannot be reconciled does
-- not stop the existing receipts from standing.
CREATE UNIQUE INDEX split_plans_one_active ON split_plans (chain_id) WHERE state = 'active';
CREATE INDEX split_plans_recent ON split_plans (created_at DESC, id DESC);
CREATE INDEX split_plans_chain ON split_plans (chain_id, version DESC);

-- One receipt per class per chain, bound to the version that was in force when
-- it confirmed.  A later version carries the same class numbers, so its receipt
-- stays the one on record; retrying the confirmation returns that original
-- receipt and never signs the same class twice.
CREATE TABLE split_signoffs (
    id uuid PRIMARY KEY,
    chain_id uuid NOT NULL,
    plan_id uuid NOT NULL REFERENCES split_plans(id),
    class_key text NOT NULL CHECK (class_key IN ('beginner','advanced')),
    headcounts integer[] NOT NULL CHECK (cardinality(headcounts) = 6),
    receipt jsonb NOT NULL CHECK (jsonb_typeof(receipt) = 'object'),
    request_key text,
    signed_by uuid NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (chain_id, class_key),
    UNIQUE (chain_id, request_key)
);

CREATE INDEX split_signoffs_chain ON split_signoffs (chain_id, class_key);
