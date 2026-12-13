FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

LABEL org.opencontainers.image.title="RDPTerminal" \
      org.opencontainers.image.version="1.0.0" \
      org.opencontainers.image.licenses="LicenseRef-PolyForm-Strict-1.0.0" \
      org.opencontainers.image.description="Persistent browser-based remote desktop workspace"

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt requirements.lock ./
# Bookworm still lists CVE-2025-47268 as open for iputils-ping; see docs/deployment.md.
RUN apt-get update \
    && apt-get install -y --no-install-recommends iputils-ping=3:20221126-1+deb12u1 \
    && install -m 0755 /usr/bin/ping /usr/bin/ping.unprivileged \
    && mv /usr/bin/ping.unprivileged /usr/bin/ping \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --no-cache-dir --only-binary=:all: -r requirements.txt -c requirements.lock \
    && groupadd --gid 1000 rdpterminal \
    && useradd --uid 1000 --gid 1000 --no-create-home rdpterminal \
    && install -d -m 0700 -o 1000 -g 1000 /data

COPY app.py README.md LICENSE COPYRIGHT ./
COPY licenses/ ./licenses/
COPY rdpterminal/ ./rdpterminal/
COPY docs/ ./docs/
ENV RDPTERMINAL_DATA_DIR=/data RDPTERMINAL_HOST=0.0.0.0 RDPTERMINAL_PORT=3320
USER 1000:1000
EXPOSE 3320
ENTRYPOINT ["python", "/app/app.py"]
