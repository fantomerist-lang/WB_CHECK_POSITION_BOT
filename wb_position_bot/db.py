from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import asdict
from pathlib import Path

from .models import PositionAnalysis, ProductTarget, normalize_query


log = logging.getLogger(__name__)

# Bump when migrate() gains a step or normalize_query() changes.
SCHEMA_VERSION = 2
BUSY_TIMEOUT_SECONDS = 30.0
_migrated_paths: set[str] = set()


def connect(path: str) -> sqlite3.Connection:
    """Open a connection; the caller must close it (see contextlib.closing).

    The schema is migrated once per database file per process.
    """
    in_memory = path == ":memory:"
    if not in_memory:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"pragma busy_timeout = {int(BUSY_TIMEOUT_SECONDS * 1000)}")
        key = "" if in_memory else str(Path(path).resolve())
        # user_version also catches a database file that was replaced under us.
        if key not in _migrated_paths or conn.execute("pragma user_version").fetchone()[0] < SCHEMA_VERSION:
            if not in_memory:
                conn.execute("pragma journal_mode = WAL")
            migrate(conn)
            if key:
                _migrated_paths.add(key)
    except Exception:
        conn.close()
        raise
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        create table if not exists settings (
          key text primary key,
          value text not null
        );

        create table if not exists tracked_products (
          id integer primary key autoincrement,
          owner_chat_id integer not null default 0,
          marketplace text not null default 'wb',
          external_id text not null default '',
          nm_id integer,
          sku text not null default '',
          name text not null default '',
          search_query text not null,
          own_supplier_id integer,
          own_supplier_name text not null default '',
          note text not null default '',
          active integer not null default 1,
          created_at text not null default current_timestamp,
          updated_at text not null default current_timestamp
        );

        create index if not exists idx_tracked_products_sku on tracked_products(sku);
        create index if not exists idx_tracked_products_active on tracked_products(active);
        create table if not exists bot_users (
          chat_id integer primary key,
          username text not null default '',
          display_name text not null default '',
          active integer not null default 1,
          created_at text not null default current_timestamp,
          updated_at text not null default current_timestamp
        );

        create table if not exists member_invites (
          id integer primary key autoincrement,
          code text not null unique,
          created_at text not null default current_timestamp,
          used_at text,
          used_by_chat_id integer
        );

        create index if not exists idx_member_invites_pending
          on member_invites(code, used_at);

        create table if not exists position_checks (
          id integer primary key autoincrement,
          product_id integer not null,
          query text not null,
          checked_at text not null,
          own_position integer,
          match_reason text not null default '',
          pages_checked integer not null default 0,
          top_json text not null,
          own_item_json text,
          warnings_json text not null default '[]',
          check_source text not null default 'manual',
          created_at text not null default current_timestamp,
          foreign key(product_id) references tracked_products(id)
        );

        create index if not exists idx_position_checks_product_checked
          on position_checks(product_id, checked_at);

        create table if not exists user_target_access (
          chat_id integer not null,
          target_id integer not null,
          created_at text not null default current_timestamp,
          primary key (chat_id, target_id),
          foreign key (target_id) references tracked_products(id)
        );

        create index if not exists idx_user_target_access_chat
          on user_target_access(chat_id);
        create index if not exists idx_user_target_access_target
          on user_target_access(target_id);
        """
    )
    ensure_column(conn, "tracked_products", "marketplace", "text not null default 'wb'")
    ensure_column(conn, "tracked_products", "external_id", "text not null default ''")
    ensure_column(conn, "tracked_products", "owner_chat_id", "integer not null default 0")
    ensure_column(conn, "position_checks", "check_source", "text not null default 'manual'")
    ensure_column(conn, "tracked_products", "normalized_query", "text not null default ''")
    conn.execute("create index if not exists idx_tracked_products_owner on tracked_products(owner_chat_id)")
    conn.execute("update tracked_products set marketplace = 'wb' where marketplace is null or marketplace = ''")
    conn.execute(
        "update tracked_products set external_id = cast(nm_id as text) "
        "where marketplace = 'wb' and nm_id is not null and external_id = ''"
    )
    conn.execute("drop index if exists idx_tracked_products_nm_id")
    conn.execute("drop index if exists idx_tracked_products_wb_nm_id")
    conn.execute("drop index if exists idx_tracked_products_market_external")
    _ensure_unique_query_index(conn)
    _backfill_normalized_queries(conn)
    conn.execute(f"pragma user_version = {SCHEMA_VERSION}")
    conn.commit()


def _ensure_unique_query_index(conn: sqlite3.Connection) -> None:
    name = "idx_tracked_products_market_external_query"
    row = conn.execute("select sql from sqlite_master where type = 'index' and name = ?", (name,)).fetchone()
    if row and "owner_chat_id" in str(row[0]):
        return
    if row:  # pre multi-user definition
        conn.execute(f"drop index {name}")
    try:
        conn.execute(
            f"create unique index {name} "
            "on tracked_products(owner_chat_id, marketplace, external_id, lower(search_query)) "
            "where external_id != ''"
        )
    except sqlite3.IntegrityError:
        log.warning("Old duplicate queries prevent the unique index; remove them with /delete")


def _backfill_normalized_queries(conn: sqlite3.Connection) -> None:
    rows = conn.execute("select id, search_query, normalized_query from tracked_products").fetchall()
    changed = [
        (normalize_query(row["search_query"]), row["id"])
        for row in rows
        if row["normalized_query"] != normalize_query(row["search_query"])
    ]
    conn.executemany("update tracked_products set normalized_query = ? where id = ?", changed)


def ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    columns = {str(row["name"]) for row in conn.execute(f"pragma table_info({table})").fetchall()}
    if column not in columns:
        conn.execute(f"alter table {table} add column {column} {definition}")


def get_setting(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("select value from settings where key = ?", (key,)).fetchone()
    return str(row["value"]) if row else None


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "insert into settings(key, value) values(?, ?) "
        "on conflict(key) do update set value = excluded.value",
        (key, value),
    )
    conn.commit()


def delete_setting(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("delete from settings where key = ?", (key,))
    conn.commit()


def create_member_invite(conn: sqlite3.Connection, code: str) -> None:
    """Store a never-expiring, one-time invite without replacing other invites."""
    conn.execute("insert into member_invites(code) values (?)", (str(code),))
    conn.commit()


def consume_member_invite(conn: sqlite3.Connection, code: str, chat_id: int) -> bool:
    """Atomically claim an unused invite; returns False for invalid or used codes."""
    cursor = conn.execute(
        """
        update member_invites
        set used_at = current_timestamp,
            used_by_chat_id = ?
        where code = ? and used_at is null
        """,
        (int(chat_id), str(code)),
    )
    conn.commit()
    return cursor.rowcount > 0


def authorize_user(conn: sqlite3.Connection, chat_id: int, username: str = "", display_name: str = "") -> None:
    conn.execute(
        """
        insert into bot_users(chat_id, username, display_name, active)
        values (?, ?, ?, 1)
        on conflict(chat_id) do update set
          username = excluded.username,
          display_name = excluded.display_name,
          active = 1,
          updated_at = current_timestamp
        """,
        (int(chat_id), str(username or ""), str(display_name or "")),
    )
    conn.commit()


def get_authorized_user(conn: sqlite3.Connection, chat_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "select * from bot_users where chat_id = ? and active = 1",
        (int(chat_id),),
    ).fetchone()


def user_names(conn: sqlite3.Connection) -> dict[int, tuple[str, str]]:
    """(display_name, username) of every user ever connected (revoked users still own history)."""
    rows = conn.execute("select chat_id, username, display_name from bot_users").fetchall()
    return {
        int(row["chat_id"]): (str(row["display_name"] or ""), str(row["username"] or ""))
        for row in rows
    }


def user_labels(conn: sqlite3.Connection) -> dict[int, str]:
    return {
        chat_id: display_name or username or str(chat_id)
        for chat_id, (display_name, username) in user_names(conn).items()
    }


def active_authorized_users(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "select * from bot_users where active = 1 order by created_at, chat_id"
    ).fetchall()


def revoke_user(conn: sqlite3.Connection, chat_id: int) -> bool:
    cursor = conn.execute(
        "update bot_users set active = 0, updated_at = current_timestamp where chat_id = ? and active = 1",
        (int(chat_id),),
    )
    conn.commit()
    return cursor.rowcount > 0


def claim_unowned_targets(conn: sqlite3.Connection, owner_chat_id: int) -> None:
    conn.execute(
        "update tracked_products set owner_chat_id = ? where owner_chat_id = 0",
        (int(owner_chat_id),),
    )
    conn.commit()


def disable_targets_for_owner(
    conn: sqlite3.Connection,
    owner_chat_id: int,
    fallback_owner_chat_id: int | None = None,
) -> None:
    """Disable targets used only by owner_chat_id and revoke their shared access.

    If a target is also shared with another active user via user_target_access,
    keep it active and reassign ownership to another active user (or fallback_owner).
    """
    owner = int(owner_chat_id)
    with conn:
        conn.execute("delete from user_target_access where chat_id = ?", (owner,))
        owned_rows = conn.execute(
            "select id from tracked_products where owner_chat_id = ?",
            (owner,),
        ).fetchall()
        for row in owned_rows:
            target_id = int(row["id"])
            other = conn.execute(
                """
                select uta.chat_id
                from user_target_access uta
                join bot_users bu on bu.chat_id = uta.chat_id and bu.active = 1
                where uta.target_id = ? and uta.chat_id != ?
                order by uta.created_at, uta.chat_id
                limit 1
                """,
                (target_id, owner),
            ).fetchone()
            if other:
                new_owner = int(other["chat_id"])
                _reassign_target_owner_safe(conn, target_id, new_owner)
                continue
            conn.execute(
                """
                update tracked_products
                set active = 0,
                    updated_at = current_timestamp
                where id = ?
                """,
                (target_id,),
            )


def _reassign_target_owner_safe(conn: sqlite3.Connection, target_id: int, new_owner_chat_id: int) -> None:
    """Reassign owner_chat_id, falling back to shared owner 0 before deactivating on duplicate collision."""
    for candidate in (int(new_owner_chat_id), 0):
        try:
            conn.execute(
                """
                update tracked_products
                set owner_chat_id = ?,
                    updated_at = current_timestamp
                where id = ?
                """,
                (candidate, int(target_id)),
            )
            return
        except sqlite3.IntegrityError:
            continue
    log.warning(
        "Could not reassign target id=%s to owner=%s or shared owner 0 due to duplicate query; deactivating",
        target_id,
        new_owner_chat_id,
    )
    conn.execute(
        "update tracked_products set active = 0, updated_at = current_timestamp where id = ?",
        (int(target_id),),
    )


def targets_for_user(
    conn: sqlite3.Connection,
    chat_id: int,
    include_inactive: bool = False,
) -> list[ProductTarget]:
    """Return every target owned by or explicitly assigned to chat_id."""
    sql = """
        select distinct tp.*
        from tracked_products tp
        left join user_target_access uta
          on uta.target_id = tp.id and uta.chat_id = ?
        where (tp.owner_chat_id = ? or uta.chat_id is not null)
    """
    params: list[object] = [int(chat_id), int(chat_id)]
    if not include_inactive:
        sql += " and tp.active = 1"
    sql += " order by tp.id"
    return [row_to_target(row) for row in conn.execute(sql, params).fetchall()]


def user_has_target_access(conn: sqlite3.Connection, chat_id: int, target: ProductTarget) -> bool:
    if target.owner_chat_id == int(chat_id):
        return True
    if not target.id:
        return False
    row = conn.execute(
        "select 1 from user_target_access where chat_id = ? and target_id = ?",
        (int(chat_id), int(target.id)),
    ).fetchone()
    return row is not None


def target_shared_with_others(
    conn: sqlite3.Connection,
    target: ProductTarget,
    exclude_chat_id: int,
) -> bool:
    """True when another user (or admin) also owns or is subscribed to this target."""
    if not target.id:
        return False
    excluded = int(exclude_chat_id)
    if target.owner_chat_id not in {0, excluded}:
        return True
    row = conn.execute(
        """
        select 1
        from user_target_access uta
        join bot_users bu on bu.chat_id = uta.chat_id and bu.active = 1
        where uta.target_id = ? and uta.chat_id != ?
        limit 1
        """,
        (int(target.id), excluded),
    ).fetchone()
    return row is not None


def set_user_target_access(
    conn: sqlite3.Connection,
    chat_id: int,
    target_ids: list[int],
    fallback_owner_chat_id: int,
) -> list[int]:
    """Replace chat_id's accessible target list without duplicating tracked_products rows.

    Any targets previously owned by chat_id that are omitted from target_ids are
    reassigned to fallback_owner_chat_id (keeping them active and preserving history).
    """
    member = int(chat_id)
    fallback = int(fallback_owner_chat_id)
    ordered_ids = sorted({int(tid) for tid in target_ids})
    wanted = set(ordered_ids)

    with conn:
        conn.execute("delete from user_target_access where chat_id = ?", (member,))
        owned_rows = conn.execute(
            "select id from tracked_products where owner_chat_id = ? and active = 1",
            (member,),
        ).fetchall()
        for row in owned_rows:
            tid = int(row["id"])
            if tid not in wanted:
                _reassign_target_owner_safe(conn, tid, fallback)
        if ordered_ids:
            conn.executemany(
                "insert or ignore into user_target_access(chat_id, target_id) values (?, ?)",
                [(member, tid) for tid in ordered_ids],
            )
    return ordered_ids


def remove_user_target_access(
    conn: sqlite3.Connection,
    chat_id: int,
    target_id: int,
    fallback_owner_chat_id: int,
) -> None:
    """Remove a single target from chat_id without disabling it for other users."""
    member = int(chat_id)
    tid = int(target_id)
    with conn:
        conn.execute(
            "delete from user_target_access where chat_id = ? and target_id = ?",
            (member, tid),
        )
        row = conn.execute("select owner_chat_id from tracked_products where id = ?", (tid,)).fetchone()
        if row and int(row["owner_chat_id"] or 0) == member:
            other = conn.execute(
                """
                select uta.chat_id
                from user_target_access uta
                join bot_users bu on bu.chat_id = uta.chat_id and bu.active = 1
                where uta.target_id = ? and uta.chat_id != ?
                order by uta.created_at, uta.chat_id
                limit 1
                """,
                (tid, member),
            ).fetchone()
            new_owner = int(other["chat_id"]) if other else int(fallback_owner_chat_id)
            _reassign_target_owner_safe(conn, tid, new_owner)


def transfer_targets_between_owners(
    conn: sqlite3.Connection,
    source_chat_id: int,
    destination_chat_id: int,
) -> int:
    """Move every target to another user without changing target IDs or history."""

    source = int(source_chat_id)
    destination = int(destination_chat_id)
    if source == destination:
        raise ValueError("Источник и получатель должны быть разными пользователями.")

    destination_count = conn.execute(
        "select count(*) from tracked_products where owner_chat_id = ?",
        (destination,),
    ).fetchone()[0]
    if destination_count:
        raise ValueError("У получателя уже есть запросы.")

    with conn:
        cursor = conn.execute(
            """
            update tracked_products
            set owner_chat_id = ?, updated_at = current_timestamp
            where owner_chat_id = ?
            """,
            (destination, source),
        )
        conn.execute(
            "update or ignore user_target_access set chat_id = ? where chat_id = ?",
            (destination, source),
        )
        conn.execute("delete from user_target_access where chat_id = ?", (source,))
    return int(cursor.rowcount)


def row_to_target(row: sqlite3.Row) -> ProductTarget:
    return ProductTarget(
        id=int(row["id"]),
        owner_chat_id=int(row["owner_chat_id"] or 0),
        marketplace=str(row["marketplace"] or "wb"),
        external_id=str(row["external_id"] or ""),
        nm_id=int(row["nm_id"]) if row["nm_id"] is not None else None,
        sku=str(row["sku"] or ""),
        name=str(row["name"] or ""),
        search_query=str(row["search_query"] or ""),
        own_supplier_id=int(row["own_supplier_id"]) if row["own_supplier_id"] is not None else None,
        own_supplier_name=str(row["own_supplier_name"] or ""),
        note=str(row["note"] or ""),
        active=bool(row["active"]),
    )


def active_targets(
    conn: sqlite3.Connection,
    include_inactive: bool = False,
    owner_chat_id: int | None = None,
) -> list[ProductTarget]:
    sql = "select * from tracked_products"
    clauses: list[str] = []
    params: list[object] = []
    if not include_inactive:
        clauses.append("active = 1")
    if owner_chat_id is not None:
        clauses.append("owner_chat_id = ?")
        params.append(int(owner_chat_id))
    if clauses:
        sql += " where " + " and ".join(clauses)
    sql += " order by id"
    return [row_to_target(row) for row in conn.execute(sql, params).fetchall()]


def get_target_by_id(conn: sqlite3.Connection, target_id: int) -> ProductTarget | None:
    row = conn.execute("select * from tracked_products where id = ?", (target_id,)).fetchone()
    return row_to_target(row) if row else None


def get_target_by_nm_id(conn: sqlite3.Connection, nm_id: int) -> ProductTarget | None:
    row = conn.execute(
        "select * from tracked_products where marketplace = 'wb' and nm_id = ? order by id limit 1",
        (nm_id,),
    ).fetchone()
    return row_to_target(row) if row else None


def get_target_by_external_id(
    conn: sqlite3.Connection,
    marketplace: str,
    external_id: str,
) -> ProductTarget | None:
    row = conn.execute(
        "select * from tracked_products where marketplace = ? and external_id = ? order by id limit 1",
        (marketplace, str(external_id)),
    ).fetchone()
    return row_to_target(row) if row else None


def get_target_by_sku(conn: sqlite3.Connection, sku: str) -> ProductTarget | None:
    row = conn.execute("select * from tracked_products where sku = ?", (sku,)).fetchone()
    return row_to_target(row) if row else None


def set_target_active(conn: sqlite3.Connection, target_id: int, active: bool) -> ProductTarget | None:
    conn.execute(
        """
        update tracked_products
        set active = ?,
            updated_at = current_timestamp
        where id = ?
        """,
        (1 if active else 0, target_id),
    )
    conn.commit()
    return get_target_by_id(conn, target_id)


def _existing_target_id(conn: sqlite3.Connection, target: ProductTarget) -> int | None:
    if target.id:
        return target.id
    same_query = conn.execute(
        "select * from tracked_products "
        "where owner_chat_id = ? and marketplace = ? and normalized_query = ?",
        (target.owner_chat_id, target.marketplace, normalize_query(target.search_query)),
    ).fetchall()

    matchers = []
    if target.external_id:
        matchers.append(lambda row: row["external_id"] == target.external_id)
    if target.marketplace == "wb" and target.nm_id:
        matchers.append(lambda row: row["nm_id"] == target.nm_id)
    if target.sku:
        matchers.append(lambda row: row["sku"] == target.sku)
    if not target.external_id and not target.nm_id and target.search_query:
        supplier = normalize_query(target.own_supplier_name)
        matchers.append(lambda row: normalize_query(row["own_supplier_name"]) == supplier)

    # Databases may already hold duplicates. Pick the row whose text is closest,
    # so that rewriting its query cannot collide with a sibling in the unique index.
    def preference(row: sqlite3.Row) -> tuple[bool, bool, bool, int]:
        stored = str(row["search_query"])
        return (
            stored != target.search_query,
            stored.encode().lower() != target.search_query.encode().lower(),
            not row["active"],
            int(row["id"]),
        )

    for matches in matchers:
        found = [row for row in same_query if matches(row)]
        if found:
            return int(min(found, key=preference)["id"])
    return None


def duplicate_target_groups(targets: list[ProductTarget]) -> list[list[ProductTarget]]:
    """Records that watch the same card with the same query (any owner)."""
    groups: dict[tuple[str, str, str], list[ProductTarget]] = {}
    for target in targets:
        card = target.product_id() or normalize_query(target.own_supplier_name)
        key = (target.marketplace, card, normalize_query(target.search_query))
        groups.setdefault(key, []).append(target)
    return [group for group in groups.values() if len(group) > 1]


def upsert_target(conn: sqlite3.Connection, target: ProductTarget) -> ProductTarget:
    existing_id = _existing_target_id(conn, target)
    default_name = (
        f"Яндекс Маркет {target.external_id}"
        if target.marketplace == "ym" and target.external_id
        else f"WB {target.nm_id}"
        if target.nm_id
        else target.search_query
    )
    values = (
        target.owner_chat_id,
        target.marketplace,
        target.external_id or (str(target.nm_id) if target.marketplace == "wb" and target.nm_id else ""),
        target.nm_id,
        target.sku or (str(target.nm_id) if target.nm_id else ""),
        target.name or default_name,
        target.search_query,
        target.own_supplier_id,
        target.own_supplier_name,
        target.note,
        1 if target.active else 0,
        normalize_query(target.search_query),
    )
    if existing_id:
        conn.execute(
            """
            update tracked_products
            set owner_chat_id = ?,
                marketplace = ?,
                external_id = ?,
                nm_id = ?,
                sku = ?,
                name = ?,
                search_query = ?,
                own_supplier_id = ?,
                own_supplier_name = ?,
                note = ?,
                active = ?,
                normalized_query = ?,
                updated_at = current_timestamp
            where id = ?
            """,
            values + (existing_id,),
        )
        conn.commit()
        saved = get_target_by_id(conn, existing_id)
        assert saved is not None
        return saved

    cursor = conn.execute(
        """
        insert into tracked_products(
          owner_chat_id, marketplace, external_id, nm_id, sku, name, search_query,
          own_supplier_id, own_supplier_name, note, active, normalized_query
        ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        values,
    )
    conn.commit()
    saved = get_target_by_id(conn, int(cursor.lastrowid))
    assert saved is not None
    return saved


