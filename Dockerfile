# Pinned by digest (python 3.14.10 on Alpine) so Dependabot opens a PR
# whenever the base image is rebuilt with security fixes. Both dependencies
# ship musllinux wheels (PyMySQL is pure Python), so nothing is compiled.
FROM python:3.14.10-alpine@sha256:9585527f17c3a40b81ccc6ddaedf7c50752e761dab54968009f7a4b634d4cc67

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore \
    HOME=/tmp

WORKDIR /app

COPY requirements.txt .
# pip is not needed at run time: removing it keeps it out of image scans.
RUN pip install --no-cache-dir -r requirements.txt \
    && pip uninstall -y pip \
    && addgroup -S -g 10001 forwarder \
    && adduser -S -D -H -u 10001 -G forwarder -s /sbin/nologin forwarder

COPY forwarder/ forwarder/
RUN python -m compileall -q forwarder

# Version and commit last, so that a new tag or commit does not invalidate the cached layers above. CI passes
# both from git (VERSION from a v* tag); the job logs them at start. Nothing in the code holds a version number.
ARG VERSION=dev
ARG REVISION=unknown
LABEL org.opencontainers.image.title="misp-log-forwarder" \
      org.opencontainers.image.description="Scheduled job that prints new MISP audit log rows to stdout as JSON lines and deletes forwarded rows after a retention period" \
      org.opencontainers.image.source="https://github.com/kkawkk/misp-log-forwarder" \
      org.opencontainers.image.licenses="GPL-3.0-only" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}"
ENV FORWARDER_VERSION=${VERSION} \
    FORWARDER_REVISION=${REVISION}

USER 10001:10001

ENTRYPOINT ["python", "-m", "forwarder"]
