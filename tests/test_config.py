import pytest

from forwarder.config import ConfigError, load

from .conftest import PASSWORD


def test_defaults(env):
    cfg = load(env)
    assert cfg.host == "db.example.test"
    assert cfg.user == "forwarder"
    assert cfg.password == PASSWORD
    assert cfg.port == 3306
    assert cfg.database == "misp"
    assert cfg.tls == "verify"
    assert cfg.state_database == "misp_log_forwarder"
    assert cfg.tables == ("logs", "audit_logs")
    assert cfg.retention_minutes == 120
    assert cfg.gap_timeout_minutes == 60
    assert cfg.batch_size == 1000
    assert cfg.max_rows_per_run == 100000
    assert cfg.dry_run is False
    assert cfg.log_format == "json"
    assert cfg.misp_timezone == "UTC"


def test_password_not_in_repr(env):
    assert PASSWORD not in repr(load(env))


def test_password_keeps_spaces(env):
    env["MYSQL_PASSWORD"] = " pass word "
    assert load(env).password == " pass word "


@pytest.mark.parametrize("missing", ["MYSQL_HOST", "MYSQL_USER", "MYSQL_PASSWORD"])
@pytest.mark.parametrize("value", [None, "   "])
def test_required(env, missing, value):
    if value is None:
        del env[missing]
    else:
        env[missing] = value
    with pytest.raises(ConfigError, match=missing):
        load(env)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MYSQL_PORT", "0"),
        ("MYSQL_PORT", "abc"),
        ("MYSQL_TLS", "maybe"),
        ("MYSQL_DATABASE", "misp; DROP"),
        ("STATE_DATABASE", "a`b"),
        ("LOG_TABLES", "logs,users"),
        ("LOG_TABLES", " , "),
        ("RETENTION_MINUTES", "-1"),
        ("GAP_TIMEOUT_MINUTES", "0"),
        ("BATCH_SIZE", "0"),
        ("BATCH_SIZE", "10001"),
        ("DRY_RUN", "perhaps"),
        ("LOG_FORMAT", "xml"),
    ],
)
def test_invalid(env, name, value):
    env[name] = value
    with pytest.raises(ConfigError, match=name):
        load(env)


def test_max_rows_at_least_batch(env):
    env["BATCH_SIZE"] = "500"
    env["MAX_ROWS_PER_RUN"] = "100"
    with pytest.raises(ConfigError, match="MAX_ROWS_PER_RUN"):
        load(env)


def test_state_database_must_differ(env):
    env["STATE_DATABASE"] = "misp"
    with pytest.raises(ConfigError, match="STATE_DATABASE"):
        load(env)


def test_overrides(env):
    env.update(
        {
            "MYSQL_PORT": "3307",
            "MYSQL_TLS": "Disabled",
            "LOG_TABLES": "logs, logs",
            "RETENTION_MINUTES": "0",
            "DRY_RUN": "yes",
            "LOG_FORMAT": "TEXT",
        }
    )
    cfg = load(env)
    assert (cfg.port, cfg.tls, cfg.tables, cfg.retention_minutes, cfg.dry_run, cfg.log_format) == (
        3307,
        "disabled",
        ("logs",),
        0,
        True,
        "text",
    )


def test_misp_timezone(env):
    assert load({**env, "MISP_TIMEZONE": "America/New_York"}).misp_timezone == "America/New_York"
    for bad in ("Mars/Olympus", "../etc/passwd", "UTC+1"):
        with pytest.raises(ConfigError, match="MISP_TIMEZONE"):
            load({**env, "MISP_TIMEZONE": bad})