def save_position_check(conn: sqlite3.Connection, analysis: PositionAnalysis, check_source: str = "manual") -> int:
    """Store a check; returns 0 for an incomplete one, which must not show as "not found"."""
    if analysis.incomplete:
        return 0
    if not analysis.target.id:
        saved = upsert_target(conn, analysis.target)
        analysis = analysis.with_target(saved)
    cursor = conn.execute(
        """
        insert into position_checks(
          product_id, query, checked_at, own_position, match_reason,
          pages_checked, top_json, own_item_json, warnings_json, check_source
        ) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            analysis.target.id,
            analysis.query,
            analysis.checked_at,
            analysis.own_position,
            analysis.match_reason,
            analysis.pages_checked,
            json.dumps([asdict(item) for item in analysis.top_items], ensure_ascii=False),
            json.dumps(asdict(analysis.own_item), ensure_ascii=False) if analysis.own_item else None,
            json.dumps(analysis.warnings, ensure_ascii=False),
            normalize_check_source(check_source),
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def normalize_check_source(value: str) -> str:
    return "auto" if str(value or "").strip().lower() == "auto" else "manual"


def latest_checks(conn: sqlite3.Connection, limit: int = 20) -> list[sqlite3.Row]:
    return conn.execute(
        """
        select pc.*, tp.nm_id, tp.search_query
        from position_checks pc
        join tracked_products tp on tp.id = pc.product_id
        order by datetime(pc.checked_at) desc, pc.id desc
        limit ?
        """,
        (limit,),
    ).fetchall()


def position_checks_for_target(conn: sqlite3.Connection, target_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """
        select *
        from position_checks
        where product_id = ?
        order by checked_at, id
        """,
        (target_id,),
    ).fetchall()
