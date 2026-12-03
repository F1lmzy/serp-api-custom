"""Unit tests for live_worker.py and aio_scraper stage/redirect hooks."""
from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.error

import aio_scraper
import live_worker


def _sample_native_result(query: str = "test query", *, opaque_link: str | None = None) -> dict:
    ref_link = opaque_link or "https://example.com/article"
    return {
        "search_metadata": {"created_at": "2026-12-03T10:00:00Z"},
        "search_parameters": {
            "engine": "google",
            "q": query,
            "hl": "en",
            "gl": "us",
            "device": "desktop",
            "google_domain": "google.com",
        },
        "ai_overview": {
            "text_blocks": [
                {"type": "paragraph", "snippet": "A live answer.", "reference_indexes": [0]},
            ],
            "references": [
                {"index": 0, "title": "Example Source", "source": "Example", "link": ref_link},
            ],
        },
        "organic_results": [
            {"position": 1, "title": "Organic Hit", "link": ref_link, "snippet": "Snippet text"},
        ],
        "extraction_metadata": {"aio_status": "present"},
    }


class FakeRequestContext:
    def __init__(self, responses_by_call: list[dict[str, tuple[int, dict[str, str]]]]):
        self.responses_by_call = list(responses_by_call)
        self.calls: list[str] = []

    async def get(self, link, *, max_redirects, timeout, headers):
        assert max_redirects == 0
        self.calls.append(link)
        mapping = self.responses_by_call.pop(0) if self.responses_by_call else {}
        status, hdrs = mapping.get(link, (200, {}))
        return SimpleNamespace(status=status, headers=hdrs)


class FakeScraper:
    def __init__(self, *, result=None, error=None, stages=("navigating", "waiting_aio", "extracting"),
                 request_context=None):
        self._result = result
        self._error = error
        self._stages = stages
        self.request_context = request_context or FakeRequestContext([])
        self.entered = 0
        self.exited = 0
        self.search_calls: list[dict] = []
        self.browser = None
        self.page = None
        self._closed = False

    async def __aenter__(self):
        self.entered += 1
        self._closed = False
        self.browser = SimpleNamespace(contexts=[object()], pages=[object()])
        self.page = SimpleNamespace(
            url="https://www.google.com/search?q=test",
            is_closed=lambda: self._closed,
            context=SimpleNamespace(request=self.request_context),
        )
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.exited += 1
        self._closed = True
        self.browser = None
        self.page = None

    async def search(self, query, hl="en", gl="us", *, on_stage=None, resolve_redirects=True):
        self.search_calls.append({"query": query, "hl": hl, "gl": gl, "resolve_redirects": resolve_redirects})
        for stage in self._stages:
            if on_stage is not None:
                await on_stage(stage)
        if self._error is not None:
            raise self._error
        return json.loads(json.dumps(self._result))


class FakeRestClient:
    def __init__(self, jobs: list[dict] | None = None):
        self.jobs = list(jobs or [])
        self.heartbeats: list[dict] = []
        self.job_updates: list[tuple[str, dict]] = []
        self.inserted_queries: list[dict] = []
        self.patched_queries: list[tuple[str, str, dict]] = []
        self.expire_calls = 0
        self._ordinal = 0

    async def upsert_worker(self, row: dict) -> None:
        self.heartbeats.append(dict(row))

    async def claim_next_job(self, worker_id: str, lease_seconds: int) -> dict | None:
        if not self.jobs:
            return None
        return self.jobs.pop(0)

    async def allocate_live_run_slot(self, run_id: str, label: str) -> dict:
        self._ordinal += 1
        return {"run_id": run_id, "query_id": f"L{self._ordinal:04d}", "ordinal": self._ordinal}

    async def expire_stale_jobs(self) -> int:
        self.expire_calls += 1
        return 0

    async def insert_query(self, row: dict) -> None:
        self.inserted_queries.append(json.loads(json.dumps(row)))

    async def patch_query(self, run_id: str, query_id: str, fields: dict) -> None:
        self.patched_queries.append((run_id, query_id, json.loads(json.dumps(fields))))

    async def update_job(self, job_id: str, fields: dict) -> None:
        self.job_updates.append((job_id, json.loads(json.dumps(fields))))


