# syntax=docker/dockerfile:1.7
FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3 AS source
ADD --checksum=sha256:9c2ca696393ecfccb11c8a7e0bcf9aeaa1254d29a5b0cd5e420d2944accdee5a https://codeload.github.com/ZIYUEZHANG0731/continucare-agent/tar.gz/50164c6285f083d1099144c6c8c19f25838d8a76 /tmp/source.tar.gz
RUN archive_dir=continucare-agent-50164c6285f083d1099144c6c8c19f25838d8a76 && \
    mkdir /snapshot && \
    tar -xzf /tmp/source.tar.gz -C /snapshot --exclude="*/continucare_v2/data" --strip-components=1 \
        "$archive_dir/continucare_v2" "$archive_dir/requirements-v2.txt" \
        "$archive_dir/NOTICE.md" "$archive_dir/AUTHORS.md" && \
    tar -xzf /tmp/source.tar.gz -C /snapshot --strip-components=1 \
        "$archive_dir/continucare_v2/data/previsit_paper_skill.json"

FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3
WORKDIR /app
COPY --from=source /snapshot/ /app/
COPY synthetic-education.json /app/continucare_v2/data/followup_education.json
RUN cp /app/continucare_v2/data/followup_education.json /app/continucare_v2/data/clinical_followup.json && \
    sed -i '/^SOURCE_HOSTS = {/a\    "example.org",' /app/continucare_v2/knowledge.py && \
    python -m pip install --no-cache-dir -r requirements-v2.txt anyio==4.16.0 click==8.5.1 h11==0.16.0 idna==3.20
