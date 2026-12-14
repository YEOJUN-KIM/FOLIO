-- TEST FIXTURE ONLY (DATA-05). The 8 legacy tables exactly as auto_trader/schema.sql defines them today (copied verbatim).
-- The tests apply this file ONLY when schema.sql no longer creates them (after the proposed schema replaces it), so the migration
-- 004 / recovery tests keep building the 42-table operating shape. Never apply it to any real database.

CREATE TABLE IF NOT EXISTS positions (
    account_id BIGINT REFERENCES accounts(id), symbol TEXT REFERENCES stocks(symbol),
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    average_price NUMERIC NOT NULL CHECK (average_price > 0),
    PRIMARY KEY (account_id, symbol)
);

CREATE TABLE IF NOT EXISTS strategy_runs (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    settings JSONB NOT NULL, started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ended_at TIMESTAMPTZ, end_reason TEXT
);

CREATE TABLE IF NOT EXISTS signals (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id BIGINT REFERENCES strategy_runs(id), symbol TEXT REFERENCES stocks(symbol),
    side TEXT NOT NULL CHECK (side IN ('BUY','SELL')), reason TEXT NOT NULL,
    outcome TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS orders (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account_id BIGINT NOT NULL REFERENCES accounts(id),
    request_id TEXT NOT NULL, signal_id BIGINT REFERENCES signals(id),
    symbol TEXT NOT NULL REFERENCES stocks(symbol), side TEXT NOT NULL CHECK (side IN ('BUY','SELL')),
    quantity INTEGER NOT NULL CHECK (quantity > 0), price NUMERIC NOT NULL CHECK (price > 0),
    status TEXT NOT NULL CHECK (status IN ('FILLED','REJECTED')), message TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(), UNIQUE(account_id, request_id)
);

CREATE TABLE IF NOT EXISTS executions (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id BIGINT NOT NULL REFERENCES orders(id), quantity INTEGER NOT NULL CHECK (quantity > 0),
    price NUMERIC NOT NULL CHECK (price > 0), fee NUMERIC NOT NULL DEFAULT 0,
    tax NUMERIC NOT NULL DEFAULT 0, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS order_events (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id BIGINT NOT NULL REFERENCES orders(id), status TEXT NOT NULL,
    message TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS cash_transactions (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account_id BIGINT NOT NULL REFERENCES accounts(id), order_id BIGINT REFERENCES orders(id),
    amount NUMERIC NOT NULL, balance NUMERIC NOT NULL, reason TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS strategy_preset_market (
    snapshot_key TEXT PRIMARY KEY,
    week_start DATE NOT NULL,
    candidates JSONB NOT NULL,
    generated_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS orders_account_time ON orders(account_id, created_at DESC);
