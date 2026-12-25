# syntax=docker/dockerfile:1.7
# Single-node Baler on free-threaded CPython 3.14 (no GIL): same app, same data
# directory, ~3x the requests/s of the GIL build under concurrent clients
# (todo/single-node-log.md, "Throughput"). One process still; the GIL build
# (docker/single.Dockerfile) is ~18% faster for a single client.
#
#   docker build -f docker/single-ft.Dockerfile -t baler-single:ft .
#   docker run -d -p 8080:8080 -v baler-data:/data baler-single:ft
#
# Live data over MQTT (Windrow) is opt-in: the broker listens on loopback
# unless told otherwise, and accepts only `device` accounts - a password that
# opens the broker and nothing else (MQTT sends it in the clear; no TLS yet):
#   docker run -d -p 8080:8080 -p 1883:1883 -e BALER_MQTT_HOST=0.0.0.0 -v baler-data:/data baler-single:ft
#   docker exec <container> python -m baler.single create-admin --data /data \
#       --role device --email windrow@site-a --password '...'
#
# Differences from the GIL image: CPython comes from uv (there is no official
# free-threaded python image), psycopg is the pure-Python one over Debian's
# libpq (psycopg-binary has no cp314t wheel; single-node never connects to
# Postgres, the import just has to work), openhay is built for cp314t.

ARG PYTHON=3.14t

FROM rust:1-slim-bookworm AS openhay
ARG PYTHON
ARG OPENHAY_REF=8c3b7c31e7bfdfb8545a9da5bfe90782ba65c2f6
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
RUN uv python install ${PYTHON} && uv tool install "maturin>=1.5,<2"
ADD https://github.com/jacobnash/openhay.git#${OPENHAY_REF} /openhay
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/openhay/target \
    cd /openhay/crates/openhay-py \
    && /root/.local/bin/maturin build --release --interpreter "$(uv python find ${PYTHON})" --out /wheels

FROM debian:bookworm-slim
ARG PYTHON
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
# jemalloc, not glibc malloc: under mixed load at 100k records glibc's per-thread arenas
# fragmented to ~3.1 GB resident where jemalloc held ~1.2-1.3 GB, at the same throughput
# (soak, 2026-12-21: Python's own heap grew <10 MB; malloc_trim recovered 0.24 GB of 3.2).
# Baler's own code doesn't depend on it: unset LD_PRELOAD to run on glibc.
RUN apt-get update && apt-get install -y --no-install-recommends libjemalloc2 libpq5 ca-certificates \
    && ln -s "$(ls /usr/lib/*/libjemalloc.so.2)" /usr/local/lib/libjemalloc.so.2 \
    && rm -rf /var/lib/apt/lists/*
ENV LD_PRELOAD=/usr/local/lib/libjemalloc.so.2
# UV_COMPILE_BYTECODE: uv doesn't write .pyc by default and PYTHONDONTWRITEBYTECODE stops Python
# doing it at run time, so every console worker compiled pandas again (1.05 s import vs 0.29 s)
ENV UV_PYTHON_INSTALL_DIR=/opt/python VIRTUAL_ENV=/opt/venv PATH=/opt/venv/bin:$PATH UV_COMPILE_BYTECODE=1
RUN uv python install ${PYTHON} && uv venv --python ${PYTHON} /opt/venv
COPY --from=openhay /wheels /wheels
RUN uv pip install --no-cache /wheels/openhay-*.whl && rm -rf /wheels
# pyproject's runtime dependencies, with psycopg (pure) in place of psycopg[binary]
RUN uv pip install --no-cache "rdflib>=7.6.0" "requests>=2.34.2" "opentelemetry-api>=1.45.2" \
    "opentelemetry-sdk>=1.45.2" "opentelemetry-exporter-otlp-proto-http>=1.45.2" "psycopg>=3.3.8" \
    "psycopg-pool>=3.3.3" "paho-mqtt>=2.2.0" "pyyaml>=6.0.3" "pyjwt>=2.15.1" "cryptography>=50.0.2" \
    "pyoxigraph>=0.5.13" "numpy>=2.0" "pandas>=2.3.3" "amqtt==0.12.2"
WORKDIR /app
COPY pyproject.toml ./
COPY src/ ./src/
COPY rules/ ./rules/
COPY ontology/ ./ontology/
COPY haystack-api-openapi.yaml ./
RUN uv pip install --no-cache --no-deps -e . \
    && python -c "import sys, baler.single.app; assert not sys._is_gil_enabled(), 'GIL came back on'"
ENV BALER_DATA=/data BALER_HOST=0.0.0.0 BALER_PORT=8080 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
VOLUME /data
EXPOSE 8080 1883
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2)" || exit 1
CMD ["python", "-m", "baler.single", "serve"]
