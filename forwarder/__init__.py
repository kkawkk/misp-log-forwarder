"""Forward MISP's audit log tables to stdout as JSON lines, then delete forwarded rows past a retention period."""

from collections.abc import Mapping


def build_info(env: Mapping[str, str]) -> tuple[str, str]:
    """Version and git commit of the image: set at build time from the git tag (see Dockerfile), never by hand."""
    version = env.get("FORWARDER_VERSION", "").strip() or "dev"
    revision = env.get("FORWARDER_REVISION", "").strip() or "unknown"
    return version, revision
