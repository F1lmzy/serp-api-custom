import { API_PATHS, apiResponse, SupabaseReader } from "./api.js";
import { HTTPError, json, secure } from "./http.js";
import { handleLiveRequest, methodNotAllowed } from "./live.js";

const ASSET_PATHS = new Set(["/", "/app.js", "/styles.css"]);

export function createWorker({ fetcher = globalThis.fetch.bind(globalThis), now = () => Date.now() } = {}) {
  return {
    async fetch(request, env) {
      try {
        const hostname = String(env.APP_HOSTNAME || "").trim().toLowerCase();
        if (!/^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/.test(hostname)) {
          throw new HTTPError(503, "Set APP_HOSTNAME to the custom domain before using this deployment.");
        }
        const url = new URL(request.url);
        if (url.hostname !== hostname) throw new HTTPError(403, "This hostname is not enabled for the viewer.");
        if (url.protocol !== "https:") throw new HTTPError(400, "Use HTTPS to access this viewer.");

        if (url.pathname.startsWith("/api/live/")) {
          const liveResponse = await handleLiveRequest(request, url, env, fetcher, { now });
          return secure(liveResponse, request.method === "HEAD");
        }

        // Intentionally public: assets and the read-only API require no login.
        // Database credentials remain server-side in SupabaseReader.
        if (!["GET", "HEAD"].includes(request.method)) {
          return secure(methodNotAllowed("GET, HEAD"));
        }
        let response;
        if (ASSET_PATHS.has(url.pathname)) {
          response = await env.ASSETS.fetch(request);
        } else if (API_PATHS.has(url.pathname)) {
          // Discourage cross-site browser embedding; this is NOT authentication.
          // Anyone can still read this public API with a direct HTTP client.
          if (request.headers.get("Sec-Fetch-Site") === "cross-site") throw new HTTPError(403, "Cross-site API requests are not allowed.");
          const params = Object.fromEntries([...url.searchParams].filter(([, value]) => value !== ""));
          const data = await apiResponse(new SupabaseReader(env, fetcher), url.pathname, params);
          response = data === null ? json({ error: "Response not found." }, 404) : json(data);
        } else response = json({ error: "Not found." }, 404);
        return secure(response, request.method === "HEAD");
      } catch (error) {
        // No request/query logging, exception echo, or upstream bodies.
        return secure(json({ error: error instanceof HTTPError ? error.message : "The viewer encountered an unexpected error." }, error instanceof HTTPError ? error.status : 500), request.method === "HEAD");
      }
    },
  };
}

export default createWorker();
