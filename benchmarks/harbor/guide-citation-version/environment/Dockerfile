# syntax=docker/dockerfile:1.7
FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3
WORKDIR /app
ADD --checksum=sha256:d6cd1e05ed73d550c344c61bf6ca61aa048725e203512f2eb92799b71673d92e https://codeload.github.com/ZIYUEZHANG0731/continucare-agent/tar.gz/7f8515829a54b4632e3e1c97b7e11a35a1f3dec3 /tmp/source.tar.gz
RUN archive_dir=continucare-agent-7f8515829a54b4632e3e1c97b7e11a35a1f3dec3 && \
    tar -xzf /tmp/source.tar.gz --exclude="*/data/followup_education.json" --strip-components=1 "$archive_dir/continucare_v2" \
        "$archive_dir/requirements-v2.txt" "$archive_dir/NOTICE.md" "$archive_dir/AUTHORS.md" && \
    rm /tmp/source.tar.gz && \
    python -m pip install --no-cache-dir -r requirements-v2.txt anyio==4.16.0 click==8.5.1 h11==0.16.0 idna==3.20
COPY synthetic-education.json /app/continucare_v2/data/followup_education.json
RUN sed -i '/^SOURCE_HOSTS = {/a\    "example.org",' /app/continucare_v2/knowledge.py
