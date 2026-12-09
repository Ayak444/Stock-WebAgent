-- Preserve legacy analysis rows outside the application's new market history.
BEGIN;

CREATE TABLE IF NOT EXISTS public.market_analysis_history (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ticker TEXT NOT NULL,
    name TEXT NOT NULL,
    price DOUBLE PRECISION NOT NULL,
    score INTEGER NOT NULL,
    advice TEXT NOT NULL,
    signals JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS market_analysis_history_ticker_idx
    ON public.market_analysis_history (ticker, id DESC);

ALTER TABLE public.market_analysis_history ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.market_analysis_history FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT ON public.market_analysis_history TO service_role;

DO $$
DECLARE
    legacy_columns TEXT;
BEGIN
    IF to_regclass('public.analysis_history') IS NOT NULL THEN
        ALTER TABLE public.analysis_history ENABLE ROW LEVEL SECURITY;
        REVOKE ALL ON public.analysis_history FROM PUBLIC, anon, authenticated;

        SELECT string_agg(quote_ident(attname), ', ' ORDER BY attnum)
          INTO legacy_columns
          FROM pg_attribute
         WHERE attrelid = 'public.analysis_history'::regclass
           AND attnum > 0 AND NOT attisdropped;
        IF legacy_columns IS NOT NULL THEN
            EXECUTE format('REVOKE ALL (%s) ON public.analysis_history FROM PUBLIC, anon, authenticated',
                           legacy_columns);
        END IF;
    END IF;
END;
$$;

COMMIT;
