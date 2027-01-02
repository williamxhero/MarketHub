from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import psycopg
from fastapi import HTTPException
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from services.stock_catalog_candidate import (
    CatalogCandidateRejected,
    StockCatalogCandidate,
    build_current_stock_catalog_candidate,
)
from services.stock_name_history_publication import (
    DDL as _STOCK_NAME_HISTORY_DDL,
)
from services.stock_name_history_publication import (
    publish_stock_name_history_snapshot,
    verify_published_name_history,
)

RETAIN_HEALTHY_VERSION_FOR_HOURS = 24
KNOWN_DIRTY_DATA_VERSION = "mhf-v1-02f1aa9d6e2eb0553d88c53e0d0023a070a786e94896a66fb4696e407a00065f"
_DATA_VERSION = re.compile(r"^mhf-v1-[0-9a-f]{64}$")
_LIVE_CATALOG_PREFIX = "mhc-live-v2-"
CATALOG_PROJECTION_SUFFIX = ":shsz-v1"


def stock_catalog_read_version(market_version: str) -> str:
    """Give the public catalog projection an identity separate from stored bytes."""
    return market_version + CATALOG_PROJECTION_SUFFIX if market_version else ""


def is_stock_catalog_projection(version: str) -> bool:
    return version.endswith(CATALOG_PROJECTION_SUFFIX) and bool(
        _DATA_VERSION.fullmatch(version.removesuffix(CATALOG_PROJECTION_SUFFIX))
    )


_LIVE_CATALOG_PROVIDER = "exchange_catalog_live_v2"
LIVE_CALENDAR_APPROVAL_FORMAT = "markethub-live-stock-catalog-approval-v3"

_DDL = """
create schema if not exists readmodel;
create schema if not exists audit;
create table if not exists readmodel.stock_catalog_version (
    catalog_version text primary key check (catalog_version ~ '^mhc-v1-[0-9a-f]{64}$'),
    content_sha256 text not null unique check (content_sha256 ~ '^[0-9a-f]{64}$'),
    authority_input_id text not null check (authority_input_id ~ '^[0-9a-f]{64}$'),
    authority_content_sha256 text not null check (authority_content_sha256 ~ '^[0-9a-f]{64}$'),
    authority_provider text not null
        constraint stock_catalog_authority_provider_check check (btrim(authority_provider) <> ''),
    source_refreshed_at_utc timestamp with time zone not null,
    fresh_through date not null,
    provisional_count integer not null check (provisional_count >= 0),
    conflict_count integer not null check (conflict_count = 0),
    row_count integer not null check (row_count > 0),
    status text not null check (status in ('healthy','quarantined')),
    created_at_utc timestamp with time zone not null default clock_timestamp()
);
create table if not exists readmodel.stock_catalog_item (
    catalog_version text not null references readmodel.stock_catalog_version(catalog_version),
    code text not null check (code ~ '^[0-9]{6}$'),
    name text not null check (btrim(name) <> ''),
    exchange text not null,
    market text not null,
    list_status text not null check (list_status in ('L','P','D')),
    list_date date,
    delist_date date,
    industry text not null default '',
    listing_board text not null default '',
    area text not null default '',
    primary key (catalog_version,code),
    check (list_status <> 'D' or delist_date is not null)
);
create index if not exists stock_catalog_item_page_idx
    on readmodel.stock_catalog_item(catalog_version,code,exchange);
do $$
declare
    constraint_name text;
begin
    -- Older deployments created a fixed-provider check, sometimes with a custom name.
    -- Match only the old text equality. Keep compound checks and allowlists.
    for constraint_name in
        select conname
        from pg_constraint
        where conrelid = 'readmodel.stock_catalog_version'::regclass
          and contype = 'c'
          and pg_get_expr(conbin, conrelid) in (
              '(authority_provider = ''tushare''::text)',
              '(''tushare''::text = authority_provider)'
          )
    loop
        execute format(
            'alter table readmodel.stock_catalog_version drop constraint %I',
            constraint_name
        );
    end loop;
    if not exists (
        select 1 from pg_constraint
        where conrelid = 'readmodel.stock_catalog_version'::regclass
          and conname = 'stock_catalog_authority_provider_check'
    ) then
        alter table readmodel.stock_catalog_version
            add constraint stock_catalog_authority_provider_check
            check (btrim(authority_provider) <> '');
    end if;
end $$;
create table if not exists readmodel.stock_catalog_current (
    singleton boolean primary key default true check (singleton),
    catalog_version text not null references readmodel.stock_catalog_version(catalog_version),
    activated_at_utc timestamp with time zone not null default clock_timestamp()
);
create table if not exists readmodel.stock_catalog_data_version (
    data_version text primary key,
    catalog_version text references readmodel.stock_catalog_version(catalog_version),
    status text not null check (status in ('healthy','quarantined')),
    serve_until_utc timestamp with time zone not null,
    reason text not null default '',
    created_at_utc timestamp with time zone not null default clock_timestamp(),
    check (
        (status = 'healthy' and catalog_version is not null)
        or (status = 'quarantined' and catalog_version is null)
    )
);
create index if not exists stock_catalog_data_version_retention_idx
    on readmodel.stock_catalog_data_version(status,serve_until_utc);
create table if not exists audit.stock_catalog_publication_attempt (
    attempt_id bigserial primary key,
    catalog_version text not null,
    content_sha256 text not null,
    authority_input_id text not null,
    authority_content_sha256 text not null,
    fresh_through date,
    source_refreshed_at_utc timestamp with time zone,
    candidate_count integer not null check (candidate_count >= 0),
    provisional_count integer not null check (provisional_count >= 0),
    conflict_count integer not null check (conflict_count >= 0),
    name_gate_passed boolean not null,
    prior_catalog_version text not null default '',
    result text not null check (result in ('published','rejected')),
    reason text not null default '',
    created_at_utc timestamp with time zone not null default clock_timestamp()
);
""" + _STOCK_NAME_HISTORY_DDL

