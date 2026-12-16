FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends git openssh-client \
    && rm -rf /var/lib/apt/lists/* \
    # Repos are bind-mounted with host ownership; let git read them.
    && git config --system --add safe.directory '*'

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
# Team rules for the AI review (PRR_REVIEW_RULES overrides; a repo can add .prr/review-rules.md)
COPY review-rules ./review-rules
RUN pip install ".[sqlserver]"

# ── runtime image: `docker run ... prr <command>` ──
FROM base AS runtime
WORKDIR /work
ENTRYPOINT ["prr"]
CMD ["--help"]

# ── test image: `docker compose run --rm test` ──
FROM base AS test
RUN pip install ".[sqlserver,dev]"
COPY tests ./tests
RUN git config --system user.email "prr@test.local" && git config --system user.name "prr-test"
ENTRYPOINT ["pytest"]
CMD ["-q"]
