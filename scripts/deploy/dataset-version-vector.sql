begin;

set local lock_timeout = '5s';

create schema if not exists audit;
create schema if not exists readmodel;

-- A restricted bootstrap must retry as admin (SQLSTATE 42501) instead of
-- installing a definer that cannot lock the trigger-backed generation.
do $$
begin
    if to_regclass('audit.market_data_version_state') is not null then
        perform 1 from audit.market_data_version_state where false for share;
    end if;
end;
$$;

-- The publisher can pin the singleton until commit without UPDATE on audit.
-- Bootstrap may run before either market state or the catalog exists.
create or replace function audit.lock_stock_catalog_market_data_version()
returns boolean
language plpgsql
security definer
set search_path = pg_catalog, pg_temp
as $$
declare
    caller name := case when current_setting('role') = 'none'
                        then session_user else current_setting('role')::name end;
begin
    if to_regclass('readmodel.stock_catalog_current') is null
       or not has_schema_privilege(caller, 'readmodel', 'USAGE')
       or not has_table_privilege(caller, 'readmodel.stock_catalog_current', 'INSERT')
       or not has_table_privilege(caller, 'readmodel.stock_catalog_current', 'UPDATE') then
        raise insufficient_privilege using message = 'stock catalog publisher rights required';
    end if;
    if to_regclass('audit.market_data_version_state') is null then
        return false;
    end if;
    perform 1 from audit.market_data_version_state where singleton for share;
    return found;
end;
$$;
-- CREATE OR REPLACE alone would preserve a previous, underprivileged owner.
alter function audit.lock_stock_catalog_market_data_version() owner to current_user;
grant execute on function audit.lock_stock_catalog_market_data_version() to public;

-- Create the writer's ledger before resolving the version dependencies below.
create table if not exists audit.stock_bar_1m_write_event (
    event_id bigserial primary key,
    source_semantics text not null,
    min_bar_time timestamp without time zone not null,
    max_bar_time timestamp without time zone not null,
    row_count bigint not null check (row_count > 0),
    written_at timestamp with time zone not null default now()
);
create index if not exists stock_bar_1m_write_event_written_at_idx
    on audit.stock_bar_1m_write_event(written_at desc);

create table if not exists readmodel.future_1m_completeness_rebuild (
    rebuild_id bigserial primary key,
    dataset_id text not null,
    dataset_version text not null,
    previous_dataset_version text not null,
    lineage_generation bigint not null,
    lineage_transaction_id bigint not null,
    back_adjusted_series_state jsonb not null,
    previous_back_adjusted_series_state jsonb not null,
    status text not null check (status in ('rebuild_pending','rebuild_running','published','failed_closed','superseded')),
    reason text not null,
    next_action text not null,
    attempt_count integer not null default 0,
    error_json jsonb not null default '{}'::jsonb,
    created_at_utc timestamp with time zone not null default clock_timestamp(),
    updated_at_utc timestamp with time zone not null default clock_timestamp(),
    unique (dataset_id,dataset_version,lineage_generation,lineage_transaction_id)
);
create index if not exists future_1m_completeness_rebuild_status_idx
    on readmodel.future_1m_completeness_rebuild(status,created_at_utc);

create table if not exists audit.dataset_version_state (
    dataset_id text primary key,
    baseline_id text not null,
    generation bigint not null check (generation >= 1),
    updated_at_utc timestamptz not null default clock_timestamp()
);

create table if not exists audit.dataset_version_dependency (
    dataset_id text not null references audit.dataset_version_state(dataset_id) on delete cascade,
    source_schema text not null,
    source_table text not null,
    managed_by text not null,
    primary key (dataset_id, source_schema, source_table)
);

create table if not exists audit.dataset_version_publication (
    dataset_id text not null,
    market_data_version text not null,
    dataset_version text not null,
    manifest_sha256 text not null check (manifest_sha256 ~ '^[0-9a-f]{64}$'),
    relative_root text not null,
    published_at_utc timestamptz not null default clock_timestamp(),
    primary key (dataset_id, market_data_version),
    unique (dataset_id, dataset_version, market_data_version)
);

-- Each explicitly reviewed recovery is bound to one trade date. Store only
-- the identity decisions and hashes of the verified input files.
create table if not exists audit.stock_daily_recovery_scope (
    trade_date date primary key,
    reference_sha256 text not null check (reference_sha256 ~ '^[0-9a-f]{64}$'),
    notice_receipt_sha256 text not null check (notice_receipt_sha256 ~ '^[0-9a-f]{64}$'),
    fact_rehearsal_sha256 text not null check (fact_rehearsal_sha256 ~ '^[0-9a-f]{64}$'),
    reviewed_changes jsonb not null check (jsonb_typeof(reviewed_changes) = 'array'),
    baseline_active jsonb not null check (jsonb_typeof(baseline_active) = 'array'),
    baseline_halted jsonb not null check (jsonb_typeof(baseline_halted) = 'array'),
    expected_priced jsonb not null check (jsonb_typeof(expected_priced) = 'array'),
    provisional_keys jsonb not null check (jsonb_typeof(provisional_keys) = 'array'),
    recorded_at_utc timestamptz not null default clock_timestamp()
);

