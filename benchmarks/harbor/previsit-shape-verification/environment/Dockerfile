# syntax=docker/dockerfile:1.7
FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3 AS source
ADD --checksum=sha256:d258cefef7e627fcac888bbc067abc89d7b115e4ddd8dcc322c95427c1934b8c https://codeload.github.com/ZIYUEZHANG0731/continucare-agent/tar.gz/0514588299da5cebc10b5da667d111d50b47f46c /tmp/source.tar.gz
RUN archive_dir=continucare-agent-0514588299da5cebc10b5da667d111d50b47f46c && \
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
    python -m pip install --no-cache-dir -r requirements-v2.txt anyio==4.16.0 click==8.5.1 h11==0.16.0 idna==3.20 httpx==0.29.0 httpcore==1.0.9
