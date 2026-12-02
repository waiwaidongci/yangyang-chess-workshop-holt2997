from uuid import uuid4

from psycopg.types.json import Jsonb


PLAN_SUMMARY = ("id, chain_id, version, run_id, dataset_id, damping, class_datasets, "
                "forecast_slots, gate, state, created_at")


def current_plan(conn, chain_id):
    """The version in force, if any (a paused recompute is not in force)."""
    return conn.execute(
        "SELECT * FROM split_plans WHERE chain_id=%s AND state='active' ORDER BY version DESC LIMIT 1",
        (chain_id,),
    ).fetchone()


def latest_plan(conn, chain_id):
    return conn.execute(
        "SELECT * FROM split_plans WHERE chain_id=%s ORDER BY version DESC LIMIT 1", (chain_id,),
    ).fetchone()


def by_request_key(conn, actor_id, request_key):
    if request_key is None:
        return None
    return conn.execute(
        "SELECT * FROM split_plans WHERE created_by=%s AND request_key=%s", (actor_id, request_key),
    ).fetchone()


def chain_exists(conn, chain_id):
    return conn.execute(
        "SELECT 1 FROM split_plans WHERE chain_id=%s LIMIT 1", (chain_id,),
    ).fetchone() is not None


def insert_plan(conn, *, chain_id, version, run_id, dataset_id, damping, class_datasets,
                forecast_slots, gate, basis, weeks, state, actor_id, request_key, request_digest):
    created = conn.execute(
        f"""INSERT INTO split_plans(id,chain_id,version,run_id,dataset_id,damping,class_datasets,
            forecast_slots,gate,basis,weeks,state,created_by,request_key,request_digest)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(created_by,request_key) DO NOTHING RETURNING *""",
        (uuid4(), chain_id, version, run_id, dataset_id, damping, Jsonb(class_datasets),
         forecast_slots, Jsonb(gate), Jsonb(basis), Jsonb(weeks), state, actor_id, request_key,
         request_digest),
    ).fetchone()
    if created:
        return created, True
    existing = conn.execute(
        "SELECT * FROM split_plans WHERE created_by=%s AND request_key=%s", (actor_id, request_key),
    ).fetchone()
    return existing, False


def retrieve(conn, plan_id, lock=False):
    statement = ("SELECT * FROM split_plans WHERE id=%s FOR UPDATE" if lock
                 else "SELECT * FROM split_plans WHERE id=%s")
    return conn.execute(statement, (plan_id,)).fetchone()


def latest(conn, chain_id, limit, offset):
    if chain_id is None:
        query = f"SELECT {PLAN_SUMMARY} FROM split_plans"
        args = ()
    else:
        query = f"SELECT {PLAN_SUMMARY} FROM split_plans WHERE chain_id=%s"
        args = (chain_id,)
    return conn.execute(
        query + " ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s", (*args, limit, offset),
    ).fetchall()


def chain_signoffs(conn, chain_id):
    return conn.execute(
        """SELECT s.*, u.username AS signer, p.version AS version
        FROM split_signoffs s JOIN users u ON u.id=s.signed_by
        JOIN split_plans p ON p.id=s.plan_id
        WHERE s.chain_id=%s ORDER BY s.class_key""",
        (chain_id,),
    ).fetchall()


def signoff_for_class(conn, chain_id, class_key):
    return conn.execute(
        """SELECT s.*, p.version AS version FROM split_signoffs s
        JOIN split_plans p ON p.id=s.plan_id
        WHERE s.chain_id=%s AND s.class_key=%s""",
        (chain_id, class_key),
    ).fetchone()


def signoff_by_key(conn, chain_id, request_key):
    return conn.execute(
        """SELECT s.*, p.version AS version FROM split_signoffs s
        JOIN split_plans p ON p.id=s.plan_id
        WHERE s.chain_id=%s AND s.request_key=%s""",
        (chain_id, request_key),
    ).fetchone()


def insert_signoff(conn, *, chain_id, plan_id, class_key, headcounts, receipt, actor_id, request_key):
    return conn.execute(
        """WITH inserted AS (
            INSERT INTO split_signoffs(id,chain_id,plan_id,class_key,headcounts,receipt,signed_by,request_key)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (chain_id, class_key) DO NOTHING RETURNING *
        )
        SELECT inserted.*, p.version AS version FROM inserted
        JOIN split_plans p ON p.id=inserted.plan_id""",
        (uuid4(), chain_id, plan_id, class_key, headcounts, Jsonb(receipt), actor_id, request_key),
    ).fetchone()