create table if not exists audit.stock_daily_adjustment_basis_review (
    trade_date date primary key references audit.stock_daily_recovery_scope (trade_date),
    approval_sha256 text not null unique check (approval_sha256 ~ '^[0-9a-f]{64}$'),
    fact_rehearsal_sha256 text not null check (fact_rehearsal_sha256 ~ '^[0-9a-f]{64}$'),
    recorded_at_utc timestamptz not null default clock_timestamp()
);

create table if not exists audit.stock_daily_reviewed_fact_identity (
    trade_date date primary key references audit.stock_daily_adjustment_basis_review (trade_date),
    approval_sha256 text not null check (approval_sha256 ~ '^[0-9a-f]{64}$'),
    fact_rehearsal_sha256 text not null check (fact_rehearsal_sha256 ~ '^[0-9a-f]{64}$'),
    daily_values_sha256 text not null check (daily_values_sha256 ~ '^[0-9a-f]{64}$'),
    recorded_at_utc timestamptz not null default clock_timestamp()
);

create table if not exists audit.stock_daily_catalog_recovery_review (
    trade_date date primary key references audit.stock_daily_reviewed_fact_identity (trade_date),
    catalog_release_review_sha256 text not null check (catalog_release_review_sha256 ~ '^[0-9a-f]{64}$'),
    release_archive_sha256 text not null check (release_archive_sha256 ~ '^[0-9a-f]{64}$'),
    catalog_approval_sha256 text not null check (catalog_approval_sha256 ~ '^[0-9a-f]{64}$'),
    release_approval_sha256 text not null check (release_approval_sha256 ~ '^[0-9a-f]{64}$'),
    ordinary_facts_review_sha256 text not null check (ordinary_facts_review_sha256 ~ '^[0-9a-f]{64}$'),
    membership_sha256 text not null check (membership_sha256 ~ '^[0-9a-f]{64}$'),
    recorded_at_utc timestamptz not null default clock_timestamp()
);

create table if not exists audit.stock_daily_catalog_originals_review (
    trade_date date primary key references audit.stock_daily_reviewed_fact_identity (trade_date)
        check (trade_date = date '2026-11-19'),
    catalog_release_review_sha256 text not null check (catalog_release_review_sha256 ~ '^[0-9a-f]{64}$'),
    release_archive_sha256 text not null check (release_archive_sha256 ~ '^[0-9a-f]{64}$'),
    catalog_approval_sha256 text not null check (catalog_approval_sha256 ~ '^[0-9a-f]{64}$'),
    release_approval_sha256 text not null check (release_approval_sha256 ~ '^[0-9a-f]{64}$'),
    ordinary_facts_review_sha256 text not null check (ordinary_facts_review_sha256 ~ '^[0-9a-f]{64}$'),
    membership_sha256 text not null check (membership_sha256 ~ '^[0-9a-f]{64}$'),
    source_provenance_sha256 text not null check (source_provenance_sha256 ~ '^[0-9a-f]{64}$'),
    recorded_at_utc timestamptz not null default clock_timestamp()
);

create or replace function audit.reject_stock_daily_catalog_originals_mutation()
returns trigger language plpgsql set search_path = pg_catalog, pg_temp
as $$
begin
    raise exception 'stock daily catalog originals reviews are append-only';
end;
$$;

create or replace trigger markethub_stock_daily_catalog_originals_immutable
before update or delete or truncate on audit.stock_daily_catalog_originals_review
for each statement execute function audit.reject_stock_daily_catalog_originals_mutation();

create table if not exists audit.stock_daily_financial_review (
    trade_date date primary key references audit.stock_daily_recovery_scope (trade_date),
    batch_identity_sha256 text not null unique check (batch_identity_sha256 ~ '^[0-9a-f]{64}$'),
    source_approval_sha256 text not null check (source_approval_sha256 ~ '^[0-9a-f]{64}$'),
    input_sha256 text not null check (input_sha256 ~ '^[0-9a-f]{64}$'),
    stock_universe_sha256 text not null check (stock_universe_sha256 ~ '^[0-9a-f]{64}$'),
    fact_rehearsal_sha256 text not null check (fact_rehearsal_sha256 ~ '^[0-9a-f]{64}$'),
    quote_values_sha256 text not null check (quote_values_sha256 ~ '^[0-9a-f]{64}$'),
    money_flow_sha256 text not null check (money_flow_sha256 ~ '^[0-9a-f]{64}$'),
    market_indicators_sha256 text not null check (market_indicators_sha256 ~ '^[0-9a-f]{64}$'),
    recorded_at_utc timestamptz not null default clock_timestamp()
);

-- Do not backfill a scope on historical approvals. The original date key
-- remains immutable; new writes must explicitly bind the A-share scope.
do $$
begin
    if not exists (
        select from pg_constraint
        where conrelid='audit.stock_daily_financial_review'::regclass
          and conname='stock_daily_financial_scope_v2'
    ) then
        alter table audit.stock_daily_financial_review add column if not exists market_scope text;
        alter table audit.stock_daily_financial_review add constraint stock_daily_financial_scope_v2
            check (market_scope is not distinct from 'shsz_ordinary_a_v2') not valid;
        -- Earlier coverage versions advance both generations below.
        if exists (
            select from pg_constraint
            where conrelid=to_regclass('readmodel.dataset_build_state')
              and conname='stock_daily_build_scope_v4'
        ) then
            update audit.dataset_version_state
            set generation=generation+1,updated_at_utc=clock_timestamp()
            where dataset_id='stock_research_daily';
            if to_regclass('audit.market_data_version_state') is not null then
                update audit.market_data_version_state
                set generation=generation+1,updated_at_utc=clock_timestamp() where singleton;
            end if;
        end if;
    end if;