_PUBLICATION_RELATIONS = (
    "readmodel.stock_catalog_version",
    "readmodel.stock_catalog_item",
    "readmodel.stock_catalog_current",
    "readmodel.stock_catalog_data_version",
    "audit.stock_catalog_publication_attempt",
    "readmodel.stock_name_history_version",
    "readmodel.stock_name_history_item",
)
_PUBLICATION_INDEXES = {
    "stock_catalog_item_page_idx": (
        "stock_catalog_item",
        ["catalog_version", "code", "exchange"],
    ),
    "stock_catalog_data_version_retention_idx": (
        "stock_catalog_data_version",
        ["status", "serve_until_utc"],
    ),
    "stock_name_history_item_page_idx": (
        "stock_name_history_item",
        ["catalog_version", "code", "start_date", "end_date", "name", "market"],
    ),
}
_PUBLICATION_CONSTRAINTS = {
    ("audit.stock_catalog_publication_attempt", "stock_catalog_publication_attempt_candidate_count_check"):
        "CHECK ((candidate_count >= 0))",
    ("audit.stock_catalog_publication_attempt", "stock_catalog_publication_attempt_conflict_count_check"):
        "CHECK ((conflict_count >= 0))",
    ("audit.stock_catalog_publication_attempt", "stock_catalog_publication_attempt_provisional_count_check"):
        "CHECK ((provisional_count >= 0))",
    ("audit.stock_catalog_publication_attempt", "stock_catalog_publication_attempt_result_check"):
        "CHECK ((result = ANY (ARRAY['published'::text, 'rejected'::text])))",
    ("audit.stock_catalog_publication_attempt", "stock_catalog_publication_attempt_pkey"):
        "PRIMARY KEY (attempt_id)",
    ("readmodel.stock_catalog_current", "stock_catalog_current_singleton_check"):
        "CHECK (singleton)",
    ("readmodel.stock_catalog_current", "stock_catalog_current_catalog_version_fkey"):
        "FOREIGN KEY (catalog_version) REFERENCES readmodel.stock_catalog_version(catalog_version)",
    ("readmodel.stock_catalog_current", "stock_catalog_current_pkey"):
        "PRIMARY KEY (singleton)",
    ("readmodel.stock_catalog_data_version", "stock_catalog_data_version_check"):
        "CHECK ((((status = 'healthy'::text) AND (catalog_version IS NOT NULL)) OR ((status = 'quarantined'::text) AND (catalog_version IS NULL))))",
    ("readmodel.stock_catalog_data_version", "stock_catalog_data_version_status_check"):
        "CHECK ((status = ANY (ARRAY['healthy'::text, 'quarantined'::text])))",
    ("readmodel.stock_catalog_data_version", "stock_catalog_data_version_catalog_version_fkey"):
        "FOREIGN KEY (catalog_version) REFERENCES readmodel.stock_catalog_version(catalog_version)",
    ("readmodel.stock_catalog_data_version", "stock_catalog_data_version_pkey"):
        "PRIMARY KEY (data_version)",
    ("readmodel.stock_catalog_item", "stock_catalog_item_check"):
        "CHECK (((list_status <> 'D'::text) OR (delist_date IS NOT NULL)))",
    ("readmodel.stock_catalog_item", "stock_catalog_item_code_check"):
        "CHECK ((code ~ '^[0-9]{6}$'::text))",
    ("readmodel.stock_catalog_item", "stock_catalog_item_list_status_check"):
        "CHECK ((list_status = ANY (ARRAY['L'::text, 'P'::text, 'D'::text])))",
    ("readmodel.stock_catalog_item", "stock_catalog_item_name_check"):
        "CHECK ((btrim(name) <> ''::text))",
    ("readmodel.stock_catalog_item", "stock_catalog_item_catalog_version_fkey"):
        "FOREIGN KEY (catalog_version) REFERENCES readmodel.stock_catalog_version(catalog_version)",
    ("readmodel.stock_catalog_item", "stock_catalog_item_pkey"):
        "PRIMARY KEY (catalog_version, code)",
    ("readmodel.stock_catalog_version", "stock_catalog_authority_provider_check"):
        "CHECK ((btrim(authority_provider) <> ''::text))",
    ("readmodel.stock_catalog_version", "stock_catalog_version_authority_content_sha256_check"):
        "CHECK ((authority_content_sha256 ~ '^[0-9a-f]{64}$'::text))",
    ("readmodel.stock_catalog_version", "stock_catalog_version_authority_input_id_check"):
        "CHECK ((authority_input_id ~ '^[0-9a-f]{64}$'::text))",
    ("readmodel.stock_catalog_version", "stock_catalog_version_catalog_version_check"):
        "CHECK ((catalog_version ~ '^mhc-v1-[0-9a-f]{64}$'::text))",
    ("readmodel.stock_catalog_version", "stock_catalog_version_conflict_count_check"):
        "CHECK ((conflict_count = 0))",
    ("readmodel.stock_catalog_version", "stock_catalog_version_content_sha256_check"):
        "CHECK ((content_sha256 ~ '^[0-9a-f]{64}$'::text))",
    ("readmodel.stock_catalog_version", "stock_catalog_version_provisional_count_check"):
        "CHECK ((provisional_count >= 0))",
    ("readmodel.stock_catalog_version", "stock_catalog_version_row_count_check"):
        "CHECK ((row_count > 0))",
    ("readmodel.stock_catalog_version", "stock_catalog_version_status_check"):
        "CHECK ((status = ANY (ARRAY['healthy'::text, 'quarantined'::text])))",
    ("readmodel.stock_catalog_version", "stock_catalog_version_pkey"):
        "PRIMARY KEY (catalog_version)",
    ("readmodel.stock_catalog_version", "stock_catalog_version_content_sha256_key"):
        "UNIQUE (content_sha256)",
    ("readmodel.stock_name_history_item", "stock_name_history_item_check"):
        "CHECK (((end_date IS NULL) OR (end_date >= start_date)))",
    ("readmodel.stock_name_history_item", "stock_name_history_item_code_check"):
        "CHECK ((code ~ '^[0-9]{6}$'::text))",
    ("readmodel.stock_name_history_item", "stock_name_history_item_name_check"):
        "CHECK ((btrim(name) <> ''::text))",
    ("readmodel.stock_name_history_item", "stock_name_history_item_catalog_version_code_fkey"):
        "FOREIGN KEY (catalog_version, code) REFERENCES readmodel.stock_catalog_item(catalog_version, code)",
    ("readmodel.stock_name_history_item", "stock_name_history_item_catalog_version_fkey"):
        "FOREIGN KEY (catalog_version) REFERENCES readmodel.stock_name_history_version(catalog_version)",
    ("readmodel.stock_name_history_item", "stock_name_history_item_pkey"):
        "PRIMARY KEY (catalog_version, market, code, name, start_date)",
    ("readmodel.stock_name_history_version", "stock_name_history_version_catalog_row_count_check"):
        "CHECK ((catalog_row_count > 0))",
    ("readmodel.stock_name_history_version", "stock_name_history_version_check"):
        "CHECK ((distinct_code_count <= row_count))",
    ("readmodel.stock_name_history_version", "stock_name_history_version_check1"):
        "CHECK ((distinct_code_count <= catalog_row_count))",
    ("readmodel.stock_name_history_version", "stock_name_history_version_check2"):
        "CHECK ((source_row_count = (row_count + excluded_row_count)))",
    ("readmodel.stock_name_history_version", "stock_name_history_version_content_sha256_check"):
        "CHECK ((content_sha256 ~ '^[0-9a-f]{64}$'::text))",
    ("readmodel.stock_name_history_version", "stock_name_history_version_distinct_code_count_check"):
        "CHECK ((distinct_code_count >= 0))",
    ("readmodel.stock_name_history_version", "stock_name_history_version_excluded_content_sha256_check"):
        "CHECK ((excluded_content_sha256 ~ '^[0-9a-f]{64}$'::text))",
    ("readmodel.stock_name_history_version", "stock_name_history_version_excluded_row_count_check"):
        "CHECK ((excluded_row_count >= 0))",
    ("readmodel.stock_name_history_version", "stock_name_history_version_row_count_check"):
        "CHECK ((row_count >= 0))",
    ("readmodel.stock_name_history_version", "stock_name_history_version_source_row_count_check"):
        "CHECK ((source_row_count >= 0))",
    ("readmodel.stock_name_history_version", "stock_name_history_version_status_check"):
        "CHECK ((status = ANY (ARRAY['healthy'::text, 'quarantined'::text])))",
    ("readmodel.stock_name_history_version", "stock_name_history_version_catalog_version_fkey"):
        "FOREIGN KEY (catalog_version) REFERENCES readmodel.stock_catalog_version(catalog_version)",
    ("readmodel.stock_name_history_version", "stock_name_history_version_pkey"):
        "PRIMARY KEY (catalog_version)",
}
_PUBLICATION_LIVE_CONSTRAINTS = {
    ("readmodel.stock_catalog_current", "stock_catalog_current_live_admission_fk"):
        "FOREIGN KEY (live_admission_version) REFERENCES readmodel.stock_catalog_live_admission(catalog_version)",
    ("readmodel.stock_catalog_current", "stock_catalog_current_live_version_check"):
        "CHECK (((catalog_version ~ '^mhc-v1-[0-9a-f]{64}$'::text) OR (catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$'::text)))",
    ("readmodel.stock_catalog_data_version", "stock_catalog_data_version_live_catalog_check"):
        "CHECK (((catalog_version IS NULL) OR (catalog_version ~ '^mhc-v1-[0-9a-f]{64}$'::text) OR (catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$'::text)))",
    ("readmodel.stock_catalog_data_version", "stock_catalog_mapping_live_admission_fk"):
        "FOREIGN KEY (live_admission_version) REFERENCES readmodel.stock_catalog_live_admission(catalog_version)",
    ("readmodel.stock_catalog_item", "stock_catalog_item_live_exchange_check"):
        "CHECK (((catalog_version !~ '^mhc-live-v2-[0-9a-f]{64}$'::text) OR (exchange = ANY (ARRAY['SHSE'::text, 'SZSE'::text]))))",
    ("readmodel.stock_catalog_version", "stock_catalog_version_live_admitted_check"):
        "CHECK (((NOT live_admitted) OR (catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$'::text)))",
    ("readmodel.stock_catalog_version", "stock_catalog_version_provenance_check"):
        "CHECK ((((authority_provider = 'tushare'::text) AND (catalog_version ~ '^mhc-v1-[0-9a-f]{64}$'::text)) OR ((authority_provider = 'exchange_catalog_v2'::text) AND (catalog_version ~ '^mhc-v2-[0-9a-f]{64}$'::text)) OR ((authority_provider = 'exchange_catalog_live_v2'::text) AND (catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$'::text))))",
}
_DATED_PROVENANCE_CHECK = (
    "CHECK ((((authority_provider = 'tushare'::text) AND "
    "(catalog_version ~ '^mhc-v1-[0-9a-f]{64}$'::text)) OR "
    "((authority_provider = 'exchange_catalog_v2'::text) AND "
    "(catalog_version ~ '^mhc-v2-[0-9a-f]{64}$'::text))))"
)
_PUBLICATION_DATED_CONSTRAINTS = {
    ("readmodel.stock_catalog_current", "stock_catalog_current_live_version_check"):
        "CHECK ((catalog_version ~ '^mhc-v1-[0-9a-f]{64}$'::text))",
    ("readmodel.stock_catalog_data_version", "stock_catalog_data_version_live_catalog_check"):
        "CHECK (((catalog_version IS NULL) OR (catalog_version ~ '^mhc-v1-[0-9a-f]{64}$'::text)))",
    ("readmodel.stock_catalog_version", "stock_catalog_version_provenance_check"):
        _DATED_PROVENANCE_CHECK,
}
_CATALOG_VERSION_CHECK = (
    "readmodel.stock_catalog_version",
    "stock_catalog_version_catalog_version_check",
)
_SCHEMA_STATE_SQL = """
select
    (
        pg_catalog.to_regclass('readmodel.stock_catalog_version') is not null
        and pg_catalog.to_regclass('readmodel.stock_catalog_item') is not null
        and pg_catalog.to_regclass('readmodel.stock_catalog_current') is not null
        and pg_catalog.to_regclass('readmodel.stock_catalog_data_version') is not null
        and pg_catalog.to_regclass('audit.stock_catalog_publication_attempt') is not null
        and pg_catalog.to_regclass('readmodel.stock_name_history_version') is not null
        and pg_catalog.to_regclass('readmodel.stock_name_history_item') is not null
    ) as installed,
    case
        when pg_catalog.to_regnamespace('readmodel') is null
          or pg_catalog.to_regnamespace('audit') is null
        then pg_catalog.has_database_privilege(current_database(), 'CREATE')
        else pg_catalog.has_schema_privilege('readmodel', 'CREATE')
         and pg_catalog.has_schema_privilege('audit', 'CREATE')
    end as can_create
"""


