"""Local Docker live-scrape worker polling Supabase via outbound HTTPS only.

Claims queued jobs atomically via PostgREST RPCs, reuses one warm
GoogleAIOScraper browser session, saves complete JSONB responses into the
existing scrape_runs/queries tables, and defers Pass-2 redirect resolution to a
background task so dashboard users see captures immediately.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import aio_scraper
from redirect_resolver import (
    GOOGLE,
    apply_redirect_resolutions,
    collect_opaque_links,
    observe_redirects,
)
from search_export import capture_status_for_aio, normalize_response
from serpapi_client import sanitize
from supabase_results import (
    _NoRedirect,
    _response_row,
    sanitize_error_message,
    secrets as _base_secrets,
)

_PROJECT_REF = re.compile(r"[a-z0-9]{20}\Z")
_WORKER_ID = re.compile(r"[^\x00-\x1f]{1,64}\Z")
LIVE_RUN_NAMESPACE = uuid.UUID("7a4f4c6e-9b85-4f88-9c6b-8c2d5e6f1a01")


class ConfigurationError(ValueError):
    """Worker environment configuration is invalid."""


class RestError(RuntimeError):
    """PostgREST request failed without exposing credentials or raw bodies."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _secrets() -> tuple[str, ...]:
    extra = [os.environ[k] for k in ("LIVE_SCRAPE_TOKEN",) if os.environ.get(k)]
    return (*_base_secrets(), *extra)


def safe_error(message) -> str:
    text = sanitize(sanitize_error_message(message, _secrets()), _secrets())
    if not isinstance(text, str):
        text = str(text)
    return text[:500]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(when: datetime | None = None) -> str:
    return (when or _utc_now()).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def daily_run_identity(now: datetime | None = None) -> tuple[str, str]:
    """Deterministic UTC-day run UUID and human label for live dashboard captures."""
    day = (now or _utc_now()).astimezone(timezone.utc).strftime("%Y-%m-%d")
    run_id = str(uuid.uuid5(LIVE_RUN_NAMESPACE, f"live-dashboard:{day}"))
    return run_id, f"Live Dashboard · {day}"


def build_query_row(result: dict, *, run_id: str, query_id: str, ordinal: int, captured_at: str) -> dict:
    """Normalize and validate one live capture into the exact public.queries row shape."""
    cleaned = sanitize(result, _secrets())
    record = normalize_response(
        cleaned,
        provider="custom",
        query_id=query_id,
        snapshot_id=f"{run_id}:{query_id}",
        source_file="live_dashboard",
        captured_at=captured_at,
    )
    if any(warning.startswith("invalid_") for warning in record["warnings"]):
        raise ValueError("native response contains malformed scoped content")
    record["provenance"]["run_index"] = 1
    record["capture_status"] = capture_status_for_aio(record["aio_status"])
    return _response_row(record, run_id, ordinal)


