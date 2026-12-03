-- Live scrape queue, worker heartbeats, and atomic RPCs for Option A.
-- Additive: existing scrape_runs and queries tables require no schema changes.
-- Verified target: PostgreSQL 17.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '90s';

CREATE TABLE public.scraper_workers (
    worker_id         text PRIMARY KEY
        CHECK (length(btrim(worker_id)) BETWEEN 1 AND 64),
    status            text NOT NULL DEFAULT 'idle'
        CHECK (status IN ('idle', 'busy', 'stopping')),
    browser           text NOT NULL
        CHECK (browser IN ('firefox', 'chromium')),
    proxy_mode        text NOT NULL
        CHECK (proxy_mode IN ('dataimpulse', 'direct')),
    current_job_id    uuid,
    started_at        timestamptz NOT NULL DEFAULT now(),
    last_heartbeat_at timestamptz NOT NULL DEFAULT now(),
    metadata          jsonb NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(metadata) = 'object')
);

CREATE INDEX scraper_workers_heartbeat_idx
    ON public.scraper_workers (last_heartbeat_at DESC);

CREATE TABLE public.scrape_jobs (
    job_id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    batch_id          uuid,
    query             text NOT NULL
        CHECK (length(btrim(query)) BETWEEN 1 AND 300),
    hl                text NOT NULL DEFAULT 'en'
        CHECK (hl ~ '^[a-z]{2}(?:-[A-Za-z0-9]{2,8})?$'),
    gl                text NOT NULL DEFAULT 'us'
        CHECK (gl ~ '^[a-z]{2}$'),
    resolve_redirects boolean NOT NULL DEFAULT true,
    status            text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'resolving', 'done', 'error', 'cancelled')),
    stage             text NOT NULL DEFAULT 'queued'
        CHECK (stage IN (
            'queued', 'navigating', 'challenge', 'waiting_aio',
            'extracting', 'saving', 'resolving_links',
            'done', 'error', 'cancelled'
        )),
    worker_id         text REFERENCES public.scraper_workers(worker_id),
    run_id            uuid,
    query_id          text,
    opaque_remaining  integer NOT NULL DEFAULT 0 CHECK (opaque_remaining >= 0),
    error_code        text,
    error_message     text,
    created_at        timestamptz NOT NULL DEFAULT now(),
    claimed_at        timestamptz,
    lease_expires_at  timestamptz,
    result_ready_at   timestamptz,
    completed_at      timestamptz,
    updated_at        timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT scrape_jobs_result_fk FOREIGN KEY (run_id, query_id)
        REFERENCES public.queries (run_id, query_id),
    CONSTRAINT scrape_jobs_result_pair CHECK (
        (run_id IS NULL AND query_id IS NULL)
        OR (run_id IS NOT NULL AND query_id IS NOT NULL)
    )
);

-- Fast FIFO claim for queued jobs
CREATE INDEX scrape_jobs_queued_idx
    ON public.scrape_jobs (created_at ASC)
    WHERE status = 'queued';

-- Fast stale-lease sweep
CREATE INDEX scrape_jobs_active_lease_idx
    ON public.scrape_jobs (lease_expires_at ASC)
    WHERE status IN ('running', 'resolving');

-- Fast recent-jobs list & UTC daily cap count
CREATE INDEX scrape_jobs_created_at_idx
    ON public.scrape_jobs (created_at DESC);

-- Atomically claim the oldest queued job using SKIP LOCKED so concurrent
-- workers never double-execute a paid scrape.
CREATE OR REPLACE FUNCTION public.claim_next_scrape_job(
    p_worker_id text,
    p_lease_seconds integer DEFAULT 180
)
RETURNS SETOF public.scrape_jobs
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public
AS $$
BEGIN
    IF p_worker_id IS NULL OR length(btrim(p_worker_id)) NOT BETWEEN 1 AND 64 THEN
        RAISE EXCEPTION 'invalid worker_id';
    END IF;
    IF p_lease_seconds IS NULL OR p_lease_seconds < 1 OR p_lease_seconds > 3600 THEN
        RAISE EXCEPTION 'invalid lease_seconds';
    END IF;

    RETURN QUERY
    WITH next_job AS (
        SELECT j.job_id
        FROM public.scrape_jobs j
        WHERE j.status = 'queued'
        ORDER BY j.created_at ASC, j.job_id ASC
        FOR UPDATE SKIP LOCKED
        LIMIT 1
    )
    UPDATE public.scrape_jobs j
    SET status = 'running',
        stage = 'navigating',
        worker_id = p_worker_id,
        claimed_at = now(),
        lease_expires_at = now() + make_interval(secs => p_lease_seconds),
        updated_at = now()
    FROM next_job
    WHERE j.job_id = next_job.job_id
    RETURNING j.*;
