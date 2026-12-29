from __future__ import annotations

import subprocess

import pytest
from search_iwara_deploy import shell, system

from tests.deploy.conftest import make_config


def test_service_commands_drop_supplementary_groups():
    kwargs = system.service_user_kwargs(make_config())
    assert kwargs == {"user": "searchiwara", "group": "searchiwara", "extra_groups": []}


def test_service_env_only_exports_runtime_values():
    env = system.service_env(make_config(proxy="", metrics_token="x" * 32), interactive=True)
    assert env["SEARCH_IWARA_DB"] == "/var/lib/search-iwara/oreno3d.sqlite3"
    assert env["SEARCH_IWARA_REQUEST_RATE"] == "1.5"
    assert env["SEARCH_IWARA_LOG_FORMAT"] == "text"
    assert "SEARCH_IWARA_PROXY" not in env
    assert "SEARCH_IWARA_ALERT_WEBHOOK" not in env
    assert "SEARCH_IWARA_METRICS_TOKEN" not in env
    assert env["HOME"] == "/var/lib/search-iwara"


def test_run_service_command_uses_argv_and_drops_privileges(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 75, "", "")

    monkeypatch.setattr(shell, "run", fake_run)
    code = system.run_service_command(make_config(), ["sync", "latest"])
    assert code == 75
    cmd, kwargs = calls[0]
    assert cmd == ["/opt/search-iwara/.venv/bin/search-iwara", "sync", "latest"]
    assert kwargs["user"] == "searchiwara"
    assert kwargs["extra_groups"] == []
    assert kwargs["check"] is False


def test_metrics_access_summary():
    assert "bearer" in system.metrics_access_summary(make_config(metrics_token="t" * 32))
    assert "disabled" in system.metrics_access_summary(make_config(deploy_mode="public", web_host="0.0.0.0"))
    assert "nginx" in system.metrics_access_summary(make_config())
    labels = dict(system.config_summary_rows(make_config(api_docs_enabled=True)))
    assert labels["api docs"] == "enabled"
    assert "hsts max-age" in labels


def test_sync_exit_messages_cover_documented_codes():
    assert set(system.SYNC_EXIT_MESSAGES) == {0, 1, 2, 75}


