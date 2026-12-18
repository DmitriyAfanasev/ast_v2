"""Отдельная схема готовых КП и фиксация факта обращения до поиска."""

from alembic import op

revision = "a6c84175f012"
down_revision = "d16b783cf4a2"
branch_labels = None
depends_on = None

TABLES = (
    """CREATE TABLE ready.demand (
        id text PRIMARY KEY, channel text NOT NULL CHECK(channel IN ('mail','web')),
        occurred timestamptz NOT NULL, outcome text NOT NULL, success boolean NOT NULL,
        link text, parent text, items jsonb NOT NULL DEFAULT '[]', quality smallint NOT NULL DEFAULT 0,
        ignored boolean NOT NULL DEFAULT false, CHECK(jsonb_typeof(items)='array'))""",
    "CREATE INDEX demand_time ON ready.demand(occurred)",
    """CREATE TABLE ready.profiles (
        id text PRIMARY KEY, spec jsonb NOT NULL, priority integer NOT NULL,
        reason text, active boolean NOT NULL, selected date NOT NULL)""",
    """CREATE TABLE ready.runs (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        day date NOT NULL, profile text NOT NULL REFERENCES ready.profiles,
        revision integer NOT NULL, spec jsonb NOT NULL, settings jsonb NOT NULL,
        created timestamptz NOT NULL, UNIQUE(day,profile,revision))""",
    """CREATE TABLE ready.jobs (
        run bigint PRIMARY KEY REFERENCES ready.runs, state text NOT NULL DEFAULT 'pending',
        attempts integer NOT NULL DEFAULT 0, dispatch_after timestamptz NOT NULL,
        error text, finished timestamptz, report jsonb,
        CHECK(state IN ('pending','running','staged','done','failed','obsolete')))""",
    """CREATE TABLE ready.sources (
        source text PRIMARY KEY, paused_until timestamptz NOT NULL, reason text NOT NULL)""",
    """CREATE TABLE ready.pages (
        run bigint REFERENCES ready.runs, source text, city text, status text NOT NULL,
        http_status integer, attempts integer NOT NULL, fetched timestamptz NOT NULL,
        payload jsonb, PRIMARY KEY(run,source,city))""",
    """CREATE TABLE ready.vehicles (id text PRIMARY KEY, first_seen timestamptz NOT NULL)""",
    """CREATE TABLE ready.listings (
        id text PRIMARY KEY, vehicle text REFERENCES ready.vehicles, first_seen timestamptz NOT NULL,
        last_seen timestamptz NOT NULL, checked timestamptz, status text NOT NULL, details jsonb)""",
    """CREATE TABLE ready.observations (
        run bigint REFERENCES ready.runs, listing text REFERENCES ready.listings, stage text,
        vehicle text NOT NULL, observed timestamptz NOT NULL, price numeric, vat text,
        available boolean, published timestamptz, date_source text,
        PRIMARY KEY(run,listing,stage))""",
    """CREATE TABLE ready.batches (
        run bigint PRIMARY KEY REFERENCES ready.runs, created timestamptz NOT NULL,
        active boolean NOT NULL DEFAULT false, published timestamptz)""",
    """CREATE TABLE ready.documents (
        run bigint REFERENCES ready.batches, position integer CHECK(position BETWEEN 1 AND 3),
        vehicle text NOT NULL, listing text NOT NULL, checked timestamptz NOT NULL,
        price numeric NOT NULL, total numeric NOT NULL, metadata jsonb NOT NULL,
        checksum text NOT NULL, path text UNIQUE NOT NULL, content bytea, seller text NOT NULL,
        revoked timestamptz, expired boolean NOT NULL DEFAULT false,
        PRIMARY KEY(run,position), UNIQUE(run,vehicle))""",
    """CREATE TABLE ready.stats (
        day date, profile text, run bigint REFERENCES ready.runs, sample integer NOT NULL,
        minimum numeric, median numeric, details jsonb NOT NULL, PRIMARY KEY(day,profile))""",
    """CREATE TABLE ready.ticks (name text PRIMARY KEY, completed timestamptz NOT NULL)""",
    """CREATE VIEW ready.current_offers AS
        SELECT d.*, r.profile, p.priority, b.published FROM ready.documents d
        JOIN ready.batches b ON b.run=d.run JOIN ready.runs r ON r.id=d.run
        JOIN ready.profiles p ON p.id=r.profile
        WHERE b.active AND p.active AND d.revoked IS NULL AND NOT d.expired
        AND d.content IS NOT NULL AND d.checked > now()-interval '24 hours'
        AND NOT EXISTS (SELECT 1 FROM seller_exclusions s WHERE s.normalized_name=d.seller)""",
    "INSERT INTO auth_roles(name) VALUES ('ready_reader')",
    "INSERT INTO auth_permissions(name) VALUES ('ready.offers.read')",
    """INSERT INTO auth_role_permissions(role_name,permission_name)
        VALUES ('ready_reader','ready.offers.read'), ('admin','ready.offers.read')""",
)

