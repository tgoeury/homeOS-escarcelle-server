# syntax=docker/dockerfile:1
#
# Escarcelle — serveur du budget partagé homeOS (API, synchronisation, dashboard).
# Multi-architecture : linux/amd64 (NAS Synology x86-64) et linux/arm64 (RPi 3, OS 64 bits).
# Aucune donnée ni configuration n'est embarquée : tout vit dans le volume /app/data.
#
#   docker run -d --name homeos-escarcelle -p 8100:8100 \
#     -v /chemin/escarcelle-data:/app/data \
#     -e ESCARCELLE_PUBLIC_URL=http://192.168.1.19:8100 \
#     ghcr.io/tgoeury/homeos-escarcelle-server:latest

# ── 1. Environnement Python, figé par uv.lock ────────────────────────────────────────────
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.25 /uv /bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /src
# Dépendances d'abord : cette couche ne se reconstruit que si uv.lock change.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src src
RUN uv sync --frozen --no-dev --no-editable

# ── 2. Image finale ──────────────────────────────────────────────────────────────────────
FROM python:3.12-slim
RUN useradd --uid 1000 --create-home appuser && mkdir -p /app/data && chown appuser /app/data
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    ESCARCELLE_DATA_DIR=/app/data \
    ESCARCELLE_HOST=0.0.0.0 \
    ESCARCELLE_PORT=8100
USER appuser
WORKDIR /app
VOLUME /app/data
EXPOSE 8100
# Sonde en bash : lancer un interpréteur Python toutes les 30 s coûtait ~40 fois plus de CPU.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD bash -c 'exec 3<>/dev/tcp/127.0.0.1/8100 && printf "GET /health HTTP/1.0\r\n\r\n" >&3 && read -r -t 4 _ c _ <&3 && [ "$c" = 200 ]' || exit 1
# Un seul processus, un seul worker : SQLite n'a qu'un écrivain et les tâches planifiées
# (sauvegardes) tournent dans ce processus.
CMD ["escarcelle", "serve"]
