import assert from "node:assert/strict";
import test from "node:test";
import { createWorker } from "../index.js";
import { ENV } from "./fixtures.js";
import { createRuntime } from "./runtime-fixture.js";

const TOKEN = "live-test-token-32-bytes-0123456789abcdef";
const NOW_MS = Date.parse("2026-12-03T12:00:00Z");

const LIVE_ENV = {
  ...ENV,
  LIVE_SCRAPE_ENABLED: "true",
  LIVE_SCRAPE_TOKEN: TOKEN,
  LIVE_MAX_QUEUE_DEPTH: "2",
  LIVE_MAX_DAILY_JOBS: "3",
  LIVE_REQUIRE_ONLINE_WORKER: "true",
};

function makeStore({ workers = null, jobs = [] } = {}) {
  let seq = 0;
  const state = {
    workers: workers ?? [{ worker_id: "local-docker-1", status: "idle", last_heartbeat_at: new Date(NOW_MS - 10_000).toISOString() }],
    jobs: structuredClone(jobs),
  };

  async function handler(request, url, table) {
    const params = Object.fromEntries(url.searchParams);
    if (table === "scraper_workers" && request.method === "GET") {
      return Response.json(state.workers);
    }
    if (table === "scrape_jobs" && request.method === "GET") {
      let rows = [...state.jobs];
      if (params.job_id?.startsWith("eq.")) rows = rows.filter((j) => j.job_id === params.job_id.slice(3));
      if (params.status?.startsWith("eq.")) rows = rows.filter((j) => j.status === params.status.slice(3));
      if (params.status === "in.(queued,running)") rows = rows.filter((j) => ["queued", "running"].includes(j.status));
      if (params.created_at?.startsWith("gte.")) rows = rows.filter((j) => j.created_at >= params.created_at.slice(4));
      if (params.order === "created_at.desc") rows.sort((a, b) => b.created_at.localeCompare(a.created_at));

      const prefer = request.headers.get("Prefer") || "";
      if (prefer.includes("count=exact")) {
        return new Response("[]", {
          status: 200,
          headers: { "Content-Type": "application/json", "Content-Range": `*/${rows.length}` },
        });
      }
      const limit = Number(params.limit || 50);
      return Response.json(rows.slice(0, limit));
    }
    if (table === "scrape_jobs" && request.method === "POST") {
      const body = await request.json();
      seq += 1;
      const row = {
        job_id: `a7f2c90e-6d64-4a57-b310-${String(seq).padStart(12, "0")}`,
        query: body.query,
        hl: body.hl ?? "en",
        gl: body.gl ?? "us",
        resolve_redirects: body.resolve_redirects ?? true,
        status: "queued",
        stage: "queued",
        worker_id: null,
        run_id: null,
        query_id: null,
        opaque_remaining: 0,
        error_code: null,
        error_message: null,
        created_at: new Date(NOW_MS).toISOString().replace(".000Z", "Z"),
        result_ready_at: null,
        completed_at: null,
      };
      state.jobs.push(row);
      return Response.json([row], { status: 201 });
    }
    if (table === "scrape_jobs" && request.method === "PATCH") {
      const patch = await request.json();
      const targetId = params.job_id?.slice(3);
      const reqStatus = params.status?.slice(3);
      const matched = [];
      for (const job of state.jobs) {
        if (job.job_id === targetId && (!reqStatus || job.status === reqStatus)) {
          Object.assign(job, patch);
          matched.push(job);
        }
      }
      return Response.json(matched, { status: 200 });
    }
    throw new Error(`Unhandled store op: ${request.method} ${table}`);
  }

  return { state, handler };
}

function makeWorker(store) {
  const fetcher = async (url, init) => {
    const parsed = new URL(url);
    const table = parsed.pathname.replace("/rest/v1/", "");
    const req = new Request(parsed, init);
    return store.handler(req, parsed, table);
  };
  return createWorker({ fetcher, now: () => NOW_MS });
}

const req = (path, init) => new Request(`https://${ENV.APP_HOSTNAME}${path}`, init);
const authHeaders = (extra = {}) => ({ Authorization: `Bearer ${TOKEN}`, ...extra });

test("live feature stays disabled when LIVE_SCRAPE_ENABLED or LIVE_SCRAPE_TOKEN is missing", async () => {
  const store = makeStore();
  const worker = makeWorker(store);
  for (const env of [ENV, { ...ENV, LIVE_SCRAPE_ENABLED: "false", LIVE_SCRAPE_TOKEN: TOKEN }, { ...ENV, LIVE_SCRAPE_ENABLED: "true" }]) {
    const status = await worker.fetch(req("/api/live/status"), env);
    assert.equal(status.status, 200);
    assert.deepEqual(await status.json(), { enabled: false });
    const post = await worker.fetch(req("/api/live/jobs", {
      method: "POST",
      headers: authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ query: "hello" }),
    }), env);
    assert.equal(post.status, 404);
  }
});