end;
$$;

create table if not exists audit.stock_daily_financial_read_identity (
    trade_date date primary key references audit.stock_daily_financial_review (trade_date),
    read_identity_sha256 text not null check (read_identity_sha256 ~ '^[0-9a-f]{64}$'),
    recorded_at_utc timestamptz not null default clock_timestamp()
);

-- Binary64 encodings keep the recovered values independent of text formatting.
-- Loaded timestamps are metadata and do not change the reviewed quote values.
create or replace function audit.stock_daily_recovery_value_sha256_legacy_v1(reviewed_day date)
returns text language plpgsql stable
set search_path = pg_catalog, pg_temp
as $$
begin
    return (
        select encode(sha256(convert_to(jsonb_agg(jsonb_build_array(
            market, code, to_char(trade_date, 'YYYY-MM-DD'),
            encode(float8send(open), 'hex'), encode(float8send(high), 'hex'),
            encode(float8send(low), 'hex'), encode(float8send(close), 'hex'),
            encode(float8send(volume), 'hex'), encode(float8send(amount), 'hex'),
            is_suspended, is_st, encode(float8send(pre_close), 'hex'),
            encode(float8send(change), 'hex'), encode(float8send(pct_chg), 'hex'),
            encode(float8send(adj_factor), 'hex')
        ) order by market collate "C", code collate "C")::text, 'UTF8')), 'hex')
        from fact.stock_daily_1d
        where trade_date = reviewed_day and market in ('SHSE', 'SZSE')
    );
end;
$$;

-- Only identified historical non-targets can be projected away. Unknown
-- identities remain in the key comparison and invalidate the receipt.
create or replace function audit.stock_daily_archived_outside(market text, code text)
returns boolean language sql immutable parallel safe
set search_path = pg_catalog, pg_temp
as $$
    select (
        (market in ('SHSE','SH','SSE','XSHG') and code ~ '^(689|900)[0-9]{3}$')
        or (market in ('SZSE','SZ','XSHE') and code ~ '^(200|201)[0-9]{3}$')
        or (market in ('BJSE','BSE','BJ','XBEI','XBSE','BEIJING','北交所','北京证券交易所')
            and code ~ '^(43|83|87|88|92)[0-9]{4}$')
        or (market in ('HKEX','HK','HKSE','SEHK','XHKG','香港','港股','港交所','香港交易所')
            and code ~ '^[0-9]{4,5}$')
    ) is true;
$$;

-- Retain v1 above for forensic replay only. Domain separation prevents an
-- old receipt, even for an already A-only day, from approving a new recovery.
create or replace function audit.stock_daily_recovery_value_sha256_a_v2(reviewed_day date)
returns text language plpgsql stable
set search_path = pg_catalog, pg_temp
as $$
begin
    return (
        with scoped as (
            select *
            from fact.stock_daily_1d
            where trade_date = reviewed_day and audit.stock_daily_archived_outside(market,code) is not true
        )
        select encode(sha256(convert_to('stock_daily_shsz_a_v2:' || jsonb_agg(jsonb_build_array(
                market, code, to_char(trade_date, 'YYYY-MM-DD'),
                encode(float8send(open), 'hex'), encode(float8send(high), 'hex'),
                encode(float8send(low), 'hex'), encode(float8send(close), 'hex'),
                encode(float8send(volume), 'hex'), encode(float8send(amount), 'hex'),
                is_suspended, is_st, encode(float8send(pre_close), 'hex'),
                encode(float8send(change), 'hex'), encode(float8send(pct_chg), 'hex'),
                encode(float8send(adj_factor), 'hex')
            ) order by market collate "C", code collate "C")::text, 'UTF8')), 'hex')
        from scoped
        having count(*) > 0 and count(*) = count(distinct (market,code))
           and bool_and((code <> '000000' and (
               (market = 'SHSE' and code ~ '^(600|601|603|605|688)[0-9]{3}$')
               or (market = 'SZSE' and code ~ '^(000|001|002|003|300|301|302)[0-9]{3}$')
           )) is true)
    );
end;
$$;

-- Existing finance readers and publication checks use the current scope.
create or replace function audit.stock_daily_recovery_value_sha256(reviewed_day date)
returns text language sql stable
set search_path = pg_catalog, pg_temp
as $$
    select audit.stock_daily_recovery_value_sha256_a_v2(reviewed_day);
$$;

create or replace function audit.stock_daily_formal_publication_review(reviewed_day date)
returns table(approval_sha256 text, fact_rehearsal_sha256 text, daily_values_sha256 text,
              catalog_release_review_sha256 text, catalog_recovery_identity_sha256 text)
