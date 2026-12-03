import { HTTPError, json } from "./http.js";

const JOB_SELECT = "job_id,query,hl,gl,resolve_redirects,status,stage,run_id,query_id,opaque_remaining,error_code,error_message,created_at,result_ready_at,completed_at";
const UUID_RE = /^[\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12}$/i;
const HL_RE = /^[a-z]{2}(?:-[A-Za-z0-9]{2,8})?$/;
const GL_RE = /^[a-z]{2}$/;
const MAX_BODY_BYTES = 4096;
const ONLINE_WINDOW_MS = 45_000;
const ALLOWED_TABLES = new Set(["scraper_workers", "scrape_jobs"]);

const codePointLength = (value) => [...value].length;

function positiveInt(raw, fallback, maximum = 10_000) {
  const value = String(raw ?? "").trim();
  if (!value) return fallback;
  if (!/^\d+$/.test(value)) return fallback;
  const parsed = Number(value);
  return Number.isSafeInteger(parsed) && parsed >= 1 && parsed <= maximum ? parsed : fallback;
}

export function isLiveEnabled(env) {
  return String(env?.LIVE_SCRAPE_ENABLED || "").trim() === "true"
    && Boolean(String(env?.LIVE_SCRAPE_TOKEN || "").trim());
}

export function liveLimits(env) {
  return {
    max_queue_depth: positiveInt(env?.LIVE_MAX_QUEUE_DEPTH, 5, 100),
    max_daily_jobs: positiveInt(env?.LIVE_MAX_DAILY_JOBS, 100, 10_000),
    require_online_worker: String(env?.LIVE_REQUIRE_ONLINE_WORKER ?? "true").trim().toLowerCase() !== "false",
  };
}

export function methodNotAllowed(allow) {
  return new Response(JSON.stringify({ error: `Only ${allow} are supported.` }), {
    status: 405,
    headers: { Allow: allow, "Content-Type": "application/json; charset=utf-8" },
  });
}

async function tokensEqual(provided, expected) {
  const encoder = new TextEncoder();
  const [aBuf, bBuf] = await Promise.all([
    crypto.subtle.digest("SHA-256", encoder.encode(provided)),
    crypto.subtle.digest("SHA-256", encoder.encode(expected)),
  ]);
  if (typeof crypto.subtle.timingSafeEqual === "function") {
    return crypto.subtle.timingSafeEqual(aBuf, bBuf);
  }
  const a = new Uint8Array(aBuf);
  const b = new Uint8Array(bBuf);
  let diff = 0;
  for (let index = 0; index < a.length; index++) diff |= a[index] ^ b[index];
  return diff === 0;
}

async function requireBearerToken(request, env) {
  const expected = String(env?.LIVE_SCRAPE_TOKEN || "");
  if (!expected) throw new HTTPError(401, "Unauthorized.");
  const header = request.headers.get("Authorization") || "";
  const match = /^Bearer\s+(.+)$/i.exec(header);
  if (!match || !match[1]) throw new HTTPError(401, "Unauthorized.");
  const provided = match[1].trim();
  if (!provided || !(await tokensEqual(provided, expected))) {
    throw new HTTPError(401, "Unauthorized.");
  }
}