test("live endpoints enforce auth, cross-site protection, methods, body limits and input validation", async () => {
  const store = makeStore();
  const worker = makeWorker(store);

  // Missing or wrong Bearer token -> 401
  for (const headers of [{}, { Authorization: "Bearer wrong-token" }, { Authorization: "Basic abc" }]) {
    const res = await worker.fetch(req("/api/live/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json", ...headers },
      body: JSON.stringify({ query: "hello" }),
    }), LIVE_ENV);
    assert.equal(res.status, 401);
    const text = await res.text();
    assert.ok(!text.includes(TOKEN));
  }
  assert.equal((await worker.fetch(req("/api/live/jobs"), LIVE_ENV)).status, 401);

  // Cross-site blocked -> 403
  assert.equal((await worker.fetch(req("/api/live/status", { headers: { "Sec-Fetch-Site": "cross-site" } }), LIVE_ENV)).status, 403);
  assert.equal((await worker.fetch(req("/api/live/jobs", {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json", "Sec-Fetch-Site": "cross-site" }),
    body: JSON.stringify({ query: "hello" }),
  }), LIVE_ENV)).status, 403);

  // Wrong methods -> 405
  assert.equal((await worker.fetch(req("/api/live/status", { method: "POST" }), LIVE_ENV)).status, 405);
  assert.equal((await worker.fetch(req("/api/live/jobs", { method: "DELETE", headers: authHeaders() }), LIVE_ENV)).status, 405);
  assert.equal((await worker.fetch(req("/api/runs", { method: "POST", headers: authHeaders() }), LIVE_ENV)).status, 405);

  // Wrong Content-Type -> 415
  assert.equal((await worker.fetch(req("/api/live/jobs", {
    method: "POST",
    headers: authHeaders({ "Content-Type": "text/plain" }),
    body: JSON.stringify({ query: "hello" }),
  }), LIVE_ENV)).status, 415);

  // Oversized body (> 4096 bytes) -> 413
  assert.equal((await worker.fetch(req("/api/live/jobs", {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ query: "a".repeat(5000) }),
  }), LIVE_ENV)).status, 413);

  // Validation errors -> 400
  for (const badPayload of [
    { query: "   " },
    { query: "x".repeat(301) },
    { query: "bad\nline" },
    { query: "ok", hl: "ENGLISH" },
    { query: "ok", gl: "usa" },
    { query: "ok", resolve_redirects: "yes" },
  ]) {
    const res = await worker.fetch(req("/api/live/jobs", {
      method: "POST",
      headers: authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify(badPayload),
    }), LIVE_ENV);
    assert.equal(res.status, 400);
  }
  assert.equal((await worker.fetch(req("/api/live/jobs/not-a-uuid", { headers: authHeaders() }), LIVE_ENV)).status, 400);
});

