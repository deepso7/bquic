# The programs for Linux, and what it takes to build bquic's. The build context is this folder.
FROM golang:1.26.5 AS go
WORKDIR /go/speed
COPY go ./
RUN go build -o /speed-go .

FROM rust:1.100 AS rust
WORKDIR /rust
COPY rust ./
RUN cargo build --release --locked && cp target/release/speed-rust /speed-rust

FROM debian:sid
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git clang lld python3 libssl-dev libngtcp2-dev libngtcp2-crypto-ossl-dev \
    && rm -rf /var/lib/apt/lists/*
# Blood refuses to compile a package's C code against headers that are links to somewhere else.
RUN find /usr/include -type l | while read -r link; do target=$(readlink -f "$link"); \
    case "$target" in /usr/include/*) ;; *) rm "$link"; cp -rL "$target" "$link" ;; esac; done
ARG BLOOD=0.0.19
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