language sql stable
set search_path = pg_catalog, pg_temp
as $$
    with catalog as (
        select trade_date, catalog_release_review_sha256, release_archive_sha256, catalog_approval_sha256,
               release_approval_sha256, ordinary_facts_review_sha256, membership_sha256,
               source_provenance_sha256
        from audit.stock_daily_catalog_originals_review
        where trade_date = reviewed_day
        union all
        select trade_date, catalog_release_review_sha256, release_archive_sha256, catalog_approval_sha256,
               release_approval_sha256, ordinary_facts_review_sha256, membership_sha256, null::text
        from audit.stock_daily_catalog_recovery_review
        where trade_date = reviewed_day and reviewed_day <> date '2026-11-19'
    )
    select identity.approval_sha256, identity.fact_rehearsal_sha256, identity.daily_values_sha256,
           catalog.catalog_release_review_sha256,
           encode(sha256(convert_to((
               jsonb_build_array(
                   case when catalog.source_provenance_sha256 is null then 'stock_daily_catalog_recovery_identity_v1'
                        else 'stock_daily_catalog_recovery_identity_v2' end,
                   catalog.catalog_release_review_sha256, catalog.release_archive_sha256,
                   catalog.catalog_approval_sha256, catalog.release_approval_sha256,
                   catalog.ordinary_facts_review_sha256, catalog.membership_sha256
               ) || case when catalog.source_provenance_sha256 is null then '[]'::jsonb
                         else jsonb_build_array(catalog.source_provenance_sha256) end
           )::text, 'UTF8')), 'hex')
    from audit.stock_daily_reviewed_fact_identity identity
    join audit.stock_daily_adjustment_basis_review basis using (trade_date)
    join audit.stock_daily_recovery_scope scope using (trade_date)
    join catalog using (trade_date)
    where identity.trade_date = reviewed_day
      and identity.approval_sha256 = basis.approval_sha256
      and identity.fact_rehearsal_sha256 = basis.fact_rehearsal_sha256
      and identity.fact_rehearsal_sha256 = scope.fact_rehearsal_sha256
      and identity.daily_values_sha256 = audit.stock_daily_recovery_value_sha256(reviewed_day);
$$;

-- Keep the existing caller shape while requiring the complete formal review.
create or replace function audit.stock_daily_recovery_publication_review(reviewed_day date)
returns table(approval_sha256 text, fact_rehearsal_sha256 text, daily_values_sha256 text)
language sql stable
set search_path = pg_catalog, pg_temp
as $$
    select review.approval_sha256, review.fact_rehearsal_sha256, review.daily_values_sha256
    from audit.stock_daily_formal_publication_review(reviewed_day) review;
$$;

-- Bind the financial receipt to the independently approved quote publication.
-- The original receipt and its stored digest are retained across upgrades.
create or replace function audit.stock_daily_financial_read_identity_sha256(reviewed_day date)
returns text language plpgsql stable
set search_path = pg_catalog, pg_temp
as $$
declare
    approved_basis jsonb;
    approved_universe text;
    priced_universe text;
    priced_keys text[];
    money_keys text[];
    indicator_keys text[];
    money_values jsonb;
    indicator_values jsonb;