def _float_env(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be a number") from exc
    if not math.isfinite(value) or value < minimum:
        raise ConfigurationError(f"{name} must be >= {minimum}")
    return value


def _int_env(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer") from exc
    if value < minimum:
        raise ConfigurationError(f"{name} must be >= {minimum}")
    return value


@dataclass(frozen=True)
class WorkerConfig:
    project_id: str
    secret_key: str
    worker_id: str = "local-docker-1"
    browser: str = "firefox"
    proxy_mode: str = "dataimpulse"
    headless: bool = True
    poll_seconds: float = 1.5
    heartbeat_seconds: float = 15.0
    sweep_seconds: float = 60.0
    lease_seconds: int = 180
    max_jobs_before_recycle: int = 50
    resolve_settle_seconds: float = 45.0
    shutdown_timeout_seconds: float = 35.0
    timeout_ms: int = 90000
    heartbeat_file: Path = Path("/tmp/worker_heartbeat")

    @classmethod
    def from_env(cls) -> WorkerConfig:
        project_id = os.getenv("SUPABASE_PROJECT_ID", "").strip()
        secret_key = os.getenv("SUPABASE_SECRET_KEY", "").strip()
        if not _PROJECT_REF.fullmatch(project_id):
            raise ConfigurationError("SUPABASE_PROJECT_ID must be a 20-character project reference")
        if not secret_key:
            raise ConfigurationError("SUPABASE_SECRET_KEY is required")

        worker_id = os.getenv("LIVE_WORKER_ID", "local-docker-1").strip()
        if not worker_id or not _WORKER_ID.fullmatch(worker_id):
            raise ConfigurationError("LIVE_WORKER_ID must be 1-64 printable characters")

        browser = os.getenv("GOOGLE_AIO_BROWSER", "firefox").strip().lower()
        if browser not in ("firefox", "chromium"):
            raise ConfigurationError("GOOGLE_AIO_BROWSER must be 'firefox' or 'chromium'")

        proxy_mode = os.getenv("GOOGLE_AIO_PROXY", "dataimpulse").strip().lower()
        if proxy_mode not in ("dataimpulse", "direct"):
            raise ConfigurationError("GOOGLE_AIO_PROXY must be 'dataimpulse' or 'direct'")

        headless = os.getenv("GOOGLE_AIO_HEADLESS", "1").strip() != "0"
        heartbeat_file = Path(os.getenv("LIVE_HEARTBEAT_FILE", "/tmp/worker_heartbeat"))

        return cls(
            project_id=project_id,
            secret_key=secret_key,
            worker_id=worker_id,
            browser=browser,
            proxy_mode=proxy_mode,
            headless=headless,
            poll_seconds=_float_env("LIVE_POLL_SECONDS", 1.5, minimum=0.1),
            heartbeat_seconds=_float_env("LIVE_HEARTBEAT_SECONDS", 15.0, minimum=1.0),
            sweep_seconds=_float_env("LIVE_SWEEP_SECONDS", 60.0, minimum=5.0),
            lease_seconds=_int_env("LIVE_LEASE_SECONDS", 180, minimum=30),
            max_jobs_before_recycle=_int_env("LIVE_MAX_JOBS_BEFORE_RECYCLE", 50, minimum=1),
            resolve_settle_seconds=_float_env("LIVE_RESOLVE_SETTLE_SECONDS", 45.0, minimum=0.0),
            shutdown_timeout_seconds=_float_env("LIVE_SHUTDOWN_TIMEOUT_SECONDS", 35.0, minimum=1.0),
            timeout_ms=_int_env("LIVE_SCRAPE_TIMEOUT_MS", 90000, minimum=5000),
            heartbeat_file=heartbeat_file,
        )


class SupabaseRestClient:
    """Fixed-origin PostgREST client using service_role secret key and no redirects."""

    def __init__(self, project_id: str, secret_key: str, *, timeout: float = 25.0):
        if not isinstance(project_id, str) or not _PROJECT_REF.fullmatch(project_id):
            raise ConfigurationError("SUPABASE_PROJECT_ID must be a 20-character project reference")
        if not isinstance(secret_key, str) or not secret_key.strip():
            raise ConfigurationError("SUPABASE_SECRET_KEY is required")
        self.base_url = f"https://{project_id}.supabase.co/rest/v1/"
        self.secret_key = secret_key
        self.timeout = timeout

    def _request_sync(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        payload=None,
        prefer: str | None = None,
    ):
        url = self.base_url + path.lstrip("/")
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {
            "apikey": self.secret_key,
            "Authorization": f"Bearer {self.secret_key}",
            "Accept": "application/json",
        }
        data = None
        if payload is not None:
            data = json.dumps(payload, allow_nan=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if prefer:
            headers["Prefer"] = prefer
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.build_opener(_NoRedirect).open(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            raise RestError(f"Supabase PostgREST {method} {path} failed with HTTP {code}", status=code) from None
        except (urllib.error.URLError, OSError) as exc:
            raise RestError(f"Supabase PostgREST transport failed ({type(exc).__name__})") from None
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            raise RestError("Supabase PostgREST returned invalid JSON") from None

    async def _request(self, method: str, path: str, **kwargs):
        return await asyncio.to_thread(self._request_sync, method, path, **kwargs)

    async def upsert_worker(self, row: dict) -> None:
        await self._request(
            "POST",
            "scraper_workers",
            params={"on_conflict": "worker_id"},
            payload=row,
            prefer="resolution=merge-duplicates,return=minimal",
        )

    async def claim_next_job(self, worker_id: str, lease_seconds: int) -> dict | None:
        rows = await self._request(
            "POST",
            "rpc/claim_next_scrape_job",
            payload={"p_worker_id": worker_id, "p_lease_seconds": lease_seconds},
        )
        if not rows:
            return None
        if not isinstance(rows, list) or not isinstance(rows[0], dict):
            raise RestError("Unexpected claim_next_scrape_job response shape")
        return rows[0]

    async def allocate_live_run_slot(self, run_id: str, label: str) -> dict:
        rows = await self._request(
            "POST",
            "rpc/allocate_live_run_slot",
            payload={"p_run_id": run_id, "p_label": label},
        )
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise RestError("Unexpected allocate_live_run_slot response shape")
        return rows[0]

    async def expire_stale_jobs(self) -> int:
        result = await self._request("POST", "rpc/expire_stale_scrape_jobs", payload={})
        if isinstance(result, int) and not isinstance(result, bool):
            return result
        return 0

    async def insert_query(self, row: dict) -> None:
        await self._request("POST", "queries", payload=row, prefer="return=minimal")

    async def patch_query(self, run_id: str, query_id: str, fields: dict) -> None:
        await self._request(
            "PATCH",
            "queries",
            params={"run_id": f"eq.{run_id}", "query_id": f"eq.{query_id}"},
            payload=fields,
            prefer="return=minimal",
        )

    async def update_job(self, job_id: str, fields: dict) -> None:
        await self._request(
            "PATCH",
            "scrape_jobs",
            params={"job_id": f"eq.{job_id}"},
            payload=fields,
            prefer="return=minimal",
        )


def _browser_is_healthy(scraper) -> bool:
    if scraper is None or scraper.browser is None or scraper.page is None:
        return False
    try:
        if scraper.page.is_closed():
            return False
        contexts = getattr(scraper.browser, "contexts", None)
        if contexts is not None:
            return bool(contexts)
        pages = getattr(scraper.browser, "pages", None)
        if pages is not None:
            return bool(pages)
    except Exception:
        return False
    return True


class LiveScrapeWorker:
    """Long-running queue worker managing a warm browser and deferred link resolution."""

    def __init__(self, config: WorkerConfig, client: SupabaseRestClient, *, scraper_factory=None):
        self.config = config
        self.client = client
        self._scraper_factory = scraper_factory or self._default_scraper_factory
        self._scraper = None
        self._started_at = _utc_iso()
        self._worker_status = "idle"
        self._current_job_id: str | None = None
        self._stopping = False
        self._stop_event = asyncio.Event()
        self._browser_lock = asyncio.Lock()
        self._phase2_sem = asyncio.Semaphore(2)
        self._phase2_tasks: set[asyncio.Task] = set()
        self._jobs_since_recycle = 0
        self._active_job_task: asyncio.Task | None = None

    def _default_scraper_factory(self):
        return aio_scraper.GoogleAIOScraper(
            engine=self.config.browser,
            headless=self.config.headless,
            proxy_mode=self.config.proxy_mode,
            timeout_ms=self.config.timeout_ms,
        )

    def request_stop(self) -> None:
        if not self._stopping:
            self._stopping = True
            self._worker_status = "stopping"
            self._stop_event.set()
            print("[live-worker] shutdown requested; draining active work", file=sys.stderr, flush=True)

    def _touch_heartbeat_file(self) -> None:
        try:
            self.config.heartbeat_file.parent.mkdir(parents=True, exist_ok=True)
            self.config.heartbeat_file.write_text(f"{_utc_iso()}\n", encoding="utf-8")
        except OSError as exc:
            print(f"[live-worker] heartbeat file write failed: {safe_error(exc)}", file=sys.stderr, flush=True)

    async def send_heartbeat(self) -> None:
        row = {
            "worker_id": self.config.worker_id,
            "status": "stopping" if self._stopping else self._worker_status,
            "browser": self.config.browser,
            "proxy_mode": self.config.proxy_mode,
            "current_job_id": self._current_job_id,
            "started_at": self._started_at,
            "last_heartbeat_at": _utc_iso(),
            "metadata": {
                "jobs_since_recycle": self._jobs_since_recycle,
                "active_resolving_tasks": len(self._phase2_tasks),
            },
        }
        await self.client.upsert_worker(row)
        self._touch_heartbeat_file()

    async def _close_browser(self) -> None:
        scraper = self._scraper
        self._scraper = None
        if scraper is not None:
            try:
                await scraper.__aexit__(None, None, None)
            except Exception as exc:
                print(f"[live-worker] browser close warning: {safe_error(exc)}", file=sys.stderr, flush=True)

    async def _ensure_browser(self) -> None:
        if _browser_is_healthy(self._scraper):
            return
        await self._close_browser()
        scraper = self._scraper_factory()
        await scraper.__aenter__()
        self._scraper = scraper

    async def _maybe_recycle_browser(self) -> None:
        if self._jobs_since_recycle < self.config.max_jobs_before_recycle:
            return
        if self._phase2_tasks or self._stopping:
            return
        async with self._browser_lock:
            if self._phase2_tasks or self._stopping:
                return
            print(f"[live-worker] recycling browser after {self._jobs_since_recycle} jobs", file=sys.stderr, flush=True)
            await self._close_browser()
            await self._ensure_browser()
            self._jobs_since_recycle = 0

    def _page_referer(self) -> str:
        url = str(getattr(self._scraper.page, "url", "") or "")
        return url if url.startswith(("http://", "https://")) else GOOGLE + "/search"

    async def _report_stage(self, job_id: str, stage: str) -> None:
        try:
            await self.client.update_job(job_id, {"stage": stage, "updated_at": _utc_iso()})
        except Exception as exc:
            print(f"[live-worker] stage update failed ({stage}): {safe_error(exc)}", file=sys.stderr, flush=True)

    async def process_job(self, job: dict) -> None:
        """Execute Phase 1 for a claimed job and schedule Phase 2 if opaque links remain."""
        job_id = job["job_id"]
        query = job["query"]
        hl = job.get("hl") or "en"
        gl = job.get("gl") or "us"
        resolve_redirects = bool(job.get("resolve_redirects", True))

        self._current_job_id = job_id
        self._worker_status = "busy"
        try:
            await self.send_heartbeat()
        except Exception as exc:
            print(f"[live-worker] busy heartbeat warning: {safe_error(exc)}", file=sys.stderr, flush=True)

        try:
            async with self._browser_lock:
                await self._ensure_browser()

                async def on_stage(stage: str) -> None:
                    await self._report_stage(job_id, stage)

                try:
                    result = await self._scraper.search(
                        query, hl, gl, on_stage=on_stage, resolve_redirects=False
                    )
                except (aio_scraper.ChallengeDetected, aio_scraper.CaptchaSolverError, aio_scraper.ScrapeError) as exc:
                    code = (
                        "CAPTCHA_REQUIRED"
                        if isinstance(exc, aio_scraper.ChallengeDetected)
                        else "CAPTCHA_SOLVER_ERROR"
                        if isinstance(exc, aio_scraper.CaptchaSolverError)
                        else "SCRAPE_ERROR"
                    )
                    result = aio_scraper._error_result(code, safe_error(exc), query, hl, gl)

                pending: list[str] = []
                resolutions: dict[str, str] = {}
                unresolved: list[str] = []
                referer = self._page_referer()
                request_context = None

                if resolve_redirects and "error" not in result:
                    pending = collect_opaque_links(result)[:50]
                    if pending:
                        try:
                            request_context = self._scraper.page.context.request
                            resolutions = await observe_redirects(
                                request_context,
                                pending,
                                referer,
                                deadline=time.monotonic() + 30.0,
                                per_link_timeout_ms=10000,
                                concurrency=4,
                            )
                            apply_redirect_resolutions(result, resolutions)
                            unresolved = [link for link in pending if link not in resolutions]
                        except Exception as exc:
                            print(f"[live-worker] pass-1 redirect error: {safe_error(exc)}", file=sys.stderr, flush=True)
                            unresolved = []
                        result.setdefault("extraction_metadata", {})["redirect_resolution"] = {
                            "attempted": len(pending),
                            "resolved": len(resolutions),
                        }

                await self._report_stage(job_id, "saving")
                captured_at = (
                    (result.get("search_metadata") or {}).get("created_at")
                    or _utc_iso()
                )
                run_id, label = daily_run_identity()
                slot = await self.client.allocate_live_run_slot(run_id, label)
                query_row = build_query_row(
                    result,
                    run_id=slot["run_id"],
                    query_id=slot["query_id"],
                    ordinal=slot["ordinal"],
                    captured_at=captured_at,
                )
                await self.client.insert_query(query_row)

                ready_iso = _utc_iso()
                if unresolved and resolve_redirects and request_context is not None and not self._stopping:
                    resolve_lease = _utc_iso(_utc_now() + timedelta(seconds=max(90, int(self.config.resolve_settle_seconds) + 45)))
                    await self.client.update_job(
                        job_id,
                        {
                            "run_id": slot["run_id"],
                            "query_id": slot["query_id"],
                            "result_ready_at": ready_iso,
                            "opaque_remaining": len(unresolved),
                            "status": "resolving",
                            "stage": "resolving_links",
                            "lease_expires_at": resolve_lease,
                            "updated_at": ready_iso,
                        },
                    )
                    self._spawn_phase2(
                        job_id=job_id,
                        slot=slot,
                        captured_at=captured_at,
                        result=result,
                        unresolved=unresolved,
                        referer=referer,
                        request_context=request_context,
                        attempted_count=len(pending),
                        resolved_count=len(resolutions),
                    )
                else:
                    await self.client.update_job(
                        job_id,
                        {
                            "run_id": slot["run_id"],
                            "query_id": slot["query_id"],
                            "result_ready_at": ready_iso,
                            "opaque_remaining": len(unresolved),
                            "status": "done",
                            "stage": "done",
                            "completed_at": ready_iso,
                            "updated_at": ready_iso,
                        },
                    )

                self._jobs_since_recycle += 1
        except Exception as exc:
            error_code = "storage_error" if isinstance(exc, RestError) else "worker_error"
            message = safe_error(exc) or "Local scraper encountered an unexpected error."
            print(f"[live-worker] job {job_id} failed ({error_code}): {message}", file=sys.stderr, flush=True)
            if not isinstance(exc, RestError):
                await self._close_browser()
            now_iso = _utc_iso()
            try:
                await self.client.update_job(
                    job_id,
                    {
                        "status": "error",
                        "stage": "error",
                        "error_code": error_code,
                        "error_message": message,
                        "completed_at": now_iso,
                        "updated_at": now_iso,
                    },
                )
            except Exception as update_exc:
                print(f"[live-worker] failed to record job error: {safe_error(update_exc)}", file=sys.stderr, flush=True)
        finally:
            self._current_job_id = None
            self._worker_status = "stopping" if self._stopping else "idle"
            try:
                await self.send_heartbeat()
            except Exception as exc:
                print(f"[live-worker] idle heartbeat warning: {safe_error(exc)}", file=sys.stderr, flush=True)

    def _spawn_phase2(
        self,
        *,
        job_id: str,
        slot: dict,
        captured_at: str,
        result: dict,
        unresolved: list[str],
        referer: str,
        request_context,
        attempted_count: int,
        resolved_count: int,
    ) -> None:
        task = asyncio.create_task(
            self._run_phase2(
                job_id=job_id,
                slot=slot,
                captured_at=captured_at,
                result=result,
                unresolved=unresolved,
                referer=referer,
                request_context=request_context,
                attempted_count=attempted_count,
                resolved_count=resolved_count,
            ),
            name=f"phase2-{job_id}",
        )
        self._phase2_tasks.add(task)
        task.add_done_callback(self._phase2_tasks.discard)

    async def _run_phase2(
        self,
        *,
        job_id: str,
        slot: dict,
        captured_at: str,
        result: dict,
        unresolved: list[str],
        referer: str,
        request_context,
        attempted_count: int,
        resolved_count: int,
    ) -> None:
        still_unresolved = len(unresolved)
        try:
            async with self._phase2_sem:
                if self.config.resolve_settle_seconds > 0:
                    try:
                        await asyncio.wait_for(
                            self._stop_event.wait(),
                            timeout=self.config.resolve_settle_seconds,
                        )
                        # Stop requested during settle wait; finalize as done immediately.
                        return
                    except asyncio.TimeoutError:
                        pass

                if self._stopping:
                    return

                extra = await observe_redirects(
                    request_context,
                    unresolved,
                    referer,
                    deadline=time.monotonic() + 45.0,
                    per_link_timeout_ms=10000,
                    concurrency=4,
                )
                still_unresolved = sum(1 for link in unresolved if link not in extra)
                if extra:
                    apply_redirect_resolutions(result, extra)
                    result.setdefault("extraction_metadata", {})["redirect_resolution"] = {
                        "attempted": attempted_count,
                        "resolved": resolved_count + len(extra),
                    }
                    updated_row = build_query_row(
                        result,
                        run_id=slot["run_id"],
                        query_id=slot["query_id"],
                        ordinal=slot["ordinal"],
                        captured_at=captured_at,
                    )
                    await self.client.patch_query(
                        slot["run_id"],
                        slot["query_id"],
                        {
                            "aio_response": updated_row["aio_response"],
                            "organic_results": updated_row["organic_results"],
                            "warnings": updated_row["warnings"],
                        },
                    )
        except Exception as exc:
            print(f"[live-worker] phase-2 redirect resolution warning ({job_id}): {safe_error(exc)}", file=sys.stderr, flush=True)
        finally:
            done_iso = _utc_iso()
            try:
                await self.client.update_job(
                    job_id,
                    {
                        "status": "done",
                        "stage": "done",
                        "opaque_remaining": still_unresolved,
                        "completed_at": done_iso,
                        "updated_at": done_iso,
                    },
                )
            except Exception as exc:
                print(f"[live-worker] phase-2 completion update failed ({job_id}): {safe_error(exc)}", file=sys.stderr, flush=True)

    async def _heartbeat_loop(self) -> None:
        last_sweep = 0.0
        while not self._stopping:
            try:
                await self.send_heartbeat()
            except Exception as exc:
                print(f"[live-worker] heartbeat failed: {safe_error(exc)}", file=sys.stderr, flush=True)

            now = time.monotonic()
            if now - last_sweep >= self.config.sweep_seconds:
                last_sweep = now
                try:
                    expired = await self.client.expire_stale_jobs()
                    if expired:
                        print(f"[live-worker] expired {expired} stale scrape job(s)", file=sys.stderr, flush=True)
                except Exception as exc:
                    print(f"[live-worker] stale job sweep failed: {safe_error(exc)}", file=sys.stderr, flush=True)

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.config.heartbeat_seconds)
            except asyncio.TimeoutError:
                pass

    async def _poll_once(self) -> bool:
        job = await self.client.claim_next_job(self.config.worker_id, self.config.lease_seconds)
        if not job:
            await self._maybe_recycle_browser()
            return False
        self._active_job_task = asyncio.create_task(self.process_job(job), name=f"job-{job['job_id']}")
        try:
            await self._active_job_task
        finally:
            self._active_job_task = None
        return True

    async def run(self) -> None:
        await self._ensure_browser()
        await self.send_heartbeat()
        heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name="heartbeat-loop")
        try:
            while not self._stopping:
                try:
                    worked = await self._poll_once()
                except Exception as exc:
                    print(f"[live-worker] poll error: {safe_error(exc)}", file=sys.stderr, flush=True)
                    worked = False
                if not worked and not self._stopping:
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=self.config.poll_seconds)
                    except asyncio.TimeoutError:
                        pass
        finally:
            self._stopping = True
            self._worker_status = "stopping"
            self._stop_event.set()
            try:
                await self.send_heartbeat()
            except Exception:
                pass
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass

            pending = [t for t in [self._active_job_task, *self._phase2_tasks] if t is not None and not t.done()]
            if pending:
                done, still_running = await asyncio.wait(pending, timeout=self.config.shutdown_timeout_seconds)
                for task in still_running:
                    task.cancel()
                if still_running:
                    await asyncio.gather(*still_running, return_exceptions=True)

            await self._close_browser()


async def _run_worker(config: WorkerConfig) -> int:
    client = SupabaseRestClient(config.project_id, config.secret_key)
    worker = LiveScrapeWorker(config, client)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, worker.request_stop)
        except NotImplementedError:
            pass
    print(
        f"[live-worker] starting worker_id={config.worker_id} browser={config.browser} proxy={config.proxy_mode}",
        file=sys.stderr,
        flush=True,
    )
    await worker.run()
    print("[live-worker] stopped cleanly", file=sys.stderr, flush=True)
    return 0


def main(argv=None) -> int:
    del argv
    aio_scraper._load_env_file()
    try:
        config = WorkerConfig.from_env()
    except ConfigurationError as exc:
        print(f"[live-worker] configuration error: {safe_error(exc)}", file=sys.stderr, flush=True)
        return 2
    try:
        return asyncio.run(_run_worker(config))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"[live-worker] fatal error: {safe_error(exc)}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