def _config(tmp_dir: str, **overrides) -> live_worker.WorkerConfig:
    defaults = dict(
        project_id="a" * 20,
        secret_key="sb_secret_TEST_ONLY",
        worker_id="test-worker-1",
        browser="firefox",
        proxy_mode="direct",
        headless=True,
        poll_seconds=0.05,
        heartbeat_seconds=0.1,
        sweep_seconds=60.0,
        lease_seconds=180,
        max_jobs_before_recycle=50,
        resolve_settle_seconds=0.05,
        shutdown_timeout_seconds=5.0,
        heartbeat_file=Path(tmp_dir) / "heartbeat",
    )
    defaults.update(overrides)
    return live_worker.WorkerConfig(**defaults)


class LiveWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_phase1_fast_save_and_phase2_deferred_redirect_patch(self):
        opaque = "https://www.google.com/goto?url=opaqueToken123"
        # Pass 1 returns 200 interstitial (unresolved); Pass 2 returns 302 destination.
        req_ctx = FakeRequestContext([
            {opaque: (200, {})},
            {opaque: (302, {"location": "https://destination.example/final"})},
        ])
        scraper = FakeScraper(
            result=_sample_native_result("live redirect test", opaque_link=opaque),
            stages=("navigating", "challenge", "waiting_aio", "extracting"),
            request_context=req_ctx,
        )
        client = FakeRestClient()
        with tempfile.TemporaryDirectory() as tmp:
            worker = live_worker.LiveScrapeWorker(
                _config(tmp, resolve_settle_seconds=0.15),
                client,
                scraper_factory=lambda: scraper,
            )
            job = {
                "job_id": "11111111-1111-4111-8111-111111111111",
                "query": "live redirect test",
                "hl": "en",
                "gl": "us",
                "resolve_redirects": True,
            }

            await worker.process_job(job)

            # Immediately after Phase 1 (before 0.15s settle sleep finishes):
            # - search ran with resolve_redirects=False
            # - stages were reported in order
            # - queries row is already inserted with opaque link and opaque warning
            # - scrape_jobs is in status='resolving' with result_ready_at populated
            self.assertEqual(len(scraper.search_calls), 1)
            self.assertFalse(scraper.search_calls[0]["resolve_redirects"])
            stages = [u[1]["stage"] for u in client.job_updates if "stage" in u[1]]
            self.assertEqual(stages, ["navigating", "challenge", "waiting_aio", "extracting", "saving", "resolving_links"])
            self.assertEqual(len(client.inserted_queries), 1)
            inserted = client.inserted_queries[0]
            self.assertEqual(inserted["query_id"], "L0001")
            self.assertEqual(inserted["ordinal"], 1)
            self.assertIn("opaque_google_redirect_url", inserted["warnings"])
            self.assertEqual(inserted["aio_response"]["references"][0]["link"], opaque)
            resolving_update = client.job_updates[-1][1]
            self.assertEqual(resolving_update["status"], "resolving")
            self.assertIsNotNone(resolving_update["result_ready_at"])
            self.assertEqual(resolving_update["opaque_remaining"], 1)
            self.assertEqual(len(client.patched_queries), 0)

            # Wait for background Phase-2 task to finish
            await asyncio.gather(*list(worker._phase2_tasks))

            self.assertEqual(len(client.patched_queries), 1)
            run_id, query_id, patch_fields = client.patched_queries[0]
            self.assertEqual(run_id, inserted["run_id"])
            self.assertEqual(query_id, "L0001")
            self.assertEqual(patch_fields["aio_response"]["references"][0]["link"], "https://destination.example/final")
            self.assertEqual(patch_fields["organic_results"][0]["link"], "https://destination.example/final")
            self.assertNotIn("opaque_google_redirect_url", patch_fields["warnings"])

            final_update = client.job_updates[-1][1]
            self.assertEqual(final_update["status"], "done")
            self.assertEqual(final_update["stage"], "done")
            self.assertEqual(final_update["opaque_remaining"], 0)
            self.assertIsNotNone(final_update["completed_at"])

            await worker._close_browser()

    async def test_scrape_level_error_preserves_diagnostic_query_row(self):
        scraper = FakeScraper(
            error=aio_scraper.ChallengeDetected(
                "CAPTCHA blocked with TWOCAPTCHA_SECRET_999 at https://www.google.com/sorry?q=secret",
                website_url="https://www.google.com/sorry?continue=secret",
            ),
            stages=("navigating", "challenge"),
        )
        client = FakeRestClient()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"TWOCAPTCHA_API_KEY": "TWOCAPTCHA_SECRET_999"}):
            worker = live_worker.LiveScrapeWorker(_config(tmp), client, scraper_factory=lambda: scraper)
            job = {
                "job_id": "22222222-2222-4222-8222-222222222222",
                "query": "blocked query",
                "hl": "en",
                "gl": "us",
                "resolve_redirects": True,
            }
            await worker.process_job(job)

            self.assertEqual(len(client.inserted_queries), 1)
            row = client.inserted_queries[0]
            self.assertEqual(row["status"], "error")
            self.assertEqual(row["capture_status"], "error")
            self.assertEqual(row["aio_status"], "error")
            self.assertEqual(row["error_code"], "CAPTCHA_REQUIRED")
            self.assertNotIn("TWOCAPTCHA_SECRET_999", row["error_message"])
            self.assertNotIn("?q=secret", row["error_message"])

            final_update = client.job_updates[-1][1]
            self.assertEqual(final_update["status"], "done")
            self.assertEqual(final_update["run_id"], row["run_id"])
            self.assertEqual(final_update["query_id"], row["query_id"])
            await worker._close_browser()

    async def test_infrastructure_failure_redacts_secrets_and_marks_job_error(self):
        scraper = FakeScraper(
            error=RuntimeError("crash with sb_secret_TOPSECRET123 and https://example.test/p?token=abc"),
            stages=("navigating",),
        )
        client = FakeRestClient()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"SUPABASE_SECRET_KEY": "sb_secret_TOPSECRET123"}):
            worker = live_worker.LiveScrapeWorker(_config(tmp), client, scraper_factory=lambda: scraper)
            job = {
                "job_id": "33333333-3333-4333-8333-333333333333",
                "query": "infra fail",
                "hl": "en",
                "gl": "us",
                "resolve_redirects": False,
            }
            await worker.process_job(job)

            self.assertEqual(len(client.inserted_queries), 0)
            final_update = client.job_updates[-1][1]
            self.assertEqual(final_update["status"], "error")
            self.assertEqual(final_update["stage"], "error")
            self.assertEqual(final_update["error_code"], "worker_error")
            self.assertNotIn("sb_secret_TOPSECRET123", final_update["error_message"])
            self.assertNotIn("token=abc", final_update["error_message"])
            self.assertIn("<redacted>", final_update["error_message"])

    async def test_graceful_shutdown_wakes_phase2_and_closes_browser(self):
        opaque = "https://www.google.com/goto?url=shutdownOpaque"
        req_ctx = FakeRequestContext([{opaque: (200, {})}])
        scraper = FakeScraper(
            result=_sample_native_result("shutdown test", opaque_link=opaque),
            request_context=req_ctx,
        )
        job = {
            "job_id": "44444444-4444-4444-8444-444444444444",
            "query": "shutdown test",
            "hl": "en",
            "gl": "us",
            "resolve_redirects": True,
        }
        client = FakeRestClient(jobs=[job])
        with tempfile.TemporaryDirectory() as tmp:
            worker = live_worker.LiveScrapeWorker(
                _config(tmp, resolve_settle_seconds=30.0, poll_seconds=0.05),
                client,
                scraper_factory=lambda: scraper,
            )

            async def trigger_stop():
                while not worker._phase2_tasks:
                    await asyncio.sleep(0.02)
                worker.request_stop()

            stopper = asyncio.create_task(trigger_stop())
            await asyncio.wait_for(worker.run(), timeout=3.0)
            await stopper

            self.assertTrue(Path(tmp, "heartbeat").is_file())
            self.assertEqual(scraper.exited, 1)
            self.assertEqual(client.heartbeats[-1]["status"], "stopping")
            # Phase-2 job finalized cleanly as done without waiting 30s
            final_update = client.job_updates[-1][1]
            self.assertEqual(final_update["status"], "done")
            self.assertEqual(final_update["stage"], "done")

    async def test_idle_browser_recycle_respects_threshold(self):
        created: list[FakeScraper] = []

        def factory():
            s = FakeScraper(result=_sample_native_result("recycle"))
            created.append(s)
            return s

        client = FakeRestClient()
        with tempfile.TemporaryDirectory() as tmp:
            worker = live_worker.LiveScrapeWorker(
                _config(tmp, max_jobs_before_recycle=1),
                client,
                scraper_factory=factory,
            )
            await worker.process_job({
                "job_id": "55555555-5555-4555-8555-555555555555",
                "query": "recycle",
                "hl": "en",
                "gl": "us",
                "resolve_redirects": False,
            })
            self.assertEqual(len(created), 1)
            self.assertEqual(created[0].exited, 0)
            # Idle poll triggers recycle
            worked = await worker._poll_once()
            self.assertFalse(worked)
            self.assertEqual(len(created), 2)
            self.assertEqual(created[0].exited, 1)
            self.assertEqual(created[1].entered, 1)
            await worker._close_browser()

    async def test_aio_scraper_search_emits_stages_and_respects_resolve_redirects_flag(self):
        html = """<html><body><div id="rso"><div class="g"><a href="https://www.google.com/goto?url=opaqueToken"><h3>Title</h3></a></div></div></body></html>"""

        class FakeLocator:
            async def count(self):
                return 0

        class FakePage:
            url = "https://www.google.com/search?q=stage-test"
            async def goto(self, url, **kwargs):
                pass
            async def wait_for_timeout(self, ms):
                pass
            async def content(self):
                return html
            async def evaluate(self, script, *args):
                return html
            def get_by_role(self, *args, **kwargs):
                return FakeLocator()

        scraper = aio_scraper.GoogleAIOScraper(engine="firefox", headless=True, proxy={})
        scraper.page = FakePage()
        seen_stages = []

        async def record_stage(stage):
            seen_stages.append(stage)

        async def fast_wait(page, poll_ms=20000):
            return False

        scraper._wait_for_aio_answer = fast_wait

        with patch("aio_scraper.resolve_redirect_links") as mock_resolve:
            result = await scraper.search("stage-test", on_stage=record_stage, resolve_redirects=False)
            mock_resolve.assert_not_called()

        self.assertEqual(seen_stages, ["navigating", "waiting_aio", "extracting"])
        self.assertEqual(result["search_parameters"]["q"], "stage-test")


