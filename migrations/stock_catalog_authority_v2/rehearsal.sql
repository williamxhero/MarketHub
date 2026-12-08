create schema if not exists audit;

create table audit.stock_catalog_v2_rehearsal (
    receipt_sha256 text primary key check (receipt_sha256 ~ '^[0-9a-f]{64}$'),
    target_trade_date date not null,
    membership_sha256 text not null check (membership_sha256 ~ '^[0-9a-f]{64}$'),
    item_count integer not null check (item_count > 0),
    membership jsonb not null check (
        jsonb_typeof(membership) = 'array' and jsonb_array_length(membership) = item_count
    ),
    receipt jsonb not null check (
        jsonb_typeof(receipt) = 'object'
        and receipt->>'decision' is not distinct from 'evidence-verified'
        and receipt->'production_admission' is not distinct from 'false'::jsonb
        and receipt->>'membership_sha256' is not distinct from membership_sha256
        and (receipt->>'target_trade_date')::date is not distinct from target_trade_date
        and coalesce(jsonb_typeof(receipt->'release') = 'object', false)
    ),
    staged_at timestamp with time zone not null default clock_timestamp()
);

create function audit.reject_stock_catalog_v2_rehearsal_mutation()
returns trigger language plpgsql as $$
begin
    raise exception 'stock catalog V2 rehearsal records are immutable';
end;
$$;

create trigger stock_catalog_v2_rehearsal_immutable
before update or delete or truncate on audit.stock_catalog_v2_rehearsal
for each statement execute function audit.reject_stock_catalog_v2_rehearsal_mutation();