begin
    if reviewed_day is distinct from date '2026-11-19' then
        return null;
    end if;

    begin
        select jsonb_build_array(
            'stock_daily_financial_read_shsz_ordinary_a_v3',
            to_jsonb(receipt) - 'recorded_at_utc',
            to_jsonb(scope) - 'recorded_at_utc',
            to_jsonb(quote)
        ), receipt.stock_universe_sha256
        into approved_basis, approved_universe
        from audit.stock_daily_financial_review receipt
        join audit.stock_daily_recovery_scope scope using (trade_date)
        cross join audit.stock_daily_formal_publication_review(reviewed_day) quote
        where receipt.trade_date = reviewed_day
          and receipt.market_scope = 'shsz_ordinary_a_v2'
          and receipt.fact_rehearsal_sha256 = quote.fact_rehearsal_sha256
          and receipt.quote_values_sha256 = quote.daily_values_sha256;
    exception when insufficient_privilege or undefined_table or undefined_column or undefined_function then
        return null;
    end;

    -- The joined v2 quote proof already rejects unknown or conflicting
    -- identities, while permitting retained out-of-scope history.
    if approved_basis is null then
        return null;
    end if;

    -- The formal quote proof has already checked ordinary identities and
    -- uniqueness. Bind both financial tables to exactly its traded keys.
    select array_agg(market || ':' || code order by market collate "C", code collate "C"),
           encode(sha256(convert_to('[' || string_agg(
             format('["%s","%s"]',code,market), ',' order by code collate "C",market collate "C"
         ) || ']', 'UTF8')), 'hex')
    into priced_keys, priced_universe
    from fact.stock_daily_1d
    where trade_date = reviewed_day and amount > 0
      and not audit.stock_daily_archived_outside(market,code);

    select jsonb_agg(jsonb_build_array(
        market, code, source,
        encode(float8send(main_inflow), 'hex'), encode(float8send(main_outflow), 'hex'),
        encode(float8send(net_inflow), 'hex'), encode(float8send(active_buy_amount), 'hex')
    ) order by market collate "C", code collate "C"),
    array_agg(market || ':' || code order by market collate "C", code collate "C")
    into money_values, money_keys
    from fact.stock_money_flow_daily
    where trade_date = reviewed_day and not audit.stock_daily_archived_outside(market,code)
    having count(distinct source)=1 and bool_and((
        source ~ '^file[.][A-Za-z0-9][A-Za-z0-9_.-]{0,63}@[0-9a-f]{64}$'
        and source !~* '^file[.](tushare@|file[.])'
        and abs(main_inflow) < 'Infinity'::float8
        and abs(main_outflow) < 'Infinity'::float8
        and abs(net_inflow) < 'Infinity'::float8
        and abs(active_buy_amount) < 'Infinity'::float8
    ) is true);

    select jsonb_agg(jsonb_build_array(
        market, code, source,
        encode(float8send(turnover_rate), 'hex'), encode(float8send(total_share), 'hex'),
        encode(float8send(float_share), 'hex'), encode(float8send(free_share), 'hex'),
        encode(float8send(dv_ratio), 'hex'), encode(float8send(dv_ttm), 'hex'),
        encode(float8send(total_mv), 'hex'), encode(float8send(float_mv), 'hex')
    ) order by market collate "C", code collate "C"),
    array_agg(market || ':' || code order by market collate "C", code collate "C")
    into indicator_values, indicator_keys
    from fact.stock_market_indicators_daily
    where trade_date = reviewed_day and not audit.stock_daily_archived_outside(market,code)
    having count(distinct source)=1 and bool_and((
        source ~ '^file[.][A-Za-z0-9][A-Za-z0-9_.-]{0,63}@[0-9a-f]{64}$'
        and source !~* '^file[.](tushare@|file[.])'
        and abs(turnover_rate) < 'Infinity'::float8
        and abs(total_share) < 'Infinity'::float8
        and abs(float_share) < 'Infinity'::float8
        and abs(free_share) < 'Infinity'::float8
        and abs(dv_ratio) < 'Infinity'::float8
        and abs(dv_ttm) < 'Infinity'::float8
        and abs(total_mv) < 'Infinity'::float8
        and abs(float_mv) < 'Infinity'::float8
    ) is true);

    if priced_universe is distinct from approved_universe or priced_keys is null
        or money_keys is distinct from priced_keys
        or indicator_keys is distinct from priced_keys then
        return null;
    end if;
    return encode(sha256(convert_to(jsonb_build_array(
        approved_basis, money_values, indicator_values
    )::text, 'UTF8')), 'hex');
end;
$$;

-- Call within the same SQL statement that reads financial facts.
create or replace function audit.stock_daily_financial_readable(reviewed_day date)
returns boolean language sql stable
set search_path = pg_catalog, pg_temp
as $$
    select exists (
        select from audit.stock_daily_financial_read_identity stored
        where stored.trade_date = reviewed_day
          and stored.read_identity_sha256 = audit.stock_daily_financial_read_identity_sha256(reviewed_day)
    );
$$;

create or replace function audit.capture_stock_daily_financial_read_identity()
returns trigger language plpgsql security definer
set search_path = pg_catalog, pg_temp
as $$
begin
    insert into audit.stock_daily_financial_read_identity (trade_date, read_identity_sha256)
    values (new.trade_date, audit.stock_daily_financial_read_identity_sha256(new.trade_date));
    return null;
end;
$$;

revoke execute on function audit.capture_stock_daily_financial_read_identity() from public;

-- A previously committed financial review cannot mint a new read identity.
create or replace trigger markethub_capture_financial_read_identity
after insert on audit.stock_daily_financial_review
for each row when (new.trade_date = date '2026-11-19')
execute function audit.capture_stock_daily_financial_read_identity();

-- Invalidate old tokens when 2026-11-19 formal eligibility starts requiring
-- the originals proof. A daily dataset without scope is advanced below.
update audit.dataset_version_state state
set generation = generation + 1, updated_at_utc = clock_timestamp()
where (state.dataset_id = 'stock_research_daily' or (
    state.dataset_id = 'stock_daily_1d' and exists (
        select from audit.dataset_version_dependency
        where dataset_id = state.dataset_id and source_schema = 'audit' and source_table = 'stock_daily_recovery_scope'
    )
))
  and not exists (
      select from audit.dataset_version_dependency
      where dataset_id = state.dataset_id
        and source_schema = 'audit' and source_table = 'stock_daily_catalog_originals_review'
  );

do $$
begin
    if to_regclass('audit.market_data_version_state') is not null and not exists (
        select from audit.dataset_version_dependency
        where dataset_id = 'stock_daily_1d' and source_schema = 'audit'
          and source_table = 'stock_daily_catalog_originals_review'
    ) then
        update audit.market_data_version_state
        set generation = generation + 1, updated_at_utc = clock_timestamp()
        where singleton;
    end if;
end;
$$;

insert into audit.dataset_version_state(dataset_id,baseline_id,generation)
select dataset_id,md5(dataset_id || clock_timestamp()::text || random()::text || txid_current()::text),1
from unnest(array[
    'stock_reference','stock_daily_1d','stock_bar_1m','stock_bar_5m','stock_bar_30m',
    'future_bar_1m','future_contract_reference','concept_daily_1d','stock_research_daily'
]::text[]) dataset_id
on conflict (dataset_id) do nothing;

