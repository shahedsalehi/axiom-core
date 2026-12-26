# Backend image: the FastAPI app, its dependencies and the package itself.
#
# The web UI is a separate image (Dockerfile.web) because it is a static build served by
# nginx, not by Python. docker-compose wires the two together.
#
#   docker build -t axiom-backend .
#   docker run --rm -p 8000:8000 -v axiom-data:/app/data_cache axiom-backend

FROM python:3.13-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Build context is the repository root. Only what the package needs is copied, so a change
# to the web app does not invalidate this layer.
COPY pyproject.toml README.md LICENSE THIRD_PARTY_NOTICES.md ./
COPY backend ./backend

# `pip install .` builds from pyproject.toml (package-dir = backend). Declared dependencies
# only: a clean install must be enough to run the app and the suite.
RUN pip install .

# Match the owner of Linux bind mounts while keeping the desk non-root.
ARG AXIOM_UID=1000
ARG AXIOM_GID=1000
RUN test "$AXIOM_UID" -gt 0 && test "$AXIOM_GID" -gt 0 \
    && (getent group "$AXIOM_GID" >/dev/null || groupadd --gid "$AXIOM_GID" axiom) \
    && useradd --uid "$AXIOM_UID" --gid "$AXIOM_GID" --no-log-init \
       --create-home --shell /bin/bash axiom \
    && mkdir -p /app/data_cache /app/backend/data_cache/raw /app/backend/data_cache/intraday \
    && chown -R "$AXIOM_UID:$AXIOM_GID" /app
VOLUME ["/app/data_cache"]

ENV AXIOM_DATABASE_URL=sqlite:////app/data_cache/axiom.db \
    AXIOM_AUTH_ENABLED=1

USER axiom
WORKDIR /app/backend
EXPOSE 8000

# One worker is a contract, not a default: the run lock, the job scheduler's CAS and the
# plugin loader all assume a single process (see docs/SECURITY-MODEL.md).
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)"

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
