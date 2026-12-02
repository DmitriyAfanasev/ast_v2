CREATE TABLE IF NOT EXISTS quote_vehicles (
    quote_id uuid PRIMARY KEY REFERENCES quotes(id) ON DELETE CASCADE,
    make text NOT NULL,
    model text NOT NULL,
    year integer
);
