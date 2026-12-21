# The tarkan runtime: what tarkan build lays over every agent's own image.
# Everything lands in /opt/tarkan; the agent image needs python3 and glibc.
FROM debian:bookworm-slim AS build
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL https://claude.ai/install.sh | bash \
 && mkdir -p /opt/tarkan/bin \
 && cp -L /root/.local/bin/claude /opt/tarkan/bin/claude
COPY server.py /opt/tarkan/server.py

FROM scratch
COPY --from=build /opt/tarkan /opt/tarkan
