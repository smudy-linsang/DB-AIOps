# syntax=docker/dockerfile:1.7
ARG BASE=ghcr.io/cloudnative-pg/postgresql:16.16-standard-bookworm@sha256:026eb7f7cd4be17d67bc2d4b4a59f5b7e23d65fd94192c42a51663b7a79b7e4f
FROM ${BASE} AS builder
USER root
RUN apt-get update && apt-get install -y --no-install-recommends build-essential cmake postgresql-server-dev-16 libssl-dev && rm -rf /var/lib/apt/lists/*
ADD --checksum=sha256:190a5f6a4ceae0aafaf4c78496cdb0e72f9f1bf37a0201565ec5329de6fb933b https://codeload.github.com/timescale/timescaledb/tar.gz/692795d0cf7126e816d1f30b323f24b1473d82e9 /tmp/source.tar.gz
WORKDIR /source
RUN tar -xzf /tmp/source.tar.gz --strip-components=1 \
    && cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DREGRESS_CHECKS=OFF -DTAP_CHECKS=OFF -DWARNINGS_AS_ERRORS=OFF \
    && cmake --build build --parallel 8 \
    && DESTDIR=/staged cmake --install build \
    && test -s /staged/usr/share/postgresql/16/extension/timescaledb--2.32.1.sql

FROM ${BASE}
COPY --from=builder /staged/ /