async function readLimitedJson(request, maxBytes = MAX_BODY_BYTES) {
  const contentType = (request.headers.get("Content-Type") || "").split(";")[0].trim().toLowerCase();
  if (contentType !== "application/json") {
    throw new HTTPError(415, "Content-Type must be application/json.");
  }
  const declared = request.headers.get("Content-Length");
  if (declared !== null && /^\d+$/.test(declared.trim()) && Number(declared.trim()) > maxBytes) {
    throw new HTTPError(413, "Request body exceeds the 4,096-byte limit.");
  }
  const reader = request.body?.getReader?.();
  let bytes;
  if (reader) {
    const chunks = [];
    let total = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > maxBytes) {
        try { await reader.cancel(); } catch {}
        throw new HTTPError(413, "Request body exceeds the 4,096-byte limit.");
      }
      chunks.push(value);
    }
    bytes = new Uint8Array(total);
    let offset = 0;
    for (const chunk of chunks) {
      bytes.set(chunk, offset);
      offset += chunk.byteLength;
    }
  } else {
    const buffer = await request.arrayBuffer();
    if (buffer.byteLength > maxBytes) throw new HTTPError(413, "Request body exceeds the 4,096-byte limit.");
    bytes = new Uint8Array(buffer);
  }
  let parsed;
  try {
    parsed = JSON.parse(new TextDecoder().decode(bytes));
  } catch {
    throw new HTTPError(400, "Request body must be valid JSON.");
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new HTTPError(400, "Request body must be a JSON object.");
  }
  return parsed;
}

function validateJobInput(body) {
  if (typeof body.query !== "string") throw new HTTPError(400, "Query must be a string.");
  const query = body.query.trim();
  const len = codePointLength(query);
  if (len < 1 || len > 300 || /[\u0000-\u001f\u007f]/u.test(query)) {
    throw new HTTPError(400, "Query must be 1 to 300 printable characters.");
  }
  const hl = body.hl === undefined ? "en" : body.hl;
  if (typeof hl !== "string" || !HL_RE.test(hl)) {
    throw new HTTPError(400, "Invalid language code (hl).");
  }
  const gl = body.gl === undefined ? "us" : body.gl;
  if (typeof gl !== "string" || !GL_RE.test(gl)) {
    throw new HTTPError(400, "Invalid country code (gl).");
  }
  const resolveRedirects = body.resolve_redirects === undefined ? true : body.resolve_redirects;
  if (typeof resolveRedirects !== "boolean") {
    throw new HTTPError(400, "resolve_redirects must be a boolean.");
  }
  return { query, hl, gl, resolve_redirects: resolveRedirects };
}

function validateJobId(raw) {
  if (!UUID_RE.test(raw || "")) throw new HTTPError(400, "A valid job_id is required.");
  return raw.toLowerCase();
}

function parseListLimit(raw) {
  if (raw === undefined || raw === "") return 20;
  if (!/^\d+$/.test(raw)) throw new HTTPError(400, "Invalid limit.");
  const value = Number(raw);
  if (!Number.isSafeInteger(value) || value < 1 || value > 50) throw new HTTPError(400, "Invalid limit.");
  return value;
}

function serializeJob(row) {
  return {
    job_id: row.job_id,
    query: row.query,
    hl: row.hl,
    gl: row.gl,
    resolve_redirects: Boolean(row.resolve_redirects),
    status: row.status,
    stage: row.stage,
    run_id: row.run_id ?? null,
    query_id: row.query_id ?? null,
    opaque_remaining: Number(row.opaque_remaining ?? 0),
    error_code: row.error_code ?? null,
    error_message: row.error_message ?? null,
    created_at: row.created_at ?? null,
    result_ready_at: row.result_ready_at ?? null,
    completed_at: row.completed_at ?? null,
  };
}

function parseExactCount(header) {
  const match = /\/(\d+)$/.exec(String(header || "").trim());
  if (!match) throw new HTTPError(502, "Supabase returned an unexpected count header.");
  return Number(match[1]);
}

function summarizeWorkers(workers, nowMs) {
  const online = workers.filter((worker) => {
    if (worker.status === "stopping") return false;
    const stamp = Date.parse(worker.last_heartbeat_at || "");
    return Number.isFinite(stamp) && nowMs - stamp <= ONLINE_WINDOW_MS;
  });
  const latestHeartbeat = workers[0]?.last_heartbeat_at ?? null;
  let workerStatus = "offline";
  if (online.length > 0) {
    workerStatus = online.some((worker) => worker.status === "idle") ? "idle" : "busy";
  }
  return {
    worker_online: online.length > 0,
    worker_status: workerStatus,
    last_heartbeat_at: latestHeartbeat,
  };
}

