FROM rust:1.98-bookworm AS bridge
RUN apt-get update && apt-get install -y --no-install-recommends pkg-config libssl-dev clang cmake && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY railway-dashboard/bridge/ ./
RUN cargo test && cargo build --release

FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends libssl3 ca-certificates bash && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY railway-dashboard/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY railway-dashboard/app.py railway-dashboard/start.sh railway-dashboard/supervisor.py ./
COPY --from=bridge /build/target/release/personal-number-bridge /usr/local/bin/personal-number-bridge
ENV DASHBOARD_RUNTIME=/run/number-dashboard DASHBOARD_DATA=/data
EXPOSE 8080
CMD ["/bin/bash", "/app/start.sh"]
