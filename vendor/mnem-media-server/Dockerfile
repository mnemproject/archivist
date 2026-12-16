# mnem-media-server — the content gateway + PLAT-2 (mnem TV) stream server, for Cloud Run.
#
# Two stages: build the static-ish Rust binary, then run it on a slim Debian base. The container binds
# 0.0.0.0:$PORT (Cloud Run injects PORT) via MS_BIND=0.0.0.0. Secrets + the stream mirror are wired at
# deploy time, never baked in: MS_CAPABILITY_KEY from Secret Manager, MS_STREAM_MIRROR_DIR from a
# mounted GCS volume (gcsfuse) that Cloudflare fronts for viewer fan-out. See ops/deploy-tv.sh.
FROM rust:1-bookworm AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock* ./
COPY src ./src
RUN cargo build --release --locked || cargo build --release

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /src/target/release/mnem-media-server /usr/local/bin/mnem-media-server
# Container defaults: listen on all interfaces (Cloud Run health-checks 0.0.0.0:$PORT); the local
# store + stream mirror default under /var/lib/mnem (a GCS volume mount overrides MS_STREAM_MIRROR_DIR).
ENV MS_BIND=0.0.0.0 \
    MS_STORE_ROOT=/var/lib/mnem/store \
    MS_STREAM_MIRROR_DIR=/var/lib/mnem/mirror
# MS_CAPABILITY_KEY (hex) and MS_STREAM_MIRROR_DIR (the mounted bucket) are set by the deploy.
EXPOSE 8066
ENTRYPOINT ["/usr/local/bin/mnem-media-server"]
