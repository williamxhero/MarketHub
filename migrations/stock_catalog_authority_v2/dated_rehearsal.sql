alter table readmodel.stock_catalog_version
    add constraint stock_catalog_version_provenance_check check (
        (authority_provider = 'tushare' and catalog_version ~ '^mhc-v1-[0-9a-f]{64}$')
        or (authority_provider = 'exchange_catalog_v2' and catalog_version ~ '^mhc-v2-[0-9a-f]{64}$')
    );

-- Direct rehearsal can still have both v1 checks. Live preparation may
-- already have replaced the provider equality with a nonempty check.
-- Identify obsolete checks by expression so unrelated checks keep their names.
do $retire_v1_checks$
declare
    constraint_name text;
begin
    for constraint_name in
        select conname
        from pg_catalog.pg_constraint
        where conrelid = 'readmodel.stock_catalog_version'::pg_catalog.regclass
          and contype = 'c'
          and pg_catalog.pg_get_expr(conbin, conrelid) in (
              '(catalog_version ~ ''^mhc-v1-[0-9a-f]{64}$''::text)',
              '(authority_provider = ''tushare''::text)',
              '(''tushare''::text = authority_provider)'
          )
    loop
        execute pg_catalog.format(
            'alter table readmodel.stock_catalog_version drop constraint %I',
            constraint_name
        );
    end loop;
end;
$retire_v1_checks$;

alter table readmodel.stock_catalog_current
    add constraint stock_catalog_current_live_version_check
    check (catalog_version ~ '^mhc-v1-[0-9a-f]{64}$');

alter table readmodel.stock_catalog_data_version
    add constraint stock_catalog_data_version_live_catalog_check
    check (catalog_version is null or catalog_version ~ '^mhc-v1-[0-9a-f]{64}$');

create table readmodel.stock_catalog_dated_rehearsal (
    receipt_sha256 text primary key references audit.stock_catalog_v2_rehearsal(receipt_sha256),
    catalog_version text not null unique references readmodel.stock_catalog_version(catalog_version),
    check (catalog_version ~ '^mhc-v2-[0-9a-f]{64}$')
);

create function readmodel.guard_dated_stock_catalog() returns trigger language plpgsql as $$
begin
    if tg_op = 'TRUNCATE' then
        if exists (select 1 from readmodel.stock_catalog_dated_rehearsal) then
            raise exception 'dated stock catalogs are immutable';
        end if;
        return null;
    elsif tg_op = 'INSERT' then
        if new.catalog_version like 'mhc-v2-%' and not exists (
            select 1 from readmodel.stock_catalog_version version
            where version.catalog_version = new.catalog_version and not exists (
                select 1 from readmodel.stock_catalog_dated_rehearsal dated
                where dated.catalog_version = version.catalog_version
            )
        ) then
            raise exception 'dated stock catalog is immutable or unavailable';
        end if;
        return new;
    end if;
    if old.catalog_version like 'mhc-v2-%' then
        raise exception 'dated stock catalogs are immutable';
    end if;
    if tg_op = 'UPDATE' then
        if new.catalog_version like 'mhc-v2-%' then
            raise exception 'dated stock catalogs are immutable';
        end if;
        return new;
    end if;
    return old;
end;
$$;

create trigger stock_catalog_version_dated_immutable
before update or delete on readmodel.stock_catalog_version
for each row execute function readmodel.guard_dated_stock_catalog();

create trigger stock_catalog_item_dated_immutable
before insert or update or delete on readmodel.stock_catalog_item
for each row execute function readmodel.guard_dated_stock_catalog();

create trigger stock_catalog_item_dated_truncate_guard
before truncate on readmodel.stock_catalog_item
for each statement execute function readmodel.guard_dated_stock_catalog();

create trigger stock_catalog_dated_link_immutable
before update or delete or truncate on readmodel.stock_catalog_dated_rehearsal
for each statement execute function audit.reject_stock_catalog_v2_rehearsal_mutation();
