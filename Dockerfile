FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# Install uv for deterministic lockfile installs
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project \
    && uv run --no-sync playwright install --with-deps firefox

COPY aio_scraper.py redirect_resolver.py search_export.py \
     supabase_results.py response_sql.py serpapi_client.py \
     run_supabase_batch.py compare_serpapi.py comparison_storage.py \
     live_worker.py ./
COPY aio_viewer ./aio_viewer

RUN uv sync --frozen --no-dev \
    && useradd --create-home --uid 10001 scraper \
    && mkdir -p /data/profile \
    && chown -R scraper:scraper /app /data /ms-playwright

USER scraper

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, time, sys; p = '/tmp/worker_heartbeat'; sys.exit(0 if os.path.exists(p) and time.time() - os.path.getmtime(p) < 45 else 1)"

ENTRYPOINT ["uv", "run", "--no-sync", "google-aio-live-worker"]