class RestClientAndConfigTests(unittest.TestCase):
    def test_daily_run_identity_is_deterministic_per_utc_day(self):
        from datetime import datetime, timezone
        id1, label1 = live_worker.daily_run_identity(datetime(2026, 12, 3, 0, 1, tzinfo=timezone.utc))
        id2, label2 = live_worker.daily_run_identity(datetime(2026, 12, 3, 23, 59, tzinfo=timezone.utc))
        id3, label3 = live_worker.daily_run_identity(datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(id1, id2)
        self.assertNotEqual(id1, id3)
        self.assertEqual(label1, "Live Dashboard · 2026-12-03")
        self.assertEqual(label3, "Live Dashboard · 2026-12-04")

    @patch("live_worker.urllib.request.build_opener")
    def test_rest_client_fixed_origin_headers_and_secret_isolation(self, build):
        build.return_value.open.return_value = io.BytesIO(b'[{"run_id":"r1","query_id":"L0001","ordinal":1}]')
        client = live_worker.SupabaseRestClient("a" * 20, "sb_secret_KEY123")
        slot = asyncio.run(client.allocate_live_run_slot("11111111-1111-4111-8111-111111111111", "Live"))
        self.assertEqual(slot["query_id"], "L0001")
        request = build.return_value.open.call_args.args[0]
        self.assertEqual(request.full_url, f"https://{'a' * 20}.supabase.co/rest/v1/rpc/allocate_live_run_slot")
        self.assertEqual(request.get_header("Apikey"), "sb_secret_KEY123")
        self.assertEqual(request.get_header("Authorization"), "Bearer sb_secret_KEY123")
        self.assertIs(build.call_args.args[0], live_worker._NoRedirect)

        build.return_value.open.side_effect = urllib.error.HTTPError(
            "https://private.test", 500, "sb_secret_KEY123", {}, None
        )
        with self.assertRaises(live_worker.RestError) as ctx:
            asyncio.run(client.expire_stale_jobs())
        self.assertNotIn("sb_secret_KEY123", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