CAPTURE = """
CREATE FUNCTION ready.capture() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    k text;
    eligible boolean;
BEGIN
    IF TG_TABLE_NAME = 'quotes' THEN
        k := encode(sha256(convert_to(NEW.id::text,'UTF8')),'hex');
        INSERT INTO ready.demand(id,channel,occurred,outcome,success,link)
        VALUES(k,'web',NEW.created_at,NEW.status,NEW.status='ready',
            encode(sha256(convert_to(split_part(split_part(NEW.url,'?',1),'#',1),'UTF8')),'hex'))
        ON CONFLICT(id) DO UPDATE SET outcome=excluded.outcome, success=excluded.success,
            link=excluded.link;
    ELSIF TG_TABLE_NAME = 'quote_vehicles' THEN
        UPDATE ready.demand SET items=jsonb_build_array(jsonb_build_object(
            'brand', NEW.make, 'model', NEW.model, 'year_from', NEW.year, 'year_to', NEW.year)),
            quality=2 WHERE id=encode(sha256(convert_to(NEW.quote_id::text,'UTF8')),'hex')
            AND quality<=2;
    ELSE
        k := encode(sha256(convert_to(NEW.mailbox || chr(31) || NEW.message_id,'UTF8')),'hex');
        eligible := NEW.category IS NOT DISTINCT FROM 'request'
            AND NOT coalesce(NEW.incoming_automated,false);
        IF NOT eligible THEN
            UPDATE ready.demand SET ignored=true WHERE id=k;
            RETURN NEW;
        END IF;
        INSERT INTO ready.demand(id,channel,occurred,outcome,success)
        VALUES(k,'mail',coalesce(NEW.received_at,NEW.created_at),NEW.status,
            coalesce(NEW.response_has_pdf,NEW.response_pdf IS NOT NULL))
        ON CONFLICT(id) DO UPDATE SET outcome=excluded.outcome,
            success=excluded.success, ignored=false;
    END IF;
    RETURN NEW;
END $$"""


def upgrade() -> None:
    """Создаёт хранилище и транзакционные события для новых запросов."""
    op.execute("CREATE SCHEMA ready")
    for statement in TABLES:
        op.execute(statement)
    op.execute(CAPTURE)
    for table, fields in (
        ("quotes", "status,url"),
        ("quote_vehicles", "make,model,year"),
        ("mail_messages", "category,status,response_has_pdf,incoming_automated"),
    ):
        op.execute(
            f"CREATE TRIGGER ready_capture AFTER INSERT OR UPDATE OF {fields} ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION ready.capture()"
        )


def downgrade() -> None:
    """Снимает обработчики и удаляет исключительно данные каталога."""
    op.execute("DELETE FROM auth_permissions WHERE name='ready.offers.read'")
    op.execute("DELETE FROM auth_roles WHERE name='ready_reader'")
    for table in ("quotes", "quote_vehicles", "mail_messages"):
        op.execute(f"DROP TRIGGER ready_capture ON {table}")
    op.execute("DROP SCHEMA ready CASCADE")
