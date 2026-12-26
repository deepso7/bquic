# The programs for Linux, and what it takes to build bquic's. The build context is this folder.
FROM golang:1.26.5 AS go
WORKDIR /go/speed
COPY go ./
RUN go build -o /speed-go .

FROM rust:1.100 AS rust
WORKDIR /rust
COPY rust ./
RUN cargo build --release --locked && cp target/release/speed-rust /speed-rust

# msquic's tool, with OpenSSL 3.5, which msquic has too. README.md says what the patch is for.
FROM rust:1.100 AS msquic
ARG MSQUIC=2.6.5
COPY secnetperf.patch /
RUN set -e; apt-get update; apt-get install -y --no-install-recommends cmake; \
    git clone -q --depth 1 -b v$MSQUIC https://github.com/microsoft/msquic /msquic; cd /msquic; git apply /secnetperf.patch; \
    cmake -B build -DCMAKE_BUILD_TYPE=Release -DQUIC_BUILD_PERF=ON -DQUIC_BUILD_SHARED=OFF -DQUIC_TLS_LIB=openssl \
        -DQUIC_USE_EXTERNAL_OPENSSL=ON -DCMAKE_CXX_STANDARD_LIBRARIES="-lzstd -lz"; \
    cmake --build build -j "$(nproc)" --target secnetperf; strip -o /secnetperf build/bin/Release/secnetperf; \
    cd /; rm -r /msquic /var/lib/apt/lists/*; apt-get purge -y --autoremove cmake

FROM debian:sid
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git iproute2 clang lld python3 libssl-dev libngtcp2-dev libngtcp2-crypto-ossl-dev \
    && rm -rf /var/lib/apt/lists/*
# Blood refuses to compile a package's C code against headers that are links to somewhere else.
RUN find /usr/include -type l | while read -r link; do target=$(readlink -f "$link"); \
    case "$target" in /usr/include/*) ;; *) rm "$link"; cp -rL "$target" "$link" ;; esac; done
ARG BLOOD=0.0.20
RUN set -e; case "$(uname -m)" in x86_64) host=linux-x86_64 ;; *) host=linux-arm64 ;; esac; \
    base=https://github.com/anomalyco/blood/releases/download/v$BLOOD; file=blood-$BLOOD-$host.tar.gz; \
    cd /tmp; curl -fsSLO "$base/$file"; curl -fsSLO "$base/SHA256SUMS.txt"; \
    grep "  $file\$" SHA256SUMS.txt | sha256sum -c -; mkdir /opt/blood; tar -xzf "$file" -C /opt/blood; rm "$file"
ENV PATH=/opt/blood:$PATH
WORKDIR /ngtcp2
COPY ngtcp2 ./
RUN blood pkg lock && blood pkg fetch && blood build -o /usr/local/bin/speed-ngtcp2
COPY --from=go /speed-go /usr/local/bin/
COPY --from=rust /speed-rust /usr/local/bin/
COPY --from=msquic /secnetperf /usr/local/bin/
