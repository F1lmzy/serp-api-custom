// Test-only loopback bridge into the real public workerd bundle. Database
// rows are synthetic; no production credentials are used.
import { createServer } from "node:http";
import { createRuntime } from "./runtime-fixture.js";
import { BASE, ENV, RUN_A } from "./fixtures.js";

const LIVE_MODE = process.env.LIVE_FIXTURE === "1";
const LIVE_TOKEN = "fixture-live-token-0123456789abcdef";

function createLiveFixture(getReader) {
  let workerOnline = false;
  let seq = 0;
  const jobs = [];
  const pollCounts = new Map();

  async function handler(request, url, table) {
    const params = Object.fromEntries(url.searchParams);
    if (table === "scraper_workers" && request.method === "GET") {
      const stamp = workerOnline ? new Date().toISOString() : new Date(Date.now() - 120_000).toISOString();
      return Response.json([{ worker_id: "fixture-docker-1", status: "idle", last_heartbeat_at: stamp }]);
    }
    if (table === "scrape_jobs" && request.method === "GET") {
      let rows = [...jobs];
      if (params.job_id?.startsWith("eq.")) {
        const targetId = params.job_id.slice(3);
        rows = rows.filter((j) => j.job_id === targetId);
        if (rows.length === 1) {
          const job = rows[0];
          const count = (pollCounts.get(job.job_id) || 0) + 1;
          pollCounts.set(job.job_id, count);
          const nowIso = new Date().toISOString().replace(".000Z", "Z");
          if (job.status === "queued" && count === 1) {
            job.status = "running";
            job.stage = "waiting_aio";
          } else if (job.status === "running") {
            const reader = getReader();
            const liveRow = {
              ...structuredClone(BASE),
              run_id: RUN_A,
              query_id: "L0001",
              ordinal: 999,
              query: job.query,
              hl: job.hl,
              gl: job.gl,
              captured_at: nowIso,
              warnings: ["opaque_google_redirect_url"],
              aio_response: {
                blocks: [{ type: "paragraph", snippet: "Live captured answer text.", reference_indexes: [0] }],
                references: [{ index: 0, title: "Live Reference", source: "Example", link: "https://www.google.com/goto?url=liveOpaque" }],
              },
              organic_results: [
                { position: 1, title: "Live Organic Result", link: "https://www.google.com/goto?url=liveOpaque", snippet: "Live organic snippet" },
              ],
            };
            reader.rows.push(liveRow);
            job.status = "resolving";
            job.stage = "resolving_links";
            job.run_id = RUN_A;
            job.query_id = "L0001";
            job.opaque_remaining = 1;
            job.result_ready_at = nowIso;
          } else if (job.status === "resolving") {
            const reader = getReader();
            const liveRow = reader.rows.find((r) => r.run_id === RUN_A && r.query_id === "L0001");
            if (liveRow) {
              liveRow.warnings = [];
              liveRow.aio_response.references[0].link = "https://resolved.example/live-destination";
              liveRow.aio_response.references[0].redirect_link = "https://www.google.com/goto?url=liveOpaque";
              liveRow.organic_results[0].link = "https://resolved.example/live-destination";
            }
            job.status = "done";
            job.stage = "done";
            job.opaque_remaining = 0;
            job.completed_at = nowIso;
          }
        }
      }
      if (params.status?.startsWith("eq.")) rows = rows.filter((j) => j.status === params.status.slice(3));
      if (params.status === "in.(queued,running)") rows = rows.filter((j) => ["queued", "running"].includes(j.status));
      if (params.created_at?.startsWith("gte.")) rows = rows.filter((j) => j.created_at >= params.created_at.slice(4));
      if (params.order === "created_at.desc") rows.sort((a, b) => b.created_at.localeCompare(a.created_at));
      if ((request.headers.get("Prefer") || "").includes("count=exact")) {
        return new Response("[]", { status: 200, headers: { "Content-Type": "application/json", "Content-Range": `*/${rows.length}` } });
      }
      return Response.json(rows.slice(0, Number(params.limit || 50)));
    }
    if (table === "scrape_jobs" && request.method === "POST") {
      const body = await request.json();
      seq += 1;
      const nowIso = new Date().toISOString().replace(".000Z", "Z");
      const row = {
        job_id: `a7f2c90e-6d64-4a57-b310-${String(seq).padStart(12, "0")}`,
        query: body.query,
        hl: body.hl ?? "en",
        gl: body.gl ?? "us",
        resolve_redirects: body.resolve_redirects ?? true,
        status: "queued",
        stage: "queued",
        run_id: null,
        query_id: null,
        opaque_remaining: 0,
        error_code: null,
        error_message: null,
        created_at: nowIso,
        result_ready_at: null,
        completed_at: null,
      };
      jobs.push(row);
      return Response.json([row], { status: 201 });
    }
    if (table === "scrape_jobs" && request.method === "PATCH") {
      const patch = await request.json();
      const targetId = params.job_id?.slice(3);
      const reqStatus = params.status?.slice(3);
      const matched = [];
      for (const job of jobs) {
        if (job.job_id === targetId && (!reqStatus || job.status === reqStatus)) {
          Object.assign(job, patch);
          matched.push(job);
        }
      }
      return Response.json(matched, { status: 200 });
    }
    throw new Error(`Unhandled live fixture ${request.method} ${table}`);
  }

  return {
    handler,
    setWorkerOnline(flag) { workerOnline = Boolean(flag); },
  };
}

let runtime;
const liveFixture = LIVE_MODE ? createLiveFixture(() => runtime.reader) : null;
runtime = await createRuntime(LIVE_MODE ? {
  envOverrides: {
    LIVE_SCRAPE_ENABLED: "true",
    LIVE_SCRAPE_TOKEN: LIVE_TOKEN,
    LIVE_MAX_QUEUE_DEPTH: "5",
    LIVE_MAX_DAILY_JOBS: "100",
    LIVE_REQUIRE_ONLINE_WORKER: "true",
  },
  liveHandler: liveFixture.handler,
} : {});

const server = createServer(async (req, res) => {
  try {
    if (LIVE_MODE && req.url?.startsWith("/__fixture/worker-online")) {
      const parsed = new URL(req.url, "http://127.0.0.1");
      liveFixture.setWorkerOnline(parsed.searchParams.get("online") === "true");
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true }));
      return;
    }
    const headers = new Headers();
    for (const [key, value] of Object.entries(req.headers)) if (key !== "host" && value) headers.set(key, Array.isArray(value) ? value.join(",") : value);
    const chunks = [];
    if (!["GET", "HEAD"].includes(req.method)) {
      for await (const chunk of req) chunks.push(chunk);
    }
    const init = { method: req.method, headers };
    if (chunks.length) init.body = Buffer.concat(chunks);
    const response = await runtime.mf.dispatchFetch(new URL(req.url, `https://${ENV.APP_HOSTNAME}`).href, init);
    res.writeHead(response.status, Object.fromEntries(response.headers));
    res.end(Buffer.from(await response.arrayBuffer()));
  } catch { res.writeHead(500); res.end("Fixture failed"); }
});
server.listen(0, "127.0.0.1", () => console.log(`http://127.0.0.1:${server.address().port}`));
async function close() { server.close(); server.closeAllConnections(); await runtime.close(); process.exit(0); }
process.once("SIGTERM", close);
process.once("SIGINT", close);