def _connect() -> psycopg.Connection[Any]:
    return psycopg.connect(
        host=os.environ["MARKETHUB_DB_HOST"],
        port=int(os.environ["MARKETHUB_DB_PORT"]),
        dbname=os.environ["MARKETHUB_DB_NAME"],
        user=os.environ["MARKETHUB_DB_USER"],
        password=os.environ["MARKETHUB_DB_PASSWORD"],
        connect_timeout=10,
        row_factory=dict_row,
        application_name="markethub-stock-catalog-publication",
    )


@dataclass(frozen=True)
class CatalogPublicationResult:
    catalog_version: str
    previous_catalog_version: str
    data_version: str
    row_count: int


@dataclass(frozen=True)
class CatalogCurrentVersion:
    catalog_version: str
    activated_at_utc: str


@dataclass(frozen=True)
class ResolvedCatalogVersion:
    data_version: str
    catalog_version: str


@dataclass(frozen=True)
class CatalogPublicationReadiness:
    registry_active: bool
    current: CatalogCurrentVersion | None


def catalog_unavailable() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={
            "code": "CATALOG_UNAVAILABLE",
            "message": "权威股票目录尚无健康版本，拒绝广告 data_version",
        },
    )


@contextmanager
def _catalog_read_connection(connection_factory: Callable[[], Any]) -> Iterator[Any]:
    try:
        with connection_factory() as connection:
            yield connection
    except psycopg.errors.UndefinedTable as error:
        raise catalog_unavailable() from error


