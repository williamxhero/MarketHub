alter table readmodel.stock_catalog_version
    add column live_admitted boolean not null default false,
    drop constraint stock_catalog_version_provenance_check,
    add constraint stock_catalog_version_provenance_check check (
        (authority_provider = 'tushare' and catalog_version ~ '^mhc-v1-[0-9a-f]{64}$')
        or (authority_provider = 'exchange_catalog_v2' and catalog_version ~ '^mhc-v2-[0-9a-f]{64}$')
        or (authority_provider = 'exchange_catalog_live_v2' and catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$')
    ),
    add constraint stock_catalog_version_live_admitted_check
    check (not live_admitted or catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$');

create table readmodel.stock_catalog_live_admission (
    catalog_version text primary key references readmodel.stock_catalog_version(catalog_version),
    approval_sha256 text not null unique check (approval_sha256 ~ '^[0-9a-f]{64}$'),
    target_trade_date date not null,
    approval jsonb not null,
    data_version text not null unique check (data_version ~ '^mhf-v1-[0-9a-f]{64}$'),
    check (catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$'),
    check (
        jsonb_typeof(approval) = 'object'
        and (approval->>'format' in (
            'markethub-live-stock-catalog-approval-v1',
            'markethub-live-stock-catalog-approval-v2',
            'markethub-live-stock-catalog-approval-v3'
        )) is true
        and approval->>'target_trade_date' is not distinct from to_char(target_trade_date::timestamp, 'YYYY-MM-DD')
        and (approval->>'mode' in ('rehearsal', 'production')) is true
        and (
            (
                approval->>'format' = 'markethub-live-stock-catalog-approval-v3'
                and (approval->>'review_mode' = 'automated') is true
            )
            or (
                approval->>'format' in (
                    'markethub-live-stock-catalog-approval-v1',
                    'markethub-live-stock-catalog-approval-v2'
                )
                and approval->'independent_live_publication_review' is not distinct from 'true'::jsonb
            )
        )
    )
);

alter table readmodel.stock_catalog_item
    add constraint stock_catalog_item_live_exchange_check
    check (catalog_version !~ '^mhc-live-v2-[0-9a-f]{64}$' or exchange in ('SHSE', 'SZSE'));

alter table readmodel.stock_catalog_current
    drop constraint stock_catalog_current_live_version_check,
    add constraint stock_catalog_current_live_version_check check (
        catalog_version ~ '^mhc-v1-[0-9a-f]{64}$' or catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$'
    ),
    add column live_admission_version text generated always as (
        case when catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$' then catalog_version end
    ) stored,
    add constraint stock_catalog_current_live_admission_fk foreign key (live_admission_version)
        references readmodel.stock_catalog_live_admission(catalog_version);

alter table readmodel.stock_catalog_data_version
    drop constraint stock_catalog_data_version_live_catalog_check,
    add constraint stock_catalog_data_version_live_catalog_check check (
        catalog_version is null or catalog_version ~ '^mhc-v1-[0-9a-f]{64}$'
        or catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$'
    ),
    add column live_admission_version text generated always as (
        case when catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$' then catalog_version end
    ) stored,
    add constraint stock_catalog_mapping_live_admission_fk foreign key (live_admission_version)
        references readmodel.stock_catalog_live_admission(catalog_version);

create function readmodel.guard_live_stock_catalog() returns trigger
language plpgsql set search_path = pg_catalog as $$
declare
    old_version text;
    new_version text;
    admitted boolean;
begin
    if tg_op = 'TRUNCATE' then
        -- TRUNCATE can remove rows committed since a repeatable-read snapshot.
        raise exception 'the catalog item table cannot be truncated after live catalog installation';
    end if;

    if tg_table_name = 'stock_catalog_version' then
        if tg_op <> 'INSERT' and old.live_admitted then
            raise exception 'admitted live stock catalog versions are immutable';
        end if;
        if tg_op = 'DELETE' then
            return old;
        end if;
        if new.live_admitted then
            if tg_op = 'INSERT' then
                raise exception 'live stock catalog must be staged before admission';
            end if;
            if old.catalog_version <> new.catalog_version or not exists (
                select 1 from readmodel.stock_catalog_live_admission
                where catalog_version = new.catalog_version
            ) then
                raise exception 'live stock catalog admission is missing';
            end if;
        end if;
        return new;
    end if;

    if tg_op <> 'INSERT' then
        old_version := old.catalog_version;
    end if;
    if tg_op <> 'DELETE' then
        new_version := new.catalog_version;
    end if;
    -- Seal updates the version row. SHARE conflicts with that update and also
    -- detects a concurrent seal from an older repeatable-read snapshot.
    for admitted in
        select version.live_admitted from readmodel.stock_catalog_version version
        where version.catalog_version in (old_version, new_version)
          and version.catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$'
        order by version.catalog_version for share
    loop
        if admitted then
            raise exception 'admitted live stock catalog items are immutable';
        end if;
    end loop;
    if tg_op = 'DELETE' then
        return old;
    end if;
    return new;
end;
$$;

create function readmodel.seal_live_stock_catalog() returns trigger
language plpgsql set search_path = pg_catalog as $$
declare
    expected_count integer;
    stored_count bigint;
    listed_exchanges bigint;
begin
    update readmodel.stock_catalog_version
    set live_admitted = true
    where catalog_version = new.catalog_version and fresh_through = new.target_trade_date
      and status = 'healthy' and provisional_count = 0 and not live_admitted
      and authority_input_id = new.approval_sha256
      and authority_content_sha256 = new.approval->>'membership_sha256'
    returning row_count into expected_count;
    if not found then
        raise exception 'live stock catalog admission does not match a complete staged version';
    end if;
    select count(*), count(distinct item.exchange) filter (where item.list_status = 'L')
    into stored_count, listed_exchanges
    from readmodel.stock_catalog_item item where item.catalog_version = new.catalog_version;
    if stored_count <> expected_count or listed_exchanges <> 2 then
        raise exception 'live stock catalog admission requires all staged rows and both listed markets';
    end if;
    return new;
end;
$$;

create function readmodel.require_live_stock_catalog_admission() returns trigger
language plpgsql set search_path = pg_catalog as $$
begin
    if exists (
        select 1 from readmodel.stock_catalog_version
        where catalog_version = new.catalog_version and not live_admitted
    ) then
        raise exception 'live stock catalog version was not admitted in its staging transaction';
    end if;
    return null;
end;
$$;

create trigger stock_catalog_version_live_immutable
before insert or update or delete on readmodel.stock_catalog_version
for each row execute function readmodel.guard_live_stock_catalog();

create trigger stock_catalog_item_live_immutable
before insert or update or delete on readmodel.stock_catalog_item
for each row execute function readmodel.guard_live_stock_catalog();

create trigger stock_catalog_item_live_truncate_guard
before truncate on readmodel.stock_catalog_item
for each statement execute function readmodel.guard_live_stock_catalog();

create trigger stock_catalog_live_admission_seal
after insert on readmodel.stock_catalog_live_admission
for each row execute function readmodel.seal_live_stock_catalog();

create trigger stock_catalog_live_admission_immutable
before update or delete or truncate on readmodel.stock_catalog_live_admission
for each statement execute function audit.reject_stock_catalog_v2_rehearsal_mutation();

create constraint trigger stock_catalog_live_version_requires_admission
after insert or update on readmodel.stock_catalog_version
deferrable initially deferred
for each row when (new.catalog_version ~ '^mhc-live-v2-[0-9a-f]{64}$')
execute function readmodel.require_live_stock_catalog_admission();