END;
$$;

-- Ensure a rolling UTC daily live scrape_runs row exists and allocate the next
-- unique (query_id, ordinal) slot atomically across concurrent transactions.
CREATE OR REPLACE FUNCTION public.allocate_live_run_slot(
    p_run_id uuid,
    p_label text
)
RETURNS TABLE(run_id uuid, query_id text, ordinal integer)
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public
AS $$
DECLARE
    v_existing_counter integer;
    v_max_query_ordinal integer;
    v_next_ordinal integer;
BEGIN
    IF p_run_id IS NULL THEN
        RAISE EXCEPTION 'p_run_id is required';
    END IF;

    PERFORM pg_advisory_xact_lock(hashtext(p_run_id::text));

    INSERT INTO public.scrape_runs (
        run_id, comparison_id, provider, run_index, label, source_file, captured_at, metadata
    )
    VALUES (
        p_run_id, NULL, 'custom', 1, COALESCE(p_label, ''), '', now(), '{"source":"live_dashboard"}'::jsonb
    )
    ON CONFLICT ON CONSTRAINT scrape_runs_pkey DO NOTHING;

    SELECT CASE
               WHEN (r.metadata ->> 'next_ordinal') ~ '^\d+$'
               THEN (r.metadata ->> 'next_ordinal')::integer
               ELSE 0
           END
    INTO v_existing_counter
    FROM public.scrape_runs r
    WHERE r.run_id = p_run_id
    FOR UPDATE;

    SELECT COALESCE(MAX(q.ordinal), 0)
    INTO v_max_query_ordinal
    FROM public.queries q
    WHERE q.run_id = p_run_id;

    v_next_ordinal := GREATEST(COALESCE(v_existing_counter, 0), v_max_query_ordinal) + 1;

    UPDATE public.scrape_runs r
    SET metadata = jsonb_set(r.metadata, '{next_ordinal}', to_jsonb(v_next_ordinal), true)
    WHERE r.run_id = p_run_id;

    RETURN QUERY
    SELECT p_run_id, 'L' || lpad(v_next_ordinal::text, 4, '0'), v_next_ordinal;
END;
$$;

-- Expire orphaned running/resolving leases and stale queued jobs without
-- ever auto-retrying cost-bearing scrapes.
CREATE OR REPLACE FUNCTION public.expire_stale_scrape_jobs()
RETURNS integer
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = pg_catalog, public
AS $$
DECLARE
    v_running_expired integer := 0;
    v_resolving_expired integer := 0;
    v_queued_expired integer := 0;
BEGIN
    UPDATE public.scrape_jobs
    SET status = 'error',
        stage = 'error',
        error_code = 'worker_lease_expired',
        error_message = 'Local scraper stopped responding before completing the capture.',
        completed_at = now(),
        updated_at = now()
    WHERE status = 'running'
      AND lease_expires_at < now();
    GET DIAGNOSTICS v_running_expired = ROW_COUNT;

    UPDATE public.scrape_jobs
    SET status = 'done',
        stage = 'done',
        completed_at = now(),
        updated_at = now()
    WHERE status = 'resolving'
      AND lease_expires_at < now();
    GET DIAGNOSTICS v_resolving_expired = ROW_COUNT;

    UPDATE public.scrape_jobs
    SET status = 'error',
        stage = 'error',
        error_code = 'queue_timeout',
        error_message = 'No local scraper worker was online to process this job within 15 minutes.',
        completed_at = now(),
        updated_at = now()
    WHERE status = 'queued'
      AND created_at < now() - interval '15 minutes'
      AND NOT EXISTS (
          SELECT 1
          FROM public.scraper_workers w
          WHERE w.status <> 'stopping'
            AND w.last_heartbeat_at >= now() - interval '45 seconds'
      );
    GET DIAGNOSTICS v_queued_expired = ROW_COUNT;

    RETURN v_running_expired + v_resolving_expired + v_queued_expired;
END;
$$;

ALTER TABLE public.scraper_workers ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.scrape_jobs ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.scraper_workers, public.scrape_jobs
    FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.scraper_workers, public.scrape_jobs
    FROM service_role;
GRANT SELECT, INSERT, UPDATE ON TABLE public.scraper_workers, public.scrape_jobs
    TO service_role;

REVOKE ALL ON FUNCTION public.claim_next_scrape_job(text, integer),
    public.allocate_live_run_slot(uuid, text),
    public.expire_stale_scrape_jobs()
    FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.claim_next_scrape_job(text, integer),
    public.allocate_live_run_slot(uuid, text),
    public.expire_stale_scrape_jobs()
    TO service_role;

NOTIFY pgrst, 'reload schema';
COMMIT;