def test_systemctl_value_is_empty_when_unavailable(monkeypatch: pytest.MonkeyPatch):
    def missing(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(subprocess, "run", missing)
    assert shell.systemctl_value("x.service", "User") == ""
    assert shell.systemctl_state("x.service") == ("unknown", "unknown")


def _debian_layout(tmp_path):  # type: ignore[no-untyped-def]
    from search_iwara_deploy.config import Paths

    available, enabled = tmp_path / "sites-available", tmp_path / "sites-enabled"
    available.mkdir()
    enabled.mkdir()
    (available / "default").write_text("server { listen 80 default_server; }")
    (enabled / "default").symlink_to(available / "default")
    paths = Paths(
        env_file=tmp_path / "env",
        systemd_dir=tmp_path / "systemd",
        nginx_site=available / "search-iwara.conf",
        nginx_enabled=enabled / "search-iwara.conf",
    )
    return paths, enabled / "default"


def test_catch_all_install_disables_the_stock_default_site(tmp_path):  # type: ignore[no-untyped-def]
    paths, default_link = _debian_layout(tmp_path)
    result = system.disable_stock_default_site(make_config(server_name="_"), paths)
    assert result is not None
    assert not default_link.exists()
    assert (tmp_path / "sites-available" / "default").exists()  # file kept for re-enabling


def test_named_site_or_custom_default_is_left_alone(tmp_path):  # type: ignore[no-untyped-def]
    paths, default_link = _debian_layout(tmp_path)
    assert system.disable_stock_default_site(make_config(server_name="search.example.com"), paths) is None
    assert default_link.is_symlink()
    default_link.unlink()
    custom = tmp_path / "elsewhere" / "default"
    custom.parent.mkdir()
    custom.write_text("server {}")
    default_link.symlink_to(custom)
    assert system.disable_stock_default_site(make_config(server_name="_"), paths) is None
    assert default_link.is_symlink()


def _stub_install_host(
    monkeypatch: pytest.MonkeyPatch,
    *,
    unit_states: dict[str, str],
    backup_code: int = 0,
    backup_error: BaseException | None = None,
    write_env_error: BaseException | None = None,
    write_units_error: BaseException | None = None,
    daemon_reload_error: BaseException | None = None,
) -> list[str]:
    events: list[str] = []

    def fake_write_env(_path: object, _cfg: object) -> None:
        events.append("write_env_file")
        if write_env_error is not None:
            raise write_env_error

    def fake_write_units(_cfg: object, _paths: object) -> None:
        events.append("write_units")
        if write_units_error is not None:
            raise write_units_error

    monkeypatch.setattr(system, "ensure_service_account", lambda _cfg: None)
    monkeypatch.setattr(system, "prepare_directories", lambda _cfg: None)
    monkeypatch.setattr(system, "sync_venv", lambda _cfg: None)
    monkeypatch.setattr(system, "check_service_access", lambda _cfg: None)
    monkeypatch.setattr(system, "write_env_file", fake_write_env)
    monkeypatch.setattr(system, "write_units", fake_write_units)
    monkeypatch.setattr(system, "apply_nginx", lambda _cfg, _paths: None)
    monkeypatch.setattr(system, "wait_for_health", lambda _cfg, attempts=15: True)
    monkeypatch.setattr(
        shell,
        "systemctl_state",
        lambda unit: (unit_states.get(unit, "inactive"), "enabled"),
    )

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        events.append(" ".join(cmd))
        if cmd == ["systemctl", "daemon-reload"] and daemon_reload_error is not None:
            raise daemon_reload_error
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def fake_backup(_cfg: object) -> int:
        events.append("backup_now")
        if backup_error is not None:
            raise backup_error
        return backup_code

    def fake_migrate(_cfg: object) -> None:
        events.append("migrate_database")

    monkeypatch.setattr(shell, "run", fake_run)
    monkeypatch.setattr(system, "backup_now", fake_backup)
    monkeypatch.setattr(system, "migrate_database", fake_migrate)
    return events


def test_update_deployment_serializes_backup_and_keeps_web_serving_during_snapshot(
    tmp_path, paths, monkeypatch: pytest.MonkeyPatch
):  # type: ignore[no-untyped-def]
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    db_file = tmp_path / "oreno3d.sqlite3"
    db_file.write_bytes(b"sqlite")
    config = make_config(app_dir=str(app_dir), db_path=str(db_file))
    events = _stub_install_host(
        monkeypatch,
        unit_states={
            "search-iwara-sync.timer": "active",
            "search-iwara-sync.service": "activating",
            "search-iwara-backup.timer": "active",
            "search-iwara-backup.service": "active",
            "search-iwara-web.service": "active",
        },
    )

    system.update_deployment(config, paths)

    stop_sync_timer = events.index("systemctl stop search-iwara-sync.timer")
    stop_sync_service = events.index("systemctl stop search-iwara-sync.service")
    stop_backup_timer = events.index("systemctl stop search-iwara-backup.timer")
    stop_backup_service = events.index("systemctl stop search-iwara-backup.service")
    backup_idx = events.index("backup_now")
    write_env_idx = events.index("write_env_file")
    write_units_idx = events.index("write_units")
    daemon_reload_idx = events.index("systemctl daemon-reload")
    stop_web = events.index("systemctl stop search-iwara-web.service")
    migrate_idx = events.index("migrate_database")
    restart_web = events.index("systemctl restart search-iwara-web.service")

    assert stop_sync_timer < stop_sync_service < backup_idx
    assert stop_backup_timer < stop_backup_service < backup_idx
    assert backup_idx < write_env_idx < write_units_idx < daemon_reload_idx < stop_web < migrate_idx
    assert migrate_idx < restart_web


def test_update_deployment_aborts_on_nonzero_backup_and_restores_active_timers(
    tmp_path, paths, monkeypatch: pytest.MonkeyPatch
):  # type: ignore[no-untyped-def]
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    db_file = tmp_path / "oreno3d.sqlite3"
    db_file.write_bytes(b"sqlite")
    config = make_config(app_dir=str(app_dir), db_path=str(db_file))
    events = _stub_install_host(
        monkeypatch,
        unit_states={
            "search-iwara-sync.timer": "active",
            "search-iwara-sync.service": "inactive",
            "search-iwara-backup.timer": "active",
            "search-iwara-backup.service": "active",
            "search-iwara-web.service": "active",
        },
        backup_code=1,
    )

    with pytest.raises(system.DeployError, match="pre-upgrade backup failed"):
        system.update_deployment(config, paths)

    backup_idx = events.index("backup_now")
    assert events.index("systemctl stop search-iwara-sync.timer") < backup_idx
    assert events.index("systemctl stop search-iwara-backup.timer") < backup_idx
    assert events.index("systemctl stop search-iwara-backup.service") < backup_idx
    assert events.index("systemctl start search-iwara-sync.timer") > backup_idx
    assert events.index("systemctl start search-iwara-backup.timer") > backup_idx
    assert "systemctl stop search-iwara-web.service" not in events
    assert "systemctl restart search-iwara-web.service" not in events
    assert "systemctl start search-iwara-web.service" not in events
    assert "write_env_file" not in events
    assert "write_units" not in events
    assert "systemctl daemon-reload" not in events
    assert "migrate_database" not in events


def test_update_deployment_aborts_on_backup_exception_and_restores_active_timers(
    tmp_path, paths, monkeypatch: pytest.MonkeyPatch
):  # type: ignore[no-untyped-def]
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    db_file = tmp_path / "oreno3d.sqlite3"
    db_file.write_bytes(b"sqlite")
    config = make_config(app_dir=str(app_dir), db_path=str(db_file))
    events = _stub_install_host(
        monkeypatch,
        unit_states={
            "search-iwara-sync.timer": "active",
            "search-iwara-backup.timer": "active",
            "search-iwara-web.service": "active",
        },
        backup_error=OSError("disk I/O failure"),
    )

    with pytest.raises(OSError, match="disk I/O failure"):
        system.update_deployment(config, paths)

    backup_idx = events.index("backup_now")
    assert events.index("systemctl start search-iwara-sync.timer") > backup_idx
    assert events.index("systemctl start search-iwara-backup.timer") > backup_idx
    assert "systemctl stop search-iwara-web.service" not in events
    assert "systemctl restart search-iwara-web.service" not in events
    assert "write_env_file" not in events
    assert "write_units" not in events
    assert "systemctl daemon-reload" not in events
    assert "migrate_database" not in events


def test_update_deployment_backup_failure_preserves_intentionally_inactive_timers(
    tmp_path, paths, monkeypatch: pytest.MonkeyPatch
):  # type: ignore[no-untyped-def]
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    db_file = tmp_path / "oreno3d.sqlite3"
    db_file.write_bytes(b"sqlite")
    config = make_config(app_dir=str(app_dir), db_path=str(db_file))
    events = _stub_install_host(
        monkeypatch,
        unit_states={
            "search-iwara-sync.timer": "inactive",
            "search-iwara-sync.service": "inactive",
            "search-iwara-backup.timer": "inactive",
            "search-iwara-backup.service": "active",
            "search-iwara-web.service": "active",
        },
        backup_code=1,
    )

    with pytest.raises(system.DeployError, match="pre-upgrade backup failed"):
        system.update_deployment(config, paths)

    assert "systemctl stop search-iwara-backup.service" in events
    assert "systemctl stop search-iwara-sync.timer" not in events
    assert "systemctl stop search-iwara-backup.timer" not in events
    assert "systemctl start search-iwara-sync.timer" not in events
    assert "systemctl start search-iwara-backup.timer" not in events
    assert "systemctl stop search-iwara-web.service" not in events
    assert "migrate_database" not in events

    # Mixed case: only the previously active timer is restored
    mixed_events = _stub_install_host(
        monkeypatch,
        unit_states={
            "search-iwara-sync.timer": "active",
            "search-iwara-backup.timer": "inactive",
            "search-iwara-web.service": "active",
        },
        backup_code=1,
    )
    with pytest.raises(system.DeployError, match="pre-upgrade backup failed"):
        system.update_deployment(config, paths)

    assert "systemctl start search-iwara-sync.timer" in mixed_events
    assert "systemctl start search-iwara-backup.timer" not in mixed_events


def test_update_deployment_skip_backup_bypasses_backup(tmp_path, paths, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    db_file = tmp_path / "oreno3d.sqlite3"
    db_file.write_bytes(b"sqlite")
    config = make_config(app_dir=str(app_dir), db_path=str(db_file))
    events = _stub_install_host(monkeypatch, unit_states={"search-iwara-web.service": "active"})

    system.update_deployment(config, paths, skip_backup=True)

    assert "backup_now" not in events
    assert "migrate_database" in events


def test_apply_install_fresh_install_skips_backup_when_db_missing(
    tmp_path, paths, monkeypatch: pytest.MonkeyPatch
):  # type: ignore[no-untyped-def]
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    db_file = tmp_path / "missing.sqlite3"
    config = make_config(app_dir=str(app_dir), db_path=str(db_file))
    events = _stub_install_host(monkeypatch, unit_states={})

    system.apply_install(config, paths)

    assert not any(event.startswith("systemctl stop ") for event in events)
    assert "backup_now" not in events
    assert "migrate_database" in events


def test_update_deployment_waits_for_deactivating_services_before_backup_and_migration(
    tmp_path, paths, monkeypatch: pytest.MonkeyPatch
):  # type: ignore[no-untyped-def]
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    db_file = tmp_path / "oreno3d.sqlite3"
    db_file.write_bytes(b"sqlite")
    config = make_config(app_dir=str(app_dir), db_path=str(db_file))
    events = _stub_install_host(
        monkeypatch,
        unit_states={
            "search-iwara-sync.timer": "inactive",
            "search-iwara-sync.service": "deactivating",
            "search-iwara-backup.timer": "inactive",
            "search-iwara-backup.service": "deactivating",
            "search-iwara-web.service": "deactivating",
        },
    )

    system.update_deployment(config, paths)

    backup_idx = events.index("backup_now")
    migrate_idx = events.index("migrate_database")
    assert events.index("systemctl stop search-iwara-sync.service") < backup_idx
    assert events.index("systemctl stop search-iwara-backup.service") < backup_idx
    assert backup_idx < events.index("systemctl stop search-iwara-web.service") < migrate_idx
    assert "systemctl stop search-iwara-sync.timer" not in events
    assert "systemctl stop search-iwara-backup.timer" not in events


@pytest.mark.parametrize(
    ("error_kwarg", "error", "expected_event"),
    [
        ("write_env_error", OSError("env write failed"), "write_env_file"),
        ("write_units_error", OSError("unit write failed"), "write_units"),
        (
            "daemon_reload_error",
            subprocess.CalledProcessError(1, ["systemctl", "daemon-reload"]),
            "systemctl daemon-reload",
        ),
    ],
)
def test_update_deployment_recovers_only_active_timers_on_pre_migration_setup_failure(
    tmp_path,
    paths,
    monkeypatch: pytest.MonkeyPatch,
    error_kwarg: str,
    error: BaseException,
    expected_event: str,
):  # type: ignore[no-untyped-def]
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    db_file = tmp_path / "oreno3d.sqlite3"
    db_file.write_bytes(b"sqlite")
    config = make_config(app_dir=str(app_dir), db_path=str(db_file))
    events = _stub_install_host(
        monkeypatch,
        unit_states={
            "search-iwara-sync.timer": "active",
            "search-iwara-sync.service": "inactive",
            "search-iwara-backup.timer": "inactive",
            "search-iwara-backup.service": "inactive",
            "search-iwara-web.service": "active",
        },
        **{error_kwarg: error},
    )

    with pytest.raises(type(error)):
        system.update_deployment(config, paths)

    fail_idx = events.index(expected_event)
    assert events.index("backup_now") < fail_idx
    assert events.index("systemctl start search-iwara-sync.timer") > fail_idx
    assert "systemctl start search-iwara-backup.timer" not in events
    assert "systemctl stop search-iwara-web.service" not in events
    assert "systemctl restart search-iwara-web.service" not in events
    assert "systemctl start search-iwara-web.service" not in events
    assert "migrate_database" not in events