-- Bounded legacy builds could populate the same cache as a full build.
-- Invalidate that cache on the first installation of the dated scope input.
update audit.dataset_version_state
set generation=generation+1,updated_at_utc=clock_timestamp()
where dataset_id='stock_daily_1d' and not exists (
    select 1 from audit.dataset_version_dependency
    where dataset_id='stock_daily_1d' and source_schema='audit' and source_table='stock_daily_recovery_scope'
);

-- Prior builds may have omitted entire stock-days or missed ledger writes.
-- A trigger without its dependency row silently skips the dataset.
with required(source_schema,source_table) as (values
    ('audit','stock_bar_1m_write_event'), ('fact','stock_daily_1d'),
    ('fact','stock_suspension_history'), ('ref','stock'), ('ref','trade_calendar')
)
update audit.dataset_version_state
set generation=generation+1,updated_at_utc=clock_timestamp()
where dataset_id='stock_bar_1m' and exists (
    select 1 from required r
    left join audit.dataset_version_dependency d
      on d.dataset_id='stock_bar_1m' and d.source_schema=r.source_schema and d.source_table=r.source_table
    where d.dataset_id is null or (
        to_regclass(format('%I.%I',r.source_schema,r.source_table)) is not null and not exists (
            select 1 from pg_trigger
            where tgrelid=to_regclass(format('%I.%I',r.source_schema,r.source_table))
              and tgname='markethub_dataset_version_bump' and not tgisinternal
        )
    )
);
-- The daily window can return price bands. Retire tokens issued before
-- band writes were tracked, including installations with a missing trigger.
update audit.dataset_version_state
set generation=generation+1,updated_at_utc=clock_timestamp()
where dataset_id='stock_daily_1d' and (
    not exists (
        select 1 from audit.dataset_version_dependency
        where dataset_id='stock_daily_1d' and source_schema='fact'
          and source_table='stock_price_band_daily'
    ) or (
        to_regclass('fact.stock_price_band_daily') is not null and not exists (
            select 1 from pg_trigger
            where tgrelid=to_regclass('fact.stock_price_band_daily')
              and tgname='markethub_dataset_version_bump' and not tgisinternal
        )
    )
);
delete from audit.dataset_version_dependency where managed_by='query_read_v3';

insert into audit.dataset_version_dependency(dataset_id,source_schema,source_table,managed_by)
values
    ('stock_reference','ref','stock','query_read_v3'),
    ('stock_reference','ref','trade_calendar','query_read_v3'),
    ('stock_reference','fact','stock_listing_board_history','query_read_v3'),
    ('stock_daily_1d','fact','stock_daily_1d','query_read_v3'),
    ('stock_daily_1d','fact','stock_price_band_daily','query_read_v3'),
    ('stock_daily_1d','fact','stock_suspension_history','query_read_v3'),
    ('stock_daily_1d','ref','stock','query_read_v3'),
    ('stock_daily_1d','ref','trade_calendar','query_read_v3'),
    ('stock_daily_1d','ref','stock_code_migration','query_read_v3'),
    ('stock_daily_1d','audit','stock_daily_recovery_scope','query_read_v3'),
    ('stock_daily_1d','audit','stock_daily_adjustment_basis_review','query_read_v3'),
    ('stock_daily_1d','audit','stock_daily_reviewed_fact_identity','query_read_v3'),
    ('stock_daily_1d','audit','stock_daily_catalog_recovery_review','query_read_v3'),
    ('stock_daily_1d','audit','stock_daily_catalog_originals_review','query_read_v3'),
    ('stock_bar_1m','audit','stock_bar_1m_write_event','query_read_v3'),
    ('stock_bar_1m','fact','stock_daily_1d','query_read_v3'),
    ('stock_bar_1m','fact','stock_suspension_history','query_read_v3'),
    ('stock_bar_1m','ref','stock','query_read_v3'),
    ('stock_bar_1m','ref','trade_calendar','query_read_v3'),
    ('stock_bar_5m','fact','stock_bar_5m','query_read_v3'),
    ('stock_bar_5m','fact','stock_suspension_history','query_read_v3'),
    ('stock_bar_5m','ref','stock','query_read_v3'),
    ('stock_bar_5m','ref','trade_calendar','query_read_v3'),
    ('stock_bar_30m','fact','stock_bar_30m','query_read_v3'),
    ('stock_bar_30m','fact','stock_suspension_history','query_read_v3'),
    ('stock_bar_30m','ref','stock','query_read_v3'),
    ('stock_bar_30m','ref','trade_calendar','query_read_v3'),
    ('future_bar_1m','fact','future_bar_1m','query_read_v3'),
    ('future_bar_1m','ref','future_series','query_read_v3'),
    -- QuoteMux writes immutable snapshot rows first, then atomically moves this
    -- current-pointer publication.  Bumping on the pointer prevents an incomplete
    -- unpublished snapshot from advancing any version.
    ('future_contract_reference','ref','future_contract_catalog_publication','query_read_v3'),
    ('concept_daily_1d','fact','concept_daily_1d','query_read_v3'),
    ('concept_daily_1d','ref','concept','query_read_v3'),
    ('concept_daily_1d','ref','concept_stock_membership','query_read_v3'),
    ('concept_daily_1d','fact','stock_daily_1d','query_read_v3'),
    ('stock_research_daily','fact','stock_daily_1d','query_read_v3'),
    ('stock_research_daily','fact','stock_financial_pit_factor','query_read_v3'),
    ('stock_research_daily','fact','stock_listing_board_history','query_read_v3'),
    ('stock_research_daily','fact','stock_market_indicators_daily','query_read_v3'),
    ('stock_research_daily','fact','stock_money_flow_daily','query_read_v3'),
    ('stock_research_daily','audit','stock_daily_adjustment_basis_review','query_read_v3'),
    ('stock_research_daily','audit','stock_daily_reviewed_fact_identity','query_read_v3'),
    ('stock_research_daily','audit','stock_daily_catalog_recovery_review','query_read_v3'),
    ('stock_research_daily','audit','stock_daily_catalog_originals_review','query_read_v3'),
    ('stock_research_daily','audit','stock_daily_financial_review','query_read_v3'),
    ('stock_research_daily','audit','stock_daily_recovery_scope','query_read_v3'),
    ('stock_research_daily','audit','stock_daily_financial_read_identity','query_read_v3'),
    ('stock_research_daily','fact','stock_price_band_daily','query_read_v3')
