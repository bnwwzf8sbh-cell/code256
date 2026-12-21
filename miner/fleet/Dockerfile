# Code256 / 118^118 Stratum v1 worker image (build context: the miner/ directory)
#   docker build -f fleet/Dockerfile -t code256-worker miner/
#   docker run -d -e STRATUM_HOST=<STRATUM_HOST> -e WORKER_NAME=worker-001 code256-worker
FROM debian:bookworm-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends g++ \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY code256_hasher.cpp ./
# Portable across x86-64 hosts (SHA-NI is detected at runtime, scalar fallback otherwise).
RUN g++ -O3 -std=c++20 -pthread -o code256_hasher code256_hasher.cpp

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 libstdc++6 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --no-create-home --shell /usr/sbin/nologin worker
WORKDIR /app
COPY --from=build /src/code256_hasher /app/code256_hasher
COPY fleet/stratum_worker.py /app/stratum_worker.py
RUN chmod 0755 /app/code256_hasher /app/stratum_worker.py
ENV STRATUM_HOST=STRATUM_HOST \
    STRATUM_PORT=3333 \
    WORKER_NAME=worker-001 \
    STRATUM_PASSWORD=x \
    THREADS=2 \
    STATS_INTERVAL=30 \
    STATS_FORMAT=text
USER worker
STOPSIGNAL SIGTERM
ENTRYPOINT ["python3", "/app/stratum_worker.py"]
