# A server and a client on Blood's `pkg/quic`, which is ngtcp2 with OpenSSL. The build context is this folder.
FROM debian:sid
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git clang lld libssl-dev libngtcp2-dev libngtcp2-crypto-ossl-dev \
    && rm -rf /var/lib/apt/lists/*
# Blood refuses to compile a package's C code against headers that are links to somewhere else.
RUN find /usr/include -type l | while read -r link; do target=$(readlink -f "$link"); \
    case "$target" in /usr/include/*) ;; *) rm "$link"; cp -rL "$target" "$link" ;; esac; done
ARG BLOOD=0.0.26
RUN set -e; case "$(uname -m)" in x86_64) host=linux-x86_64 ;; *) host=linux-arm64 ;; esac; \
    base=https://github.com/anomalyco/blood/releases/download/v$BLOOD; file=blood-$BLOOD-$host.tar.gz; \
    cd /tmp; curl -fsSLO "$base/$file"; curl -fsSLO "$base/SHA256SUMS.txt"; \
    grep "  $file\$" SHA256SUMS.txt | sha256sum -c -; mkdir /opt/blood; tar -xzf "$file" -C /opt/blood; rm "$file"
ENV PATH=/opt/blood:$PATH
WORKDIR /server
COPY package.blood main.blood client.blood engine.blood ./
# Only a package's `entry` may use C. All three share one layer so Blood's workspace store stays writable on overlayfs.
RUN blood pkg lock && blood pkg fetch \
    && blood build --dev -o /usr/local/bin/server \
    && sed -i s/server.main/client.main/ package.blood && blood build -o /usr/local/bin/client \
    && sed -i s/client.main/engine.main/ package.blood && blood build -o /usr/local/bin/engine
CMD ["server"]
