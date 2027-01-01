FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/data/home \
    AIHEAD_COCKPIT_HOST=0.0.0.0 \
    AIHEAD_COCKPIT_PORT=7420 \
    AIHEAD_COCKPIT_ALLOW_REMOTE=1 \
    AIHEAD_COCKPIT_NO_OPEN=1 \
    AIHEAD_COCKPIT_AUTH_DIR=/data/home/.herdr-master/cockpit

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src ./src
COPY skills ./skills
COPY scripts ./scripts
COPY docs ./docs

RUN pip install --no-cache-dir . && mkdir -p /data/home/.herdr-master/cockpit && chmod 777 /data/home /data/home/.herdr-master /data/home/.herdr-master/cockpit

EXPOSE 7420

ENTRYPOINT ["aihead", "cockpit"]
