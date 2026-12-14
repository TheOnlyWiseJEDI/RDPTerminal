FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

LABEL org.opencontainers.image.title="RDPTerminal" \
      org.opencontainers.image.version="1.0.0" \
      org.opencontainers.image.licenses="LicenseRef-PolyForm-Strict-1.0.0" \
      org.opencontainers.image.description="Persistent browser-based remote desktop workspace"

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt requirements.lock ./
# Apply reviewed Bookworm security updates to the packages shipped by the pinned base.
# Bookworm still lists CVE-2025-47268 as open for iputils-ping. See docs/deployment.md.
RUN apt-get update \
    && apt-get install -y --no-install-recommends --no-remove \
        bsdutils=1:2.38.1-5+deb12u4 \
        iputils-ping=3:20221126-1+deb12u1 \
        libblkid1=2.38.1-5+deb12u4 \
        libc-bin=2.36-9+deb12u15 \
        libc6=2.36-9+deb12u15 \
        libmount1=2.38.1-5+deb12u4 \
        libpam-modules=1.5.2-6+deb12u3 \
        libpam-modules-bin=1.5.2-6+deb12u3 \
        libpam-runtime=1.5.2-6+deb12u3 \
        libpam0g=1.5.2-6+deb12u3 \
        libsmartcols1=2.38.1-5+deb12u4 \
        libuuid1=2.38.1-5+deb12u4 \
        libzstd1=1.5.4+dfsg2-5+deb12u1 \
        mount=2.38.1-5+deb12u4 \
        util-linux=2.38.1-5+deb12u4 \
        util-linux-extra=2.38.1-5+deb12u4 \
        zlib1g=1:1.2.13.dfsg-1+deb12u1 \
    && install -m 0755 /usr/bin/ping /usr/bin/ping.unprivileged \
    && mv /usr/bin/ping.unprivileged /usr/bin/ping \
    && rm -rf /var/lib/apt/lists/* \
    && printf '%s\n' 'pip==26.3.1 --hash=sha256:5a08f47025d7d2502ca1434017098ba9ad26ab253cbfde8065aa4accc0d22afb' \
        | python -m pip install --no-cache-dir --only-binary=:all: --require-hashes -r /dev/stdin \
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
