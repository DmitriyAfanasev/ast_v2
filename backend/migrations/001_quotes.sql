CREATE TABLE IF NOT EXISTS quotes (
    id uuid PRIMARY KEY,
    url text NOT NULL,
    platform text NOT NULL,
    status text NOT NULL CHECK (status IN ('queued', 'processing', 'ready', 'failed')),
    attempt integer NOT NULL CHECK (attempt > 0),
    error text,
    result_key text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS quote_outbox (
    id bigserial PRIMARY KEY,
    quote_id uuid NOT NULL REFERENCES quotes(id),
    attempt integer NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz,
    UNIQUE (quote_id, attempt)
);
CREATE INDEX IF NOT EXISTS quote_outbox_unsent ON quote_outbox (id) WHERE published_at IS NULL;