def catalog_publication_readiness(
    *,
    connection_factory: Callable[[], Any] = _connect,
) -> CatalogPublicationReadiness:
    """Identify migration activation separately from an empty current pointer.

    An unconfigured local process keeps the legacy reader for development.
    A process configured for the MarketHub database treats a missing registry
    exactly like an empty registry: it is not ready and never falls back to a
    live source read.
    """
    try:
        connection = connection_factory()
    except KeyError:
        return CatalogPublicationReadiness(registry_active=False, current=None)
    try:
        with connection:
            row = connection.execute(
                "select current.catalog_version,current.activated_at_utc::text as activated_at_utc "
                + "from only readmodel.stock_catalog_current current "
                + "join only readmodel.stock_catalog_version version on version.catalog_version=current.catalog_version "
                + "where current.singleton=true and version.status='healthy'"
                + " and to_regclass('readmodel.stock_catalog_item') is not null"
                + " and to_regclass('readmodel.stock_catalog_data_version') is not null"
            ).fetchone()
    except psycopg.errors.UndefinedTable:
        row = None
    if row is None:
        return CatalogPublicationReadiness(registry_active=True, current=None)
    return CatalogPublicationReadiness(
        registry_active=True,
        current=CatalogCurrentVersion(str(row["catalog_version"]), str(row["activated_at_utc"])),
    )


def current_stock_catalog_version(
    *,
    connection_factory: Callable[[], Any] = _connect,
) -> CatalogCurrentVersion | None:
    """Return only an integrity-validated current snapshot, never a fallback."""
    with connection_factory() as connection:
        row = connection.execute(
            "select current.catalog_version,current.activated_at_utc::text as activated_at_utc "
            "from only readmodel.stock_catalog_current current "
            "join only readmodel.stock_catalog_version version "
            "on version.catalog_version=current.catalog_version "
            "where current.singleton=true and version.status='healthy'"
        ).fetchone()
    if row is None:
        return None
    return CatalogCurrentVersion(str(row["catalog_version"]), str(row["activated_at_utc"]))


def _schema_flag(row: Any, key: str, index: int) -> bool | None:
    if row is None:
        return None
    if isinstance(row, dict):
        value = row.get(key)
    elif isinstance(row, (tuple, list)) and len(row) > index:
        value = row[index]
    else:
        value = None
    return None if value is None else bool(value)


def _verify_installed_publication_schema(connection: psycopg.Connection[Any]) -> None:
    missing = connection.execute(
        """
        select name
        from pg_catalog.unnest(%s::text[]) as required(name)
        where pg_catalog.to_regclass(name) is null
        """,
        (list(_PUBLICATION_RELATIONS),),
    ).fetchall()
    if missing:
        raise CatalogCandidateRejected("installed catalog schema is incomplete")
    constraints = connection.execute(
        """
        select n.nspname || '.' || rel.relname as relation,
               con.conname as constraint_name,
               pg_catalog.pg_get_constraintdef(con.oid) as definition,
               con.convalidated as validated
        from pg_catalog.pg_constraint con
        join pg_catalog.pg_class rel on rel.oid = con.conrelid
        join pg_catalog.pg_namespace n on n.oid = rel.relnamespace
        where n.nspname || '.' || rel.relname = any(%s)
          and con.contype in ('c', 'p', 'f', 'u')
        """,
        (list(_PUBLICATION_RELATIONS),),
    ).fetchall()
    actual_constraints: dict[tuple[str, str], tuple[str, bool]] = {}
    for row in constraints:
        if isinstance(row, dict):
            actual_constraints[(str(row["relation"]), str(row["constraint_name"]))] = (
                str(row["definition"]),
                bool(row["validated"]),
            )
        else:
            actual_constraints[(str(row[0]), str(row[1]))] = (str(row[2]), bool(row[3]))
    schema_row = connection.execute(
        """
        select
            pg_catalog.to_regclass('readmodel.stock_catalog_live_admission') is not null as live_installed,
            pg_catalog.to_regclass('readmodel.stock_catalog_dated_rehearsal') is not null as dated_installed
        """
    ).fetchone()
    live_installed = bool(_schema_flag(schema_row, "live_installed", 0))
    dated_installed = bool(_schema_flag(schema_row, "dated_installed", 1))
    upgraded = live_installed or dated_installed
    required = {
        key: definition
        for key, definition in _PUBLICATION_CONSTRAINTS.items()
        if not upgraded or key != _CATALOG_VERSION_CHECK
    }
    if live_installed:
        required.update(_PUBLICATION_LIVE_CONSTRAINTS)
    elif dated_installed:
        required.update(_PUBLICATION_DATED_CONSTRAINTS)
    identity_ok = actual_constraints.get(_CATALOG_VERSION_CHECK) == (
        _PUBLICATION_CONSTRAINTS[_CATALOG_VERSION_CHECK],
        True,
    ) or actual_constraints.get(
        ("readmodel.stock_catalog_version", "stock_catalog_version_provenance_check")
    ) in {
        (_DATED_PROVENANCE_CHECK, True),
        (
            _PUBLICATION_LIVE_CONSTRAINTS[
                ("readmodel.stock_catalog_version", "stock_catalog_version_provenance_check")
            ],
            True,
        ),
    }
    if not identity_ok or any(
        actual_constraints.get(key) != (definition, True)
        for key, definition in required.items()
    ):
        raise CatalogCandidateRejected(
            "installed catalog requires the publication constraints"
        )
    indexes = connection.execute(
        """
        select idx.relname as index_name,
               tbl.relname as table_name,
               array(
                   select pg_catalog.pg_get_indexdef(idx.oid, pos, false)
                   from pg_catalog.generate_series(1, i.indnatts) as pos
                   order by pos
               ) as columns
        from pg_catalog.pg_index i
        join pg_catalog.pg_class idx on idx.oid = i.indexrelid
        join pg_catalog.pg_class tbl on tbl.oid = i.indrelid
        join pg_catalog.pg_am am on am.oid = idx.relam
        where idx.relnamespace = 'readmodel'::regnamespace
          and idx.relname = any(%s)
          and am.amname = 'btree'
          and i.indisvalid and i.indisready and i.indpred is null and i.indexprs is null
          and i.indnkeyatts = i.indnatts and not i.indisunique
        """,
        (list(_PUBLICATION_INDEXES),),
    ).fetchall()
    actual: dict[str, tuple[str, list[str]]] = {}
    for row in indexes:
        if isinstance(row, dict):
            actual[str(row["index_name"])] = (str(row["table_name"]), list(row["columns"]))
        else:
            actual[str(row[0])] = (str(row[1]), list(row[2]))
    if actual != {
        name: (table, columns) for name, (table, columns) in _PUBLICATION_INDEXES.items()
    }:
        raise CatalogCandidateRejected("installed catalog requires the publication indexes")