test("live status, offline worker 503, queue depth 429, daily cap 429, detail and cancel lifecycle", async () => {
  // 1. Offline worker (stale heartbeat > 45s) -> 503 on POST
  const staleStore = makeStore({
    workers: [{ worker_id: "local-docker-1", status: "idle", last_heartbeat_at: new Date(NOW_MS - 60_000).toISOString() }],
  });
  const staleWorker = makeWorker(staleStore);
  const offlineStatus = await (await staleWorker.fetch(req("/api/live/status"), LIVE_ENV)).json();
  assert.equal(offlineStatus.enabled, true);
  assert.equal(offlineStatus.worker_online, false);
  assert.equal(offlineStatus.worker_status, "offline");
  assert.equal(offlineStatus.worker_id, undefined);
  const offlinePost = await staleWorker.fetch(req("/api/live/jobs", {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ query: "offline test" }),
  }), LIVE_ENV);
  assert.equal(offlinePost.status, 503);

  // 2. Online worker -> enqueue, list, get, cancel, queue depth cap, daily cap
  const store = makeStore();
  const worker = makeWorker(store);

  const statusRes = await worker.fetch(req("/api/live/status"), LIVE_ENV);
  assert.equal(statusRes.status, 200);
  assert.deepEqual(await statusRes.json(), {
    enabled: true,
    worker_online: true,
    worker_status: "idle",
    active_jobs: 0,
    queued_jobs: 0,
    last_heartbeat_at: new Date(NOW_MS - 10_000).toISOString(),
    limits: { max_queue_depth: 2, max_daily_jobs: 3 },
  });

  const post1 = await worker.fetch(req("/api/live/jobs", {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ query: "first live query", hl: "en", gl: "us", resolve_redirects: true }),
  }), LIVE_ENV);
  assert.equal(post1.status, 201);
  const job1 = await post1.json();
  assert.equal(job1.status, "queued");
  assert.equal(job1.query, "first live query");
  assert.equal(job1.worker_id, undefined);

  const post2 = await worker.fetch(req("/api/live/jobs", {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ query: "second live query" }),
  }), LIVE_ENV);
  assert.equal(post2.status, 201);
  const job2 = await post2.json();

  // Queue depth == 2 -> 429
  const fullRes = await worker.fetch(req("/api/live/jobs", {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ query: "third overflows queue" }),
  }), LIVE_ENV);
  assert.equal(fullRes.status, 429);

  // Cancel job1 while queued -> 200
  const cancel1 = await worker.fetch(req(`/api/live/jobs/${job1.job_id}/cancel`, {
    method: "POST",
    headers: authHeaders(),
  }), LIVE_ENV);
  assert.equal(cancel1.status, 200);
  assert.equal((await cancel1.json()).status, "cancelled");

  // Cancelling again -> 409
  const cancelAgain = await worker.fetch(req(`/api/live/jobs/${job1.job_id}/cancel`, {
    method: "POST",
    headers: authHeaders(),
  }), LIVE_ENV);
  assert.equal(cancelAgain.status, 409);

  // Queue now has 1 active job; enqueue 3rd daily job succeeds, 4th hits daily cap (3) -> 429
  const post3 = await worker.fetch(req("/api/live/jobs", {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ query: "third daily query" }),
  }), LIVE_ENV);
  assert.equal(post3.status, 201);

  // Cancel job2 so queue depth drops to 1, then verify daily cap still rejects 4th job!
  await worker.fetch(req(`/api/live/jobs/${job2.job_id}/cancel`, { method: "POST", headers: authHeaders() }), LIVE_ENV);
  const dailyCapRes = await worker.fetch(req("/api/live/jobs", {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ query: "fourth exceeds daily cap" }),
  }), LIVE_ENV);
  assert.equal(dailyCapRes.status, 429);

  // Detail and list endpoints
  const detail = await worker.fetch(req(`/api/live/jobs/${job1.job_id}`, { headers: authHeaders() }), LIVE_ENV);
  assert.equal(detail.status, 200);
  assert.equal((await detail.json()).status, "cancelled");

  const list = await worker.fetch(req("/api/live/jobs?limit=10", { headers: authHeaders() }), LIVE_ENV);
  assert.equal(list.status, 200);
  assert.equal((await list.json()).items.length, 3);
});

test("bundled Worker in real workerd: live status, timingSafeEqual auth, enqueue and archive isolation", async (t) => {
  const store = makeStore({
    workers: [{ worker_id: "local-docker-1", status: "idle", last_heartbeat_at: new Date().toISOString() }],
  });
  const runtime = await createRuntime({
    envOverrides: {
      LIVE_SCRAPE_ENABLED: "true",
      LIVE_SCRAPE_TOKEN: TOKEN,
      LIVE_MAX_QUEUE_DEPTH: "5",
      LIVE_MAX_DAILY_JOBS: "100",
      LIVE_REQUIRE_ONLINE_WORKER: "true",
    },
    liveHandler: store.handler,
  });
  t.after(() => runtime.close());
  const url = (path) => `https://${ENV.APP_HOSTNAME}${path}`;

  // Public status
  const status = await runtime.mf.dispatchFetch(url("/api/live/status"));
  assert.equal(status.status, 200);
  assert.match(status.headers.get("Cache-Control"), /no-store/);
  assert.equal(status.headers.get("Access-Control-Allow-Origin"), null);
  const statusJson = await status.json();
  assert.equal(statusJson.enabled, true);
  assert.equal(statusJson.worker_online, true);

  // Bad token rejected via workerd crypto.subtle.timingSafeEqual
  const badAuth = await runtime.mf.dispatchFetch(url("/api/live/jobs"), {
    method: "POST",
    headers: { Authorization: "Bearer nope", "Content-Type": "application/json" },
    body: JSON.stringify({ query: "workerd test" }),
  });
  assert.equal(badAuth.status, 401);

  // Valid token creates job
  const created = await runtime.mf.dispatchFetch(url("/api/live/jobs"), {
    method: "POST",
    headers: { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json" },
    body: JSON.stringify({ query: "workerd live query", hl: "en", gl: "us" }),
  });
  assert.equal(created.status, 201);
  const job = await created.json();
  assert.equal(job.status, "queued");

  // Archive remains strictly GET/HEAD
  assert.equal((await runtime.mf.dispatchFetch(url("/api/runs"), { method: "POST" })).status, 405);
  assert.equal((await runtime.mf.dispatchFetch(url("/api/runs"))).status, 200);
});