on conflict (dataset_id,source_schema,source_table) do update set managed_by=excluded.managed_by;

create or replace function audit.bump_dataset_versions()
returns trigger language plpgsql security definer set search_path=pg_catalog,audit as $$
begin
    update audit.dataset_version_state state
    set generation=state.generation+1,updated_at_utc=clock_timestamp()
    where exists (
        select 1 from audit.dataset_version_dependency dependency
        where dependency.dataset_id=state.dataset_id
          and dependency.source_schema=tg_table_schema
          and dependency.source_table=tg_table_name
    );
    return null;
end;
$$;

do $$
declare source_row record;
declare target regclass;
begin
    for source_row in
        select distinct source_schema,source_table
        from audit.dataset_version_dependency
        where managed_by='query_read_v3'
    loop
        target := to_regclass(format('%I.%I',source_row.source_schema,source_row.source_table));
        if target is not null and not exists (
            select 1 from pg_trigger
            where tgrelid=target and tgname='markethub_dataset_version_bump' and not tgisinternal
        ) then
            execute format(
                'create trigger markethub_dataset_version_bump after insert or update or delete or truncate on %s for each statement execute function audit.bump_dataset_versions()',
                target
            );
        end if;
    end loop;
end;
$$;

-- Older trigger-backed installations may predate the minute ledger. Invalidate
-- the old public token when attaching it, even without a DDL event trigger.
do $$
begin
    if to_regclass('audit.market_data_version_state') is not null and not exists (
        select 1 from pg_trigger
        where tgrelid='audit.stock_bar_1m_write_event'::regclass
          and tgname='markethub_market_data_version_bump' and not tgisinternal
    ) then
        create trigger markethub_market_data_version_bump
        after insert or update or delete or truncate on audit.stock_bar_1m_write_event
        for each statement execute function audit.bump_market_data_version();
        update audit.market_data_version_state
        set generation=generation+1,updated_at_utc=clock_timestamp()
        where singleton;
    end if;
end;
$$;

-- A disabled or unrelated namesake must not make the upgrade look successful.
do $$
declare required record;
begin
    for required in
        select to_regclass(format('%I.%I',source_schema,source_table)) as rel,
               'markethub_dataset_version_bump' as name, 'audit.bump_dataset_versions()' as handler
        from audit.dataset_version_dependency
        where dataset_id='stock_bar_1m' and managed_by='query_read_v3'
        union all
        select 'audit.stock_bar_1m_write_event'::regclass,
               'markethub_market_data_version_bump', 'audit.bump_market_data_version()'
        where to_regclass('audit.market_data_version_state') is not null
    loop
        if required.rel is not null and not exists (
            select 1 from pg_trigger
            where tgrelid=required.rel and tgname=required.name and not tgisinternal
              and tgfoid=to_regprocedure(required.handler) and tgenabled in ('O','A')
              -- AFTER STATEMENT for INSERT, DELETE, UPDATE and TRUNCATE, without filters.
              and tgtype=60 and tgqual is null and tgattr=''::int2vector
        ) then
            raise exception 'Invalid minute version trigger % on %', required.name, required.rel;
        end if;
    end loop;
end;
$$;

-- Receipt-only and code-mapping changes can both change coverage identity.
-- Attach the public-version trigger on servers that already installed it.
do $$
declare target regclass;
begin
    if to_regprocedure('audit.bump_market_data_version()') is not null then
        foreach target in array array[
            to_regclass('audit.stock_daily_recovery_scope'),
            to_regclass('audit.stock_daily_adjustment_basis_review'),
            to_regclass('audit.stock_daily_reviewed_fact_identity'),
            to_regclass('audit.stock_daily_catalog_recovery_review'),
            to_regclass('audit.stock_daily_catalog_originals_review'),
            to_regclass('audit.stock_daily_financial_review'),
            to_regclass('audit.stock_daily_financial_read_identity'),
            to_regclass('ref.stock_code_migration')
        ] loop
            if target is not null and not exists (
                select 1 from pg_trigger
                where tgrelid=target and tgname='markethub_market_data_version_bump' and not tgisinternal
            ) then
                execute format(
                    'create trigger markethub_market_data_version_bump after insert or update or delete or truncate on %s for each statement execute function audit.bump_market_data_version()',
                    target
                );
            end if;
        end loop;
    end if;