export class SupabaseLiveClient {
  constructor(env, fetcher = globalThis.fetch.bind(globalThis)) {
    const project = String(env.SUPABASE_PROJECT_ID || "");
    if (!/^[a-z0-9]{20}$/.test(project) || !env.SUPABASE_SECRET_KEY) {
      throw new HTTPError(503, "Supabase is not configured. Set the Worker's project ID and secret key.");
    }
    this.base = `https://${project}.supabase.co/rest/v1/`;
    this.key = env.SUPABASE_SECRET_KEY;
    this.fetcher = fetcher;
  }

  async _send(method, table, { params = {}, body = null, prefer = null } = {}) {
    if (!ALLOWED_TABLES.has(table)) throw new HTTPError(500, "Unsupported live-queue operation.");
    const url = new URL(table, this.base);
    url.search = new URLSearchParams(params).toString();
    const headers = {
      apikey: this.key,
      Authorization: `Bearer ${this.key}`,
      Accept: "application/json",
    };
    if (prefer) headers.Prefer = prefer;
    const init = { method, redirect: "manual", signal: AbortSignal.timeout(25000), headers };
    if (body !== null) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    let response;
    try {
      response = await this.fetcher(url, init);
    } catch {
      throw new HTTPError(502, "Cannot reach Supabase. Please try again.");
    }
    if (!response.ok) {
      throw new HTTPError(502, [401, 403].includes(response.status)
        ? "Supabase denied access. Check the Worker's secret key and database grants."
        : "Supabase could not process the live-scrape request.");
    }
    return response;
  }

  async select(table, params) {
    const response = await this._send("GET", table, { params });
    let rows;
    try { rows = await response.json(); } catch { throw new HTTPError(502, "Supabase returned an invalid response."); }
    if (!Array.isArray(rows) || rows.some((row) => !row || typeof row !== "object" || Array.isArray(row))) {
      throw new HTTPError(502, "Supabase returned an unexpected response.");
    }
    return rows;
  }

  async count(table, params) {
    const response = await this._send("GET", table, {
      params: { ...params, select: "job_id", limit: "0" },
      prefer: "count=exact",
    });
    return parseExactCount(response.headers.get("Content-Range"));
  }

  async insert(table, row) {
    const response = await this._send("POST", table, {
      body: row,
      prefer: "return=representation",
    });
    let rows;
    try { rows = await response.json(); } catch { throw new HTTPError(502, "Supabase returned an invalid response."); }
    if (!Array.isArray(rows) || rows.length !== 1 || !rows[0] || typeof rows[0] !== "object") {
      throw new HTTPError(502, "Supabase returned an unexpected insert response.");
    }
    return rows[0];
  }

  async patch(table, params, fields) {
    const response = await this._send("PATCH", table, {
      params,
      body: fields,
      prefer: "return=representation",
    });
    let rows;
    try { rows = await response.json(); } catch { throw new HTTPError(502, "Supabase returned an invalid response."); }
    if (!Array.isArray(rows)) throw new HTTPError(502, "Supabase returned an unexpected update response.");
    return rows;
  }
}

