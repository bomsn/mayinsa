# mayinsa — lightweight image (no GPU, no ML by default).
# The opt-in embeddings extra (torch/sentence-transformers) is intentionally NOT
# installed here; WITH_EMBEDDINGS=1 in .env includes it.
# The base is pinned by digest, as constraints.txt pins the packages: a rebuild of the
# same commit gets the same OS and SQLite the suite ran against. To take a newer base: docker pull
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
# never builds with untested releases. The opt-in ML extra isn't in the tested set, and takes the
# build of torch for processors: the one for graphics cards is several gigabytes larger.
COPY pyproject.toml README.md LICENSE constraints.txt ./
RUN mkdir -p src/mayinsa && touch src/mayinsa/__init__.py \
    && python -m pip install --upgrade pip "hatchling>=1.27" \
    && if [ "$WITH_EMBEDDINGS" = "1" ]; then \
        pip install --no-build-isolation -c constraints.txt \
            --extra-index-url https://download.pytorch.org/whl/cpu ".[server,pgvector]"; \
    else \
        pip install --no-build-isolation -c constraints.txt ".[server]"; \
    fi \
    && rm -rf src \
    && useradd --create-home --uid 10001 app \
    && chown -R app:app /app

# The model for finding by meaning comes with the image: nobody waits for a download, and a
# server that can't reach the place it comes from starts all the same.
ARG EMBED_MODEL=BAAI/bge-small-en-v1.5
ENV HF_HOME=/opt/models
RUN [ "$WITH_EMBEDDINGS" != "1" ] \
    || python -c "import sys; from sentence_transformers import SentenceTransformer as M; M(sys.argv[1])" "$EMBED_MODEL"
# One thread: the model would start one for each core of the machine, of which the container may
# use one (APP_CPUS). They then wait for each other, and a question takes seconds, not 14 ms.
ENV HF_HUB_OFFLINE=1 \
    OMP_NUM_THREADS=1

# A package in src/ with a build file of its own extends the server (extensions.py) and is
# installed beside it.
COPY --chown=app:app src ./src
RUN pip install --no-deps --no-build-isolation . \
    && for own in src/*/pyproject.toml; do \
        [ ! -f "$own" ] || pip install --no-deps --no-build-isolation "$(dirname "$own")" || exit 1; \
    done \
    && chown -R app:app /app

COPY --chown=app:app --chmod=755 docker/entrypoint.sh /entrypoint.sh

# The commit this image was built from: GET /ready says it, and deploy.sh compares.
# Last, because it differs in every build and would undo the caching above.
ARG RELEASE=unknown
ENV RELEASE=${RELEASE}

# Run as a non-root user.
USER app

EXPOSE 8080

# Container-level liveness so orchestrators see a hung (not just crashed) process.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT:-8080}/health" || exit 1

# Default: run migrations, then serve API + MCP. Override command for workers.
ENTRYPOINT ["/entrypoint.sh"]
CMD ["serve"]