end;
$$;

do $$
declare target regclass;
begin
    foreach target in array array[
        to_regclass('fact.stock_daily_1d'),
        to_regclass('fact.stock_suspension_history'),
        to_regclass('ref.stock'),
        to_regclass('ref.trade_calendar')
    ] loop
        if target is not null and exists (
            select 1 from pg_trigger
            where tgrelid=target and tgname='markethub_stock_daily_dataset_version_bump' and not tgisinternal
        ) then
            execute format('drop trigger markethub_stock_daily_dataset_version_bump on %s',target);
        end if;
    end loop;
end;
$$;

create table if not exists readmodel.dataset_build_state (
    dataset_id text not null,
    dataset_version text not null,
    status text not null check(status in ('coverage_pending','building','parquet_pending','ready','failed','online')),
    source_generation bigint not null,
    coverage_ready boolean not null default false,
    complete boolean not null default false,
    row_count bigint not null default 0,
    checksum_sha256 text,
    built_at_utc timestamptz,
    error_message text not null default '',
    updated_at_utc timestamptz not null default clock_timestamp(),
    primary key(dataset_id,dataset_version),
    check(checksum_sha256 is null or checksum_sha256 ~ '^[0-9a-f]{64}$')
);

-- Daily turnover decimal conversion for sessions with rounded float output.
-- Keep the setting local to this call so caller formatting stays unchanged.
create or replace function readmodel.daily_float_decimal_v4(double precision)
returns numeric
language sql immutable strict parallel safe
set extra_float_digits = 1
set search_path = pg_catalog
as $$
    select $1::text::numeric
$$;
grant execute on function readmodel.daily_float_decimal_v4(double precision) to public;

-- Scope changes invalidate coverage even when no fact row changed. Retain
-- the old read model for audit, but do not reuse its dataset or market token.
do $$
begin
    if not exists (
        select from pg_constraint
        where conrelid = 'readmodel.dataset_build_state'::regclass
          and conname = 'stock_daily_build_scope_v4'
    ) then
        alter table readmodel.dataset_build_state add column if not exists stock_daily_scope text;
        alter table readmodel.dataset_build_state drop constraint if exists stock_daily_build_scope;
        alter table readmodel.dataset_build_state drop constraint if exists stock_daily_build_scope_v3;
        -- NOT VALID leaves legacy records intact. Check proposed rows before
        -- ON CONFLICT so older builders cannot retain a current scope tag.
        alter table readmodel.dataset_build_state add constraint stock_daily_build_scope_v4
            check (dataset_id <> 'stock_daily_1d'
                   or stock_daily_scope is not distinct from 'shsz_ordinary_a_v4') not valid;
        update audit.dataset_version_state
        set generation = generation + 1, updated_at_utc = clock_timestamp()
        where dataset_id in ('stock_daily_1d', 'stock_research_daily');
        if to_regclass('audit.market_data_version_state') is not null then
            update audit.market_data_version_state
            set generation = generation + 1, updated_at_utc = clock_timestamp()
            where singleton;
        end if;
    end if;
end;
$$;

create table if not exists readmodel.stock_daily_coverage_day (
    dataset_version text not null,
    trade_date date not null,
    market text not null,
    expected_rows integer not null,
    actual_rows integer not null,
    missing_rows integer not null,
    duplicate_rows integer not null,
    complete boolean not null,
    built_at_utc timestamptz not null default clock_timestamp(),
    primary key(dataset_version,trade_date,market)
);

create table if not exists readmodel.stock_daily_coverage_gap (
    dataset_version text not null,
    trade_date date not null,
    market text not null,
    code text not null,
    reason text not null check(reason in ('missing','duplicate','invalid_required_fields')),
    expected_rows integer not null,
    actual_rows integer not null,
    primary key(dataset_version,trade_date,market,code,reason)
);

create table if not exists readmodel.stock_bar_1m_daily_coverage (
    market text not null,
    code text not null,
    trade_date date not null,
    row_count integer not null,
    first_bar_time timestamp without time zone,
    last_bar_time timestamp without time zone,
    updated_at timestamptz not null default clock_timestamp(),
    primary key(market,code,trade_date)
);

create index if not exists stock_bar_1m_daily_coverage_code_date_idx
on readmodel.stock_bar_1m_daily_coverage(code,trade_date)
include(row_count,first_bar_time,last_bar_time);

grant select on audit.dataset_version_state,audit.dataset_version_dependency,audit.dataset_version_publication to public;
grant select on all tables in schema readmodel to public;
grant usage,select on all sequences in schema readmodel to current_user;
grant insert,update on audit.dataset_version_publication to current_user;

commit;
