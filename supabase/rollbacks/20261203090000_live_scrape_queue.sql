-- Optional rollback for 20261203090000_live_scrape_queue.sql.
-- NOT part of forward migration history. Stop live workers before running.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '90s';

DROP FUNCTION IF EXISTS public.expire_stale_scrape_jobs();
DROP FUNCTION IF EXISTS public.allocate_live_run_slot(uuid, text);
DROP FUNCTION IF EXISTS public.claim_next_scrape_job(text, integer);

DROP TABLE IF EXISTS public.scrape_jobs;
DROP TABLE IF EXISTS public.scraper_workers;

NOTIFY pgrst, 'reload schema';
COMMIT;
