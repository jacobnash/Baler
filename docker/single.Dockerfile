# syntax=docker/dockerfile:1.7
# Single-node Baler: one container, one process, one data volume.
#
#   docker build -f docker/single.Dockerfile -t baler-single .
#   docker run -d -p 127.0.0.1:8080:8080 -v baler-data:/data --security-opt seccomp=docker/seccomp/baler.json baler-single
#   (or: docker compose -f docker/compose.single.yml up -d)
#
# The seccomp profile lets code workers make their network namespace (Docker's default refuses it, and the
# code sandbox then has four layers of five): docker/seccomp/README.md.
#
# Live data over MQTT (Windrow) is opt-in: the broker listens on loopback
# unless told otherwise, and accepts only `device` accounts - a password that
# opens the broker and nothing else (MQTT sends it in the clear; no TLS yet):
#   docker run -d -p 8080:8080 -p 1883:1883 -e BALER_MQTT_HOST=0.0.0.0 -v baler-data:/data baler-single
#   docker exec <container> python -m baler.single create-admin --data /data \
#       --role device --email windrow@site-a --password '...'
#   open http://localhost:8080/  (first run asks for the admin account)
#
# Multi-arch: every dependency has amd64 and arm64 wheels except openhay,
# which the first stage compiles for the build platform:
#   docker buildx build --platform linux/amd64,linux/arm64 -f docker/single.Dockerfile .

FROM rust:1-slim-bookworm AS openhay
# Pinned to an openhay commit; bump together with pyproject.toml and the main Dockerfile.
ARG OPENHAY_REF=8c3b7c31e7bfdfb8545a9da5bfe90782ba65c2f6
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-pip \
    && pip3 install --break-system-packages --no-cache-dir "maturin>=1.5,<2"
ADD https://github.com/jacobnash/openhay.git#${OPENHAY_REF} /openhay
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/openhay/target \
    cd /openhay/crates/openhay-py \
    && maturin build --release --interpreter python3 --out /wheels

FROM python:3.12-slim
WORKDIR /app
# The build this image is: GET /health and the UI header report it (BALER_VERSION, "dev" if unset).
#   docker build --build-arg BALER_VERSION=$(git rev-parse --short HEAD) -f docker/single.Dockerfile .
ARG BALER_VERSION=dev
ENV BALER_VERSION=${BALER_VERSION}
# jemalloc, not glibc malloc: under mixed load at 100k records glibc's per-thread arenas
# fragmented to ~3.1 GB resident where jemalloc held ~1.2-1.3 GB, at the same throughput
# (soak, 2026-12-21: Python's own heap grew <10 MB; malloc_trim recovered 0.24 GB of 3.2).
# Baler's own code doesn't depend on it: unset LD_PRELOAD to run on glibc.
RUN apt-get update && apt-get install -y --no-install-recommends libjemalloc2 \
    && ln -s "$(ls /usr/lib/*/libjemalloc.so.2)" /usr/local/lib/libjemalloc.so.2 \
    && rm -rf /var/lib/apt/lists/*
ENV LD_PRELOAD=/usr/local/lib/libjemalloc.so.2
COPY --from=openhay /wheels /wheels
RUN pip install --no-cache-dir /wheels/openhay-*.whl && rm -rf /wheels
COPY pyproject.toml ./
RUN mkdir -p src/baler && touch src/baler/__init__.py \
    && pip install --no-cache-dir -e ".[single,mqtt,bacnet]"
COPY src/ ./src/
# The vocab and mapping files the importer and filters read at runtime.
COPY rules/ ./rules/
COPY ontology/ ./ontology/
COPY haystack-api-openapi.yaml ./
ENV BALER_DATA=/data BALER_HOST=0.0.0.0 BALER_PORT=8080 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
VOLUME /data
# 8080: the UI and Haystack API. 1883: MQTT, for Windrow (operator/admin accounts log in;
# anonymous only on loopback, so not from outside the container). BALER_MQTT_PORT=0: off.
EXPOSE 8080 1883
# HTTPS when BALER_TLS or BALER_TLS_CERT is set (loopback, so the certificate isn't checked here)
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import os,ssl,urllib.request as u; t=os.environ.get('BALER_TLS') or os.environ.get('BALER_TLS_CERT'); u.urlopen(('https' if t else 'http')+'://127.0.0.1:8080/health', timeout=2, context=ssl._create_unverified_context() if t else None)" || exit 1
CMD ["python", "-m", "baler.single", "serve"]
