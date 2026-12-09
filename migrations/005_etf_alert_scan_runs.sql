-- ETF scan progress is server-owned and independent of per-ticker send leases.
BEGIN;

CREATE TABLE IF NOT EXISTS public.etf_alert_scan_runs (
    market_date DATE PRIMARY KEY,
    slot SMALLINT NOT NULL CHECK (slot BETWEEN 0 AND 2),
    status TEXT NOT NULL CHECK (status IN (
        'running', 'completed_no_signal', 'completed_delivered', 'market_closed',
        'market_data_unavailable', 'delivery_failed', 'delivery_in_progress',
        'store_unavailable', 'account_unavailable', 'webhook_unavailable', 'interrupted'
    )),
    started_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);

ALTER TABLE public.etf_alert_scan_runs ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.etf_alert_scan_runs FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT, UPDATE ON public.etf_alert_scan_runs TO service_role;

CREATE OR REPLACE FUNCTION public.claim_etf_alert_scan(
    p_date DATE, p_slot SMALLINT, p_now TIMESTAMPTZ
) RETURNS BOOLEAN LANGUAGE plpgsql SECURITY INVOKER SET search_path = '' AS $$
DECLARE affected INTEGER;
BEGIN
    INSERT INTO public.etf_alert_scan_runs (market_date, slot, status, started_at, updated_at)
    VALUES (p_date, p_slot, 'running', p_now, p_now)
    ON CONFLICT (market_date) DO UPDATE
       SET slot = EXCLUDED.slot, status = EXCLUDED.status,
           started_at = EXCLUDED.started_at, updated_at = EXCLUDED.updated_at
     WHERE etf_alert_scan_runs.slot < EXCLUDED.slot
       AND etf_alert_scan_runs.status NOT IN ('completed_no_signal', 'completed_delivered', 'market_closed')
       AND etf_alert_scan_runs.started_at <= p_now - interval '16 minutes';
    GET DIAGNOSTICS affected = ROW_COUNT;
    RETURN affected = 1;
END;
$$;

REVOKE ALL ON FUNCTION public.claim_etf_alert_scan(DATE, SMALLINT, TIMESTAMPTZ)
    FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.claim_etf_alert_scan(DATE, SMALLINT, TIMESTAMPTZ) TO service_role;

COMMIT;