export async function handleLiveRequest(request, url, env, fetcher, { now = () => Date.now() } = {}) {
  const path = url.pathname;
  if (request.headers.get("Sec-Fetch-Site") === "cross-site") {
    throw new HTTPError(403, "Cross-site API requests are not allowed.");
  }

  if (path === "/api/live/status") {
    if (!["GET", "HEAD"].includes(request.method)) return methodNotAllowed("GET, HEAD");
    if (!isLiveEnabled(env)) return json({ enabled: false });
    const limits = liveLimits(env);
    const client = new SupabaseLiveClient(env, fetcher);
    const [workers, queuedJobs, runningJobs] = await Promise.all([
      client.select("scraper_workers", {
        select: "status,last_heartbeat_at",
        order: "last_heartbeat_at.desc",
        limit: "10",
      }),
      client.count("scrape_jobs", { status: "eq.queued" }),
      client.count("scrape_jobs", { status: "eq.running" }),
    ]);
    const summary = summarizeWorkers(workers, now());
    return json({
      enabled: true,
      ...summary,
      active_jobs: queuedJobs + runningJobs,
      queued_jobs: queuedJobs,
      limits: {
        max_queue_depth: limits.max_queue_depth,
        max_daily_jobs: limits.max_daily_jobs,
      },
    });
  }

  if (!isLiveEnabled(env)) {
    return json({ error: "Live scraping is not enabled." }, 404);
  }

  if (path === "/api/live/jobs") {
    if (!["GET", "POST"].includes(request.method)) return methodNotAllowed("GET, POST");
    await requireBearerToken(request, env);
    const client = new SupabaseLiveClient(env, fetcher);

    if (request.method === "GET") {
      const limit = parseListLimit(url.searchParams.get("limit") ?? undefined);
      const rows = await client.select("scrape_jobs", {
        select: JOB_SELECT,
        order: "created_at.desc",
        limit: String(limit),
      });
      return json({ items: rows.map(serializeJob) });
    }

    const body = await readLimitedJson(request);
    const input = validateJobInput(body);
    const limits = liveLimits(env);

    if (limits.require_online_worker) {
      const workers = await client.select("scraper_workers", {
        select: "status,last_heartbeat_at",
        order: "last_heartbeat_at.desc",
        limit: "10",
      });
      if (!summarizeWorkers(workers, now()).worker_online) {
        throw new HTTPError(503, "Local scraper container is offline.");
      }
    }

    const activeCount = await client.count("scrape_jobs", { status: "in.(queued,running)" });
    if (activeCount >= limits.max_queue_depth) {
      throw new HTTPError(429, "Scrape queue is full. Try again shortly.");
    }

    const utcDayStart = new Date(now()).toISOString().slice(0, 10) + "T00:00:00Z";
    const dailyCount = await client.count("scrape_jobs", { created_at: `gte.${utcDayStart}` });
    if (dailyCount >= limits.max_daily_jobs) {
      throw new HTTPError(429, "Daily live scrape limit reached.");
    }

    const created = await client.insert("scrape_jobs", input);
    return json(serializeJob(created), 201);
  }

  const cancelMatch = /^\/api\/live\/jobs\/([^/]+)\/cancel$/.exec(path);
  if (cancelMatch) {
    if (request.method !== "POST") return methodNotAllowed("POST");
    await requireBearerToken(request, env);
    const jobId = validateJobId(decodeURIComponent(cancelMatch[1]));
    const client = new SupabaseLiveClient(env, fetcher);
    const nowIso = new Date(now()).toISOString().replace(".000Z", "Z");
    const updated = await client.patch(
      "scrape_jobs",
      { job_id: `eq.${jobId}`, status: "eq.queued" },
      { status: "cancelled", stage: "cancelled", completed_at: nowIso, updated_at: nowIso },
    );
    if (updated.length > 0) return json(serializeJob(updated[0]));
    const existing = await client.select("scrape_jobs", {
      select: "job_id,status",
      job_id: `eq.${jobId}`,
      limit: "1",
    });
    if (!existing.length) return json({ error: "Job not found." }, 404);
    return json({ error: "Job can only be cancelled while queued." }, 409);
  }

  const detailMatch = /^\/api\/live\/jobs\/([^/]+)$/.exec(path);
  if (detailMatch) {
    if (request.method !== "GET") return methodNotAllowed("GET");
    await requireBearerToken(request, env);
    const jobId = validateJobId(decodeURIComponent(detailMatch[1]));
    const client = new SupabaseLiveClient(env, fetcher);
    const rows = await client.select("scrape_jobs", {
      select: JOB_SELECT,
      job_id: `eq.${jobId}`,
      limit: "1",
    });
    if (!rows.length) return json({ error: "Job not found." }, 404);
    return json(serializeJob(rows[0]));
  }

  return json({ error: "Not found." }, 404);
}
