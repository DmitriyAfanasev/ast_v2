CREATE TABLE IF NOT EXISTS mail_cursors (
    mailbox text PRIMARY KEY,
    validity bigint,
    uid bigint,
    imported_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((validity IS NULL AND uid IS NULL) OR (validity IS NOT NULL AND uid IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS mail_messages (
    mailbox text NOT NULL,
    message_id text NOT NULL,
    uid bigint NOT NULL,
    validity bigint,
    status text NOT NULL,
    category text CHECK (category IS NULL OR category IN ('request', 'other', 'uncertain')),
    sender text,
    subject text,
    request_text text,
    response_text text,
    response_has_pdf boolean,
    response_pdf bytea,
    received_at timestamptz,
    received_at_source text CHECK (received_at_source IS NULL OR received_at_source IN ('imap', 'observed')),
    sent_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (mailbox, message_id)
);
CREATE INDEX IF NOT EXISTS mail_messages_history ON mail_messages (mailbox, received_at DESC, uid DESC);

CREATE TABLE IF NOT EXISTS mail_pending_outgoing (
    mailbox text NOT NULL,
    message_id text NOT NULL,
    uid bigint NOT NULL,
    validity bigint NOT NULL,
    message bytea NOT NULL,
    state text NOT NULL CHECK (state IN ('queued', 'sending', 'unknown')),
    attempts integer NOT NULL DEFAULT 0,
    next_attempt timestamptz NOT NULL DEFAULT now(),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (mailbox, message_id)
);
CREATE INDEX IF NOT EXISTS mail_outgoing_due ON mail_pending_outgoing (mailbox, next_attempt)
    WHERE state = 'queued';

CREATE TABLE IF NOT EXISTS mail_pending_read_flags (
    mailbox text NOT NULL,
    validity bigint NOT NULL,
    uid bigint NOT NULL,
    PRIMARY KEY (mailbox, validity, uid)
);
CREATE TABLE IF NOT EXISTS mail_pending_sent_copies (
    mailbox text NOT NULL,
    message_id text NOT NULL,
    message bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (mailbox, message_id)
);
