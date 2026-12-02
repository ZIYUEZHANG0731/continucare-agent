FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3 AS core
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/browsers PYTHONDONTWRITEBYTECODE=1
COPY requirements-v2*.txt /tmp/
RUN python -m pip install --no-cache-dir -r /tmp/requirements-v2.txt -r /tmp/requirements-v2-push.txt -r /tmp/requirements-v2-passkeys.txt httpx==0.29.0 pytest==8.4.2 playwright==1.65.2
FROM core AS browsers
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources && apt-get update && apt-get install -y --no-install-recommends libatomic1 git
RUN python -m playwright install --with-deps --only-shell chromium && rm -rf /var/lib/apt/lists/*
WORKDIR /repo
