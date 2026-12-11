# Image with code, tests and the shipped paper-mode config. Runtime state and keys
# come in at `docker run`; no secret is baked in.
FROM python:3.12-slim-bookworm AS build
WORKDIR /build
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip wheel --no-cache-dir --no-deps --wheel-dir /dist .

FROM python:3.12-slim-bookworm
ARG TRADA_CODE_COMMIT=unknown
ENV TRADA_CODE_COMMIT=${TRADA_CODE_COMMIT} \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
COPY --from=build /dist /tmp/dist
RUN pip install --no-cache-dir "$(ls /tmp/dist/*.whl)[test]" && rm -rf /tmp/dist
# git is needed by the test fixtures, which build temporary authorization repos. The
# guard itself binds hashes, not git (addendum 2026-12-10).
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --shell /usr/sbin/nologin trada
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
COPY tests ./tests
COPY prereg ./prereg
COPY config ./config
COPY docs ./docs
RUN chown -R trada:trada /app
USER trada
CMD ["trada", "--help"]