def _prepare_publication(connection: psycopg.Connection[Any]) -> None:
    # Serialize even the first registry creation, including rejected attempts.
    connection.execute(
        "select pg_advisory_xact_lock(hashtext('markethub:stock-catalog-publication'))"
    )
    state = connection.execute(_SCHEMA_STATE_SQL).fetchone()
    installed = _schema_flag(state, "installed", 0)
    can_create = _schema_flag(state, "can_create", 1)
    if installed is None and can_create is None:
        # Unit-test doubles that only record SQL keep the historical bootstrap path.
        connection.execute(_DDL)
        return
    if installed:
        try:
            _verify_installed_publication_schema(connection)
            return
        except CatalogCandidateRejected:
            if not can_create:
                raise
    elif not can_create:
        raise CatalogCandidateRejected(
            "catalog publication schema is not installed; CREATE is required to bootstrap"
        )
    connection.execute(_DDL)
    _verify_installed_publication_schema(connection)


def _record_candidate_rejection(
    reason: str,
    *,
    connection_factory: Callable[[], Any],
) -> None:
    """Persist a failed refresh attempt without mutating any serving state.

    Validation can fail before source evidence is safe to normalize.  The
    nullable evidence columns intentionally distinguish that case from a
    successfully built candidate that was later rejected by publication.
    """
    with connection_factory() as connection:
        _prepare_publication(connection)
        current = connection.execute(
            "select catalog_version from only readmodel.stock_catalog_current where singleton=true"
        ).fetchone()
        previous_version = "" if current is None else str(current["catalog_version"])
        connection.execute(
            "insert into audit.stock_catalog_publication_attempt("
            "catalog_version,content_sha256,authority_input_id,authority_content_sha256,fresh_through,"
            "source_refreshed_at_utc,candidate_count,provisional_count,conflict_count,name_gate_passed,"
            "prior_catalog_version,result,reason) "
            "values('','','','',null,null,0,0,0,false,%s,'rejected',%s)",
            (previous_version, reason),
        )


def refresh_stock_catalog_publication(
    *,
    candidate_connection_factory: Callable[[], Any] | None = None,
    publication_connection_factory: Callable[[], Any] | None = None,
) -> CatalogPublicationResult:
    """Build and publish the latest authority-backed snapshot as one release action."""
    publication_factory = (
        _connect if publication_connection_factory is None else publication_connection_factory
    )
    try:
        candidate = build_current_stock_catalog_candidate(
            connection_factory=_connect
            if candidate_connection_factory is None
            else candidate_connection_factory
        )
    except CatalogCandidateRejected as error:
        _record_candidate_rejection(str(error), connection_factory=publication_factory)
        raise
    return publish_stock_catalog_candidate(
        candidate,
        connection_factory=publication_factory,
    )


def _retain_healthy_mapping(
    connection: psycopg.Connection[Any], data_version: str, catalog_version: str
) -> bool:
    # Check at conflict time: a concurrent quarantine wins even after a reader's lookup.
    row = connection.execute(
        "insert into readmodel.stock_catalog_data_version as mapping("
        "data_version,catalog_version,status,serve_until_utc) "
        "values(%s,%s,'healthy',clock_timestamp() + interval '24 hours') "
        "on conflict(data_version) do update set serve_until_utc=excluded.serve_until_utc "
        "where mapping.status='healthy' and mapping.catalog_version=excluded.catalog_version "
        "returning data_version",
        (data_version, catalog_version),
    ).fetchone()
    return row is not None


