# mayinsa — lightweight image (no GPU, no ML by default).
# The opt-in embeddings extra (torch/sentence-transformers) is intentionally NOT
# installed here; build with --build-arg WITH_EMBEDDINGS=1 to include it.
# The base is pinned by digest, as constraints.txt pins the packages: a rebuild of the
# same commit gets the same OS and SQLite the suite and the deploy review ran against
# (the bare tag moved from Debian 12 to 13 under us). To take a newer base: docker pull
# python:3.12-slim, read its RepoDigests (docker image inspect), set it here, run the
# suite and a docker build, and commit.
FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1 AS base

ARG WITH_EMBEDDINGS=0
# PIP retry/timeout so a transient PyPI network hiccup never fails the build.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DEFAULT_TIMEOUT=120 \
    PIP_RETRIES=6

WORKDIR /app

# System deps kept minimal (psycopg uses the binary wheel). Retry apt too.
RUN apt-get update -o Acquire::Retries=3 && apt-get install -y --no-install-recommends \
        curl \
    && rm -rf /var/lib/apt/lists/*

# Install dependencies first for layer caching. constraints.txt pins every package to
# the version the test suite ran against (scripts/freeze_constraints.py), so a deploy
# never builds with untested releases. The opt-in ML extra isn't in the tested set.
COPY pyproject.toml README.md LICENSE constraints.txt ./
RUN mkdir -p src/mayinsa && touch src/mayinsa/__init__.py \
    && python -m pip install --upgrade pip "hatchling>=1.27" \
    && if [ "$WITH_EMBEDDINGS" = "1" ]; then \
        pip install --no-build-isolation -c constraints.txt ".[server,pgvector]"; \
    else \
        pip install --no-build-isolation -c constraints.txt ".[server]"; \
    fi \
    && rm -rf src \
    && useradd --create-home --uid 10001 app \
    && chown -R app:app /app

COPY --chown=app:app src ./src
RUN pip install --no-deps --no-build-isolation . \
    && chown -R app:app /app

COPY --chown=app:app --chmod=755 docker/entrypoint.sh /entrypoint.sh

# Run as a non-root user.
USER app

EXPOSE 8080

# Container-level liveness so orchestrators see a hung (not just crashed) process.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT:-8080}/health" || exit 1

# Default: run migrations, then serve API + MCP. Override command for workers.
ENTRYPOINT ["/entrypoint.sh"]
CMD ["serve"]
