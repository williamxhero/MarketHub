alter table readmodel.stock_catalog_live_admission
    drop constraint stock_catalog_live_admission_check,
    drop constraint if exists stock_catalog_live_admission_calendar_check,
    add constraint stock_catalog_live_admission_check check (
        jsonb_typeof(approval) = 'object'
        and (approval->>'format' in (
            'markethub-live-stock-catalog-approval-v1', 'markethub-live-stock-catalog-approval-v2',
            'markethub-live-stock-catalog-approval-v3'
        )) is true
        and approval->>'target_trade_date' is not distinct from to_char(target_trade_date::timestamp, 'YYYY-MM-DD')
        and (approval->>'mode' in ('rehearsal', 'production')) is true
        and (
            (approval->>'format' = 'markethub-live-stock-catalog-approval-v3'
                and (approval->>'review_mode' = 'automated') is true)
            or (approval->>'format' in (
                'markethub-live-stock-catalog-approval-v1', 'markethub-live-stock-catalog-approval-v2'
            ) and approval->'independent_live_publication_review' is not distinct from 'true'::jsonb)
        )
    ),
    -- NOT VALID preserves immutable admissions and still checks every new row.
    add constraint stock_catalog_live_admission_calendar_check check (
        (approval->>'format' in (
            'markethub-live-stock-catalog-approval-v2', 'markethub-live-stock-catalog-approval-v3'
        )) is true
        and (jsonb_typeof(approval->'calendar_approval_sha256'->'SHSE') = 'array') is true
        and (jsonb_typeof(approval->'calendar_approval_sha256'->'SZSE') = 'array') is true
        and ((approval #>> '{calendar_approval_sha256,SHSE,0}') ~ '^[0-9a-f]{64}$') is true
        and ((approval #>> '{calendar_approval_sha256,SZSE,0}') ~ '^[0-9a-f]{64}$') is true
        and (approval #>> '{calendar_approval_sha256,SHSE,0}')
            is distinct from (approval #>> '{calendar_approval_sha256,SZSE,0}')
    ) not valid;