def resolve_stock_catalog_data_version(
    requested_data_version: str,
    *,
    connection_factory: Callable[[], Any] = _connect,
    current_data_version_factory: Callable[[], str] | None = None,
) -> ResolvedCatalogVersion:
    """Resolve a retained healthy snapshot or return a stable re-pin error."""
    requested = requested_data_version.strip()
    if requested == "":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "CATALOG_DATA_VERSION_REQUIRED",
                "message": "目录读取必须携带 /api/health 返回的 data_version",
            },
        )
    with _catalog_read_connection(connection_factory) as connection:
        # Resolve the item relation even when a cached page avoids reading it.
        connection.execute("select 1 from only readmodel.stock_catalog_item limit 0", ())
        row = connection.execute(
            "select mapping.data_version,mapping.catalog_version,mapping.status,mapping.reason "
            "from only readmodel.stock_catalog_data_version mapping "
            "join only readmodel.stock_catalog_version version "
            "on version.catalog_version=mapping.catalog_version "
            "where mapping.data_version=%s and mapping.status='healthy' "
            "and mapping.serve_until_utc >= clock_timestamp() and version.status='healthy'",
            (requested,),
        ).fetchone()
        if row is not None:
            return ResolvedCatalogVersion(requested, str(row["catalog_version"]))
        row = connection.execute(
            "select data_version,status,reason from only readmodel.stock_catalog_data_version "
            "where data_version=%s",
            (requested,),
        ).fetchone()
    if row is not None and str(row["status"]) == "quarantined":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "CATALOG_DATA_VERSION_QUARANTINED",
                "message": "请求的目录版本已隔离，请重新读取 /api/health 并从 offset=0 重新分页",  # noqa: RUF001
                "details": {
                    "requested_version": requested,
                    "reason": str(row.get("reason", "") or ""),
                },
            },
        )
    if _DATA_VERSION.fullmatch(requested):
        if current_data_version_factory is None:
            from services.market_data_version import current_market_data_version

            version_factory = current_market_data_version
        else:
            version_factory = current_data_version_factory
        with _catalog_read_connection(connection_factory) as connection:
            current = connection.execute(
                "select current.catalog_version,"
                "has_any_column_privilege('readmodel.stock_catalog_version','UPDATE') "
                "as can_lock_version "
                "from only readmodel.stock_catalog_current current "
                "join only readmodel.stock_catalog_version version "
                "on version.catalog_version=current.catalog_version "
                "where current.singleton=true and version.status='healthy' "
                "for share of current"
            ).fetchone()
            if current is not None and requested == version_factory():
                catalog_version = str(current["catalog_version"])
                # Follow the publisher's lock order: current, version, then mapping.
                # FOR SHARE needs UPDATE rights. A restricted reader instead checks
                # the version after the upsert, rolling back if quarantine won.
                healthy_query = (
                    "select 1 from only readmodel.stock_catalog_version "
                    "where catalog_version=%s and status='healthy'"
                )
                if current["can_lock_version"]:
                    healthy = connection.execute(
                        healthy_query + " for share", (catalog_version,)
                    ).fetchone()
                    if healthy is not None and _retain_healthy_mapping(
                        connection, requested, catalog_version
                    ):
                        return ResolvedCatalogVersion(requested, catalog_version)
                elif _retain_healthy_mapping(connection, requested, catalog_version):
                    if connection.execute(healthy_query, (catalog_version,)).fetchone() is None:
                        raise _stale_catalog_version(requested)
                    return ResolvedCatalogVersion(requested, catalog_version)
    raise _stale_catalog_version(requested)


def _stale_catalog_version(requested: str) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={
            "code": "CATALOG_DATA_VERSION_STALE",
            "message": "请求的目录版本不可服务，请重新读取 /api/health 并从 offset=0 重新分页",  # noqa: RUF001
            "details": {"requested_version": requested},
        },
    )


def read_stock_catalog_page(
    version: ResolvedCatalogVersion,
    *,
    codes: list[str],
    name: str,
    exchange: str,
    list_status: str,
    include_delisted: bool,
    limit: int,
    offset: int,
    connection_factory: Callable[[], Any] = _connect,
) -> list[dict[str, str]]:
    """Project the immutable catalog to current stock scope before paging."""
    from quotemux.stock_scope import stock_market_condition

    clauses = [
        "catalog_version=%s",
        "item.code ~ '^[0-9]{6}$'",
        stock_market_condition("scope", market_column="venue", code_column="scope_code"),
    ]
    params: list[object] = [version.catalog_version]
    if codes:
        clauses.append("code=any(%s::text[])")
        params.append(codes)
    if name:
        clauses.append("name ilike %s")
        params.append(f"%{name}%")
    if exchange:
        clauses.append("exchange=%s")
        params.append(exchange)
    if list_status:
        clauses.append("list_status=%s")
        params.append(list_status.upper())
    elif not include_delisted:
        if version.catalog_version.startswith(("mhc-v2-", _LIVE_CATALOG_PREFIX)):
            clauses.append("list_status in ('L','P')")
        else:
            clauses.append("(delist_date is null or delist_date >= current_date)")
    params.extend((limit, offset))
    query = (
        "select code,name,exchange,market,list_status,coalesce(list_date::text,'') as list_date,"
        "coalesce(delist_date::text,'') as delist_date,industry,listing_board,area "
        "from only readmodel.stock_catalog_item item "
        "cross join lateral (select item.code as scope_code, case "
        "when upper(btrim(item.exchange)) in ('SH','SHSE','SSE','XSHG') then 'SHSE' "
        "when upper(btrim(item.exchange)) in ('SZ','SZSE','XSHE') then 'SZSE' "
        "end as venue) scope where "
        + " and ".join(clauses)
        + " order by code,exchange limit %s offset %s"
    )
    with _catalog_read_connection(connection_factory) as connection:
        rows = connection.execute(query, tuple(params)).fetchall()
    return [
        {
            "code": str(row["code"]),
            "name": str(row["name"]),
            "exchange": str(row["exchange"]),
            "market": str(row["market"]),
            "list_status": str(row["list_status"]),
            "list_date": str(row["list_date"] or ""),
            "delist_date": str(row["delist_date"] or ""),
            "industry": str(row["industry"] or ""),
            "listing_board": str(row["listing_board"] or ""),
            "area": str(row["area"] or ""),
        }
        for row in rows
    ]


def _catalog_item_values(candidate: StockCatalogCandidate) -> list[tuple[object, ...]]:
    return [
        (
            candidate.version,
            item.code,
            item.name,
            item.exchange,
            item.market,
            item.list_status,
            item.list_date or None,
            item.delist_date or None,
            item.industry,
            item.listing_board,
            item.area,
        )
        for item in candidate.items
    ]


