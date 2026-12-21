# Pinned by digest (python 3.14.10 on Alpine) so Dependabot opens a PR
# whenever the base image is rebuilt with security fixes. Both dependencies
# ship musllinux wheels (PyMySQL is pure Python), so nothing is compiled.
FROM python:3.14.11-alpine@sha256:9d944bbbe74e157fd2489f44c5217fdf29c5edde90a11f1a99626570ae0ce193

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore \
    HOME=/tmp

WORKDIR /app

COPY requirements.txt .
# The job needs neither pip nor a shell: this RUN is the last one with a shell.
# - pip: uninstalled; ensurepip (a bundled pip wheel), IDLE and Tk go too.
# - shell, BusyBox tools (wget, nc, ...) and apk: removed with apk itself, so
#   its package database, which Trivy reads, still matches the files.
#   alpine-baselayout (motd, crontab, /tmp) and ca-certificates (the
#   update-ca-certificates tool) are removed as well: both require /bin/sh.
#   The CA bundle (ca-certificates-bundle) and /etc/passwd
#   (alpine-baselayout-data) stay.
RUN pip install --no-cache-dir -r requirements.txt \
    && pip uninstall -y pip \
    && addgroup -S -g 10001 forwarder \
    && adduser -S -D -H -u 10001 -G forwarder -s /sbin/nologin forwarder \
    && rm -rf /usr/local/lib/python3.*/ensurepip /usr/local/lib/python3.*/idlelib /usr/local/lib/python3.*/tkinter \
    && apk add --no-network alpine-baselayout-data ca-certificates-bundle \
    && apk del --no-network --purge \
        alpine-baselayout ca-certificates busybox busybox-binsh ssl_client \
        scanelf musl-utils apk-tools libapk

# From here on there is no shell: RUN uses the exec form. Remove the BusyBox
# links left dangling, and recreate /tmp and /var/tmp (HOME is /tmp). The
# assert fails the build if apk kept BusyBox (it only warns when another
# package still requires /bin/sh, e.g. after a base image update).
RUN ["python", "-I", "-c", "import os; assert not os.path.exists('/bin/busybox'), 'apk kept BusyBox: a package still requires /bin/sh'; [os.remove(p) for d in ('/bin', '/sbin', '/usr/bin', '/usr/sbin') for p in (os.path.join(d, n) for n in os.listdir(d)) if os.path.islink(p) and not os.path.exists(p)]; [(os.makedirs(d, exist_ok=True), os.chmod(d, 0o1777)) for d in ('/tmp', '/var/tmp')]"]

COPY forwarder/ forwarder/
RUN ["python", "-m", "compileall", "-q", "forwarder"]

# Version and commit last, so that a new tag or commit does not invalidate the cached layers above. CI passes
# both from git (VERSION from a v* tag); the job logs them at start. Nothing in the code holds a version number.
ARG VERSION=dev
ARG REVISION=unknown
LABEL org.opencontainers.image.title="misp-log-forwarder" \
      org.opencontainers.image.description="Scheduled job that prints new MISP audit log rows to stdout as JSON lines and deletes forwarded rows after a retention period" \
      org.opencontainers.image.source="https://github.com/kkawkk/misp-log-forwarder" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}"
ENV FORWARDER_VERSION=${VERSION} \
    FORWARDER_REVISION=${REVISION}

USER 10001:10001

ENTRYPOINT ["python", "-m", "forwarder"]