def _lock_publication_generation(connection: psycopg.Connection[Any]) -> None:
    """Pin trigger-backed facts through commit, preserving pre-trigger bootstrap."""
    try:
        state = connection.execute(
            "select to_regclass('audit.market_data_version_state') as relation"
        ).fetchone()
        if not state or not state["relation"]:
            return
        singleton = connection.execute(
            "select 1 from audit.market_data_version_state where singleton"
        ).fetchone()
        if singleton is None:
            return
        result = connection.execute(
            "select audit.lock_stock_catalog_market_data_version() as locked"
        ).fetchone()
    except (psycopg.errors.InsufficientPrivilege, psycopg.errors.UndefinedFunction) as exc:
        raise CatalogCandidateRejected(
            "market generation lock unavailable; run the dataset version bootstrap"
        ) from exc
    if not result or result["locked"] is not True:
        raise CatalogCandidateRejected("market generation could not be locked")


def _verify_catalog_items(
    connection: psycopg.Connection[Any], candidate: StockCatalogCandidate
) -> None:
    stored_items = connection.execute(
        "select code,name,exchange,market,list_status,"
        "coalesce(list_date::text,'') as list_date,coalesce(delist_date::text,'') as delist_date,"
        "industry,listing_board,area from only readmodel.stock_catalog_item "
        "where catalog_version=%s order by code,exchange for share",
        (candidate.version,),
    ).fetchall()
    if len(stored_items) != len(candidate.items):
        raise CatalogCandidateRejected(
            "published catalog item count does not match its immutable candidate"
        )
    if any(
        stored != item.public_payload()
        for stored, item in zip(stored_items, candidate.items, strict=True)
    ):
        raise CatalogCandidateRejected("published catalog items differ from immutable candidate")


def publish_stock_catalog_candidate(
    candidate: StockCatalogCandidate,
    *,
    data_version: str | None = None,
    known_dirty_data_versions: Iterable[str] = (KNOWN_DIRTY_DATA_VERSION,),
    connection_factory: Callable[[], Any] = _connect,
) -> CatalogPublicationResult:
    """Atomically register a complete candidate and switch only after its audit.

    The advisory lock serializes publishers. The audit and all snapshot rows are
    written before the only current-pointer mutation, so a failure never makes a
    partial or unaudited candidate serviceable.
    """
    dirty_versions = tuple(
        sorted({version.strip() for version in known_dirty_data_versions if version.strip()})
    )
    if data_version is not None:
        # Explicit legacy pins can predate the canonical health-token format.
        if not isinstance(data_version, str) or not data_version.strip():
            raise CatalogCandidateRejected("published market data_version is required")
        data_version = data_version.strip()
        if data_version in dirty_versions or data_version == KNOWN_DIRTY_DATA_VERSION:
            raise CatalogCandidateRejected("a quarantined data_version cannot become current")
    if candidate.source.conflict_count != 0 or not candidate.items:
        raise CatalogCandidateRejected("only a complete, conflict-free candidate can be published")
    if (
        candidate.version.startswith(_LIVE_CATALOG_PREFIX)
        or candidate.source.provider == _LIVE_CATALOG_PROVIDER
    ):
        raise CatalogCandidateRejected("live stock catalogs require explicit live approval")
    with connection_factory() as connection:
        _prepare_publication(connection)
        previous_version = _lock_current_catalog_version(connection)
        if previous_version.startswith(_LIVE_CATALOG_PREFIX):
            raise CatalogCandidateRejected(
                "legacy refresh cannot replace an admitted live stock catalog"
            )
        return _publish_catalog_candidate(
            connection, candidate, previous_version, data_version, dirty_versions
        )


def _lock_current_catalog_version(connection: psycopg.Connection[Any]) -> str:
    current = connection.execute(
        "select catalog_version from only readmodel.stock_catalog_current "
        "where singleton=true for update"
    ).fetchone()
    return "" if current is None else str(current["catalog_version"])


def _has_independent_calendar_pins(approval: dict) -> bool:
    calendars = approval.get("calendar_approval_sha256")
    if not isinstance(calendars, dict) or calendars.keys() != {"SHSE", "SZSE"}:
        return False
    seen = set()
    for pins in calendars.values():
        if not isinstance(pins, list) or not pins:
            return False
        for pin in pins:
            if not isinstance(pin, str) or not re.fullmatch(r"[0-9a-f]{64}", pin) or pin in seen:
                return False
            seen.add(pin)
    return True


def publish_live_stock_catalog_candidate(
    connection: psycopg.Connection[Any],
    candidate: StockCatalogCandidate,
    *,
    approval_sha256: str,
    approval: dict,
    expected_previous_catalog_version: str,
) -> tuple[CatalogPublicationResult, bool]:
    """Publish on the caller's locked transaction after independent live approval."""
    source = candidate.source
    if (
        source.provider != _LIVE_CATALOG_PROVIDER
        or candidate.version != _LIVE_CATALOG_PREFIX + candidate.content_sha256
        or not re.fullmatch(r"[0-9a-f]{64}", candidate.content_sha256)
        or not candidate.items
        or source.candidate_count != len(candidate.items)
        or source.provisional_count != 0
        or source.conflict_count != 0
        or source.missing_count != 0
    ):
        raise CatalogCandidateRejected(
            "only a complete, conflict-free live catalog can be published"
        )
    if (
        not re.fullmatch(r"[0-9a-f]{64}", approval_sha256)
        or source.input_id != approval_sha256
        or approval.get("format") != LIVE_CALENDAR_APPROVAL_FORMAT
        or not _has_independent_calendar_pins(approval)
        or approval.get("target_trade_date") != source.fresh_through.isoformat()
        or approval.get("membership_sha256") != source.content_sha256
        or approval.get("expected_previous_catalog_version") != expected_previous_catalog_version
        or approval.get("review_mode") != "automated"
    ):
        raise CatalogCandidateRejected(
            "live approval does not bind this candidate and its predecessor"
        )

    current_version = _lock_current_catalog_version(connection)
    admissions = connection.execute(
        "select live.catalog_version,live.approval_sha256,live.target_trade_date,live.data_version,"
        "live.approval=%s as approval_matches,version.status as catalog_status,"
        "mapping.catalog_version as mapped_catalog_version,mapping.status as mapping_status "
        "from readmodel.stock_catalog_live_admission live "
        "join only readmodel.stock_catalog_version version using(catalog_version) "
        "left join only readmodel.stock_catalog_data_version mapping "
        "on mapping.data_version=live.data_version "
        "where live.catalog_version=%s or live.approval_sha256=%s",
        (Jsonb(approval), candidate.version, approval_sha256),
    ).fetchall()
    if admissions:
        receipt = admissions[0]
        if (
            len(admissions) != 1
            or receipt["catalog_version"] != candidate.version
            or receipt["approval_sha256"] != approval_sha256
            or receipt["target_trade_date"] != source.fresh_through
            or receipt["approval_matches"] is not True
        ):
            raise CatalogCandidateRejected(
                "live catalog or approval is already bound to a different admission"
            )
        if current_version != candidate.version:
            raise CatalogCandidateRejected("the approved live catalog is no longer current")
        if (
            receipt["catalog_status"] != "healthy"
            or receipt["mapped_catalog_version"] != candidate.version
            or receipt["mapping_status"] != "healthy"
        ):
            raise CatalogCandidateRejected(
                "the original live admission has no healthy data version"
            )
        _verify_catalog_items(connection, candidate)
        verify_published_name_history(connection, candidate.version, len(candidate.items))
        return CatalogPublicationResult(
            candidate.version,
            expected_previous_catalog_version,
            receipt["data_version"],
            len(candidate.items),
        ), False
    if current_version != expected_previous_catalog_version:
        raise CatalogCandidateRejected(
            "current stock catalog does not match the approved predecessor"
        )
    return _publish_catalog_candidate(
        connection,
        candidate,
        current_version,
        None,
        (KNOWN_DIRTY_DATA_VERSION,),
        live_approval=(approval_sha256, approval),
    ), True


def _publish_catalog_candidate(
    connection: psycopg.Connection[Any],
    candidate: StockCatalogCandidate,
    previous_version: str,
    data_version: str | None,
    dirty_versions: tuple[str, ...],
    *,
    live_approval: tuple[str, dict] | None = None,
) -> CatalogPublicationResult:
    from services.market_data_version import market_data_version_for_stock_catalog

    automatic = data_version is None
    inserted = connection.execute(
        "insert into readmodel.stock_catalog_version("
        "catalog_version,content_sha256,authority_input_id,authority_content_sha256,"
        "authority_provider,"
        "source_refreshed_at_utc,fresh_through,provisional_count,conflict_count,"
        "row_count,status) "
        "values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'healthy') "
        "on conflict(catalog_version) do nothing",
        (
            candidate.version,
            candidate.content_sha256,
            candidate.source.input_id,
            candidate.source.content_sha256,
            candidate.source.provider,
            candidate.source.source_refreshed_at,
            candidate.source.fresh_through,
            candidate.source.provisional_count,
            candidate.source.conflict_count,
            len(candidate.items),
        ),
    )
    if live_approval is not None and inserted.rowcount != 1:
        raise CatalogCandidateRejected("live catalog already exists without a matching admission")
    catalog = connection.execute(
        "select status from only readmodel.stock_catalog_version "
        "where catalog_version=%s for update",
        (candidate.version,),
    ).fetchone()
    if catalog is None or catalog["status"] != "healthy":
        raise CatalogCandidateRejected("a quarantined catalog cannot become current")
    with connection.cursor() as cursor:
        cursor.executemany(
            "insert into readmodel.stock_catalog_item("
            "catalog_version,code,name,exchange,market,list_status,list_date,delist_date,"
            "industry,listing_board,area) "
            "values(%s,%s,%s,%s,%s,%s,%s::date,%s::date,%s,%s,%s) "
            "on conflict(catalog_version,code) do nothing",
            _catalog_item_values(candidate),
        )
    _verify_catalog_items(connection, candidate)
    publish_stock_name_history_snapshot(connection, candidate.version)
    if data_version is None:
        # Registry DDL can advance the health generation in this transaction.
        data_version = market_data_version_for_stock_catalog(
            candidate.version, connection=connection
        )
        if not isinstance(data_version, str) or not _DATA_VERSION.fullmatch(data_version):
            raise CatalogCandidateRejected("current market facts cannot mint a valid data_version")
        if data_version in dirty_versions or data_version == KNOWN_DIRTY_DATA_VERSION:
            raise CatalogCandidateRejected("a quarantined data_version cannot become current")
    connection.execute(
        "insert into audit.stock_catalog_publication_attempt("
        "catalog_version,content_sha256,authority_input_id,authority_content_sha256,fresh_through,"
        "source_refreshed_at_utc,candidate_count,provisional_count,conflict_count,name_gate_passed,"
        "prior_catalog_version,result) "
        "values(%s,%s,%s,%s,%s,%s,%s,%s,%s,true,%s,'published')",
        (
            candidate.version,
            candidate.content_sha256,
            candidate.source.input_id,
            candidate.source.content_sha256,
            candidate.source.fresh_through,
            candidate.source.source_refreshed_at,
            len(candidate.items),
            candidate.source.provisional_count,
            candidate.source.conflict_count,
            previous_version,
        ),
    )
    if live_approval is not None:
        approval_sha256, approval = live_approval
        connection.execute(
            "insert into readmodel.stock_catalog_live_admission("
            "catalog_version,approval_sha256,target_trade_date,approval,data_version) "
            "values(%s,%s,%s,%s,%s)",
            (
                candidate.version,
                approval_sha256,
                candidate.source.fresh_through,
                Jsonb(approval),
                data_version,
            ),
        )
    if not _retain_healthy_mapping(connection, data_version, candidate.version):
        raise CatalogCandidateRejected("data_version is quarantined or bound to another catalog")
    for dirty_version in dirty_versions:
        connection.execute(
            "insert into readmodel.stock_catalog_data_version("
            "data_version,catalog_version,status,serve_until_utc,reason) "
            "values(%s,null,'quarantined','infinity'::timestamptz,"
            "'catalog integrity gate failed') "
            "on conflict(data_version) do update set "
            "catalog_version=null,status='quarantined',"
            "serve_until_utc='infinity'::timestamptz,reason=excluded.reason",
            (dirty_version,),
        )
    connection.execute(
        "insert into readmodel.stock_catalog_current(singleton,catalog_version) "
        "values(true,%s) "
        "on conflict(singleton) do update set "
        "catalog_version=excluded.catalog_version,activated_at_utc=clock_timestamp()",
        (candidate.version,),
    )
    if automatic:
        _lock_publication_generation(connection)
        if data_version != market_data_version_for_stock_catalog(
            candidate.version, connection=connection
        ):
            raise CatalogCandidateRejected("market facts changed during catalog publication")
    return CatalogPublicationResult(
        candidate.version, previous_version, data_version, len(candidate.items)
    )
