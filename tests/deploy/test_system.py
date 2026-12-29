from __future__ import annotations

import grp
import os
import pwd
import socket
import stat
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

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


def test_backup_supports_installed_cli_before_compress_flag(monkeypatch: pytest.MonkeyPatch):
    config = make_config()

    def fake_run(
        cmd: list[str], *, env: dict[str, str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        assert cmd == [
            config.venv_bin,
            "db",
            "backup",
            "--dest",
            config.backup_dir,
            "--keep",
            str(config.backup_keep),
        ]
        assert env["SEARCH_IWARA_BACKUP_COMPRESS"] == "1"
        assert env["SEARCH_IWARA_DB"] == config.db_path
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(shell, "run", fake_run)
    assert system.backup_now(config) == 0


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
    fail_event: str | None = None,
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
    monkeypatch.setattr(system, "sync_venv", lambda _cfg: events.append("sync_venv"))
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
        if events[-1] == fail_event:
            raise subprocess.CalledProcessError(1, cmd)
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
        if fail_event == "migrate_database":
            raise system.DeployError("migration failed")

    monkeypatch.setattr(shell, "run", fake_run)
    monkeypatch.setattr(system, "backup_now", fake_backup)
    monkeypatch.setattr(system, "migrate_database", fake_migrate)
    return events


def test_update_deployment_serializes_backup_and_keeps_web_serving_during_snapshot(
    tmp_path, paths, monkeypatch: pytest.MonkeyPatch
):  # type: ignore[no-untyped-def]
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / ".git").mkdir()
    (app_dir / ".venv/bin").mkdir(parents=True)
    (app_dir / ".venv/bin/search-iwara").touch()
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
    pull_idx = events.index(f"git -C {app_dir} pull --ff-only")
    assert backup_idx < pull_idx < events.index("sync_venv") < write_env_idx
    assert backup_idx < write_env_idx < write_units_idx < daemon_reload_idx < stop_web < migrate_idx
    assert migrate_idx < restart_web


def test_update_deployment_aborts_on_nonzero_backup_and_restores_active_timers(
    tmp_path, paths, monkeypatch: pytest.MonkeyPatch
):  # type: ignore[no-untyped-def]
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / ".git").mkdir()
    (app_dir / ".venv/bin").mkdir(parents=True)
    (app_dir / ".venv/bin/search-iwara").touch()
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
    assert "sync_venv" not in events
    assert not any(event.startswith("git ") for event in events)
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


def test_apply_install_existing_database_without_previous_install(
    tmp_path, paths, monkeypatch: pytest.MonkeyPatch
):  # type: ignore[no-untyped-def]
    db_file = tmp_path / "import.sqlite3"
    db_file.touch()
    config = make_config(app_dir=str(tmp_path), db_path=str(db_file))
    events = _stub_install_host(monkeypatch, unit_states={})

    system.apply_install(config, paths)

    assert events.index("sync_venv") < events.index("backup_now") < events.index("migrate_database")
    assert events.count("backup_now") == 1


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


@pytest.mark.parametrize("failure", [FileNotFoundError(), PermissionError()])
def test_missing_backup_executable_aborts_before_changing_release(
    tmp_path, paths, monkeypatch: pytest.MonkeyPatch, failure: OSError
):  # type: ignore[no-untyped-def]
    db = tmp_path / "catalogue.sqlite3"
    db.touch()
    config = make_config(app_dir=str(tmp_path), db_path=str(db))
    events = _stub_install_host(
        monkeypatch,
        unit_states={"search-iwara-sync.timer": "active", "search-iwara-web.service": "active"},
        backup_error=failure,
    )
    with pytest.raises(system.DeployError, match="verified backup") as exc:
        system.update_deployment(config, paths)
    assert config.venv_bin in str(exc.value)
    assert "--skip-backup" in str(exc.value)
    assert events == [
        "systemctl stop search-iwara-sync.timer",
        "backup_now",
        "systemctl start search-iwara-sync.timer",
    ]


@pytest.mark.parametrize(
    "fail_event",
    [
        "systemctl stop search-iwara-web.service",
        "migrate_database",
        "systemctl enable search-iwara-web.service search-iwara-sync.timer search-iwara-backup.timer",
        "systemctl restart search-iwara-web.service",
        "systemctl restart search-iwara-sync.timer search-iwara-backup.timer",
    ],
)
def test_timer_recovery_around_migration(tmp_path, paths, monkeypatch: pytest.MonkeyPatch, fail_event: str):  # type: ignore[no-untyped-def]
    db = tmp_path / "catalogue.sqlite3"
    db.touch()
    config = make_config(app_dir=str(tmp_path), db_path=str(db))
    events = _stub_install_host(
        monkeypatch,
        unit_states={
            "search-iwara-sync.timer": "inactive",
            "search-iwara-backup.timer": "active",
            "search-iwara-web.service": "active",
        },
        fail_event=fail_event,
    )
    migrating = fail_event == "migrate_database"
    with pytest.raises(system.DeployError if migrating else subprocess.CalledProcessError):
        system.update_deployment(config, paths)
    assert fail_event in events
    assert "systemctl start search-iwara-sync.timer" not in events
    if migrating:
        assert events[-1] == "migrate_database"
    else:
        assert events[-1] == "systemctl start search-iwara-backup.timer"


def _patch_prepare_env(monkeypatch: pytest.MonkeyPatch) -> tuple[list[int], list[int]]:
    uid = os.getuid()
    gid = os.getgid()
    monkeypatch.setattr(pwd, "getpwnam", lambda _user: SimpleNamespace(pw_uid=uid))
    monkeypatch.setattr(grp, "getgrnam", lambda _group: SimpleNamespace(gr_gid=gid))

    fchown_inodes: list[int] = []
    fchmod_inodes: list[int] = []
    real_fchown = os.fchown
    real_fchmod = os.fchmod

    def spy_fchown(fd: int, target_uid: int, target_gid: int) -> None:
        fchown_inodes.append(os.fstat(fd).st_ino)
        real_fchown(fd, target_uid, target_gid)

    def spy_fchmod(fd: int, mode: int) -> None:
        fchmod_inodes.append(os.fstat(fd).st_ino)
        real_fchmod(fd, mode)

    def forbid_chown(*args: object, **kwargs: object) -> None:
        raise AssertionError(f"path-based os.chown must not be called: {args!r} {kwargs!r}")

    monkeypatch.setattr(os, "fchown", spy_fchown)
    monkeypatch.setattr(os, "fchmod", spy_fchmod)
    monkeypatch.setattr(os, "chown", forbid_chown)
    return fchown_inodes, fchmod_inodes


def _override_fstat(
    monkeypatch: pytest.MonkeyPatch,
    overrides_by_ino: dict[int, tuple[int | None, int | None]],
) -> None:
    """Deterministically override (st_uid, st_mode) returned by ``os.fstat`` for specific inodes."""
    real_fstat = os.fstat

    def fake_fstat(fd: int) -> os.stat_result:
        st = real_fstat(fd)
        override = overrides_by_ino.get(st.st_ino)
        if override is None:
            return st
        uid_override, mode_override = override
        values = list(st)
        if mode_override is not None:
            values[stat.ST_MODE] = stat.S_IFMT(st.st_mode) | mode_override
        if uid_override is not None:
            values[stat.ST_UID] = uid_override
        return os.stat_result(values)

    monkeypatch.setattr(os, "fstat", fake_fstat)


def test_prepare_directories_creates_and_chowns_real_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fchown_inodes, _ = _patch_prepare_env(monkeypatch)
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    data_dir = tmp_path / "data"
    backup_dir = data_dir / "backups"
    db_path = data_dir / "oreno3d.sqlite3"
    cfg = make_config(app_dir=str(app_dir), db_path=str(db_path), backup_dir=str(backup_dir))

    # Fresh install: directories do not exist yet, DB/WAL/SHM are absent.
    system.prepare_directories(cfg)
    assert data_dir.is_dir()
    assert backup_dir.is_dir()
    assert stat.S_IMODE(data_dir.stat().st_mode) == 0o750
    assert stat.S_IMODE(backup_dir.stat().st_mode) == 0o750
    assert set(fchown_inodes) == {data_dir.stat().st_ino, backup_dir.stat().st_ino}

    # Existing DB + WAL + backup file, missing SHM, and a non-regular entry (subdir) in backup_dir.
    fchown_inodes.clear()
    wal_path = Path(f"{db_path}-wal")
    backup_file = backup_dir / "snap.sqlite3.gz"
    subdir = backup_dir / "subdir"
    db_path.write_bytes(b"db")
    wal_path.write_bytes(b"wal")
    backup_file.write_bytes(b"bak")
    subdir.mkdir()

    system.prepare_directories(cfg)
    assert set(fchown_inodes) == {
        data_dir.stat().st_ino,
        backup_dir.stat().st_ino,
        db_path.stat().st_ino,
        wal_path.stat().st_ino,
        backup_file.stat().st_ino,
    }
    assert subdir.stat().st_ino not in fchown_inodes


def test_prepare_directories_rejects_symlinked_backup_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fchown_inodes, fchmod_inodes = _patch_prepare_env(monkeypatch)
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(mode=0o700)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    backup_dir = data_dir / "backups"
    backup_dir.symlink_to(outside_dir)
    cfg = make_config(
        app_dir=str(app_dir),
        db_path=str(data_dir / "oreno3d.sqlite3"),
        backup_dir=str(backup_dir),
    )

    with pytest.raises(system.DeployError, match="symlink"):
        system.prepare_directories(cfg)

    outside_ino = outside_dir.stat().st_ino
    assert stat.S_IMODE(outside_dir.stat().st_mode) == 0o700
    assert outside_ino not in fchown_inodes
    assert outside_ino not in fchmod_inodes


def test_prepare_directories_rejects_symlinked_wal_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fchown_inodes, _ = _patch_prepare_env(monkeypatch)
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    outside_file = tmp_path / "outside-canary"
    outside_file.write_text("canary", encoding="utf-8")
    data_dir = tmp_path / "data"
    backup_dir = data_dir / "backups"
    data_dir.mkdir()
    backup_dir.mkdir()
    (data_dir / "oreno3d.sqlite3-wal").symlink_to(outside_file)
    cfg = make_config(
        app_dir=str(app_dir),
        db_path=str(data_dir / "oreno3d.sqlite3"),
        backup_dir=str(backup_dir),
    )

    with pytest.raises(system.DeployError, match="symlink"):
        system.prepare_directories(cfg)

    assert outside_file.stat().st_ino not in fchown_inodes


def test_prepare_directories_rejects_symlink_inside_backup_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fchown_inodes, _ = _patch_prepare_env(monkeypatch)
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    outside_file = tmp_path / "outside-canary"
    outside_file.write_text("canary", encoding="utf-8")
    data_dir = tmp_path / "data"
    backup_dir = data_dir / "backups"
    data_dir.mkdir()
    backup_dir.mkdir()
    (backup_dir / "canary-link").symlink_to(outside_file)
    cfg = make_config(
        app_dir=str(app_dir),
        db_path=str(data_dir / "oreno3d.sqlite3"),
        backup_dir=str(backup_dir),
    )

    with pytest.raises(system.DeployError, match="symlink"):
        system.prepare_directories(cfg)

    assert outside_file.stat().st_ino not in fchown_inodes


@pytest.mark.parametrize(
    ("parent_uid", "parent_mode", "link_uid", "match"),
    [
        (1000, 0o755, 1000, "untrusted parent"),
        (0, 0o755, 1000, "non-root-owned symlinked ancestor"),
        (0, 0o775, 0, "untrusted parent"),
    ],
)
def test_prepare_directories_rejects_untrusted_symlinked_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    parent_uid: int,
    parent_mode: int,
    link_uid: int,
    match: str,
) -> None:
    fchown_inodes, fchmod_inodes = _patch_prepare_env(monkeypatch)
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(mode=0o700)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    nested_link = data_dir / "nested"
    nested_link.symlink_to(outside_dir)

    link_ino = nested_link.lstat().st_ino
    _override_fstat(
        monkeypatch,
        {
            data_dir.stat().st_ino: (parent_uid, parent_mode),
            link_ino: (link_uid, None),
        },
    )

    backup_dir = nested_link / "backups"
    cfg = make_config(
        app_dir=str(app_dir),
        db_path=str(data_dir / "oreno3d.sqlite3"),
        backup_dir=str(backup_dir),
    )

    with pytest.raises(system.DeployError, match=match):
        system.prepare_directories(cfg)

    assert stat.S_IMODE(outside_dir.stat().st_mode) == 0o700
    assert not (outside_dir / "backups").exists()
    assert outside_dir.stat().st_ino not in fchown_inodes
    assert outside_dir.stat().st_ino not in fchmod_inodes


def test_prepare_directories_fails_closed_when_o_path_unavailable_or_dotdot_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_prepare_env(monkeypatch)
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(mode=0o700)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    nested_link = data_dir / "nested"
    nested_link.symlink_to(Path("..") / "outside")

    _override_fstat(
        monkeypatch,
        {
            data_dir.stat().st_ino: (0, 0o755),
            nested_link.lstat().st_ino: (0, None),
        },
    )
    cfg = make_config(
        app_dir=str(app_dir),
        db_path=str(data_dir / "oreno3d.sqlite3"),
        backup_dir=str(nested_link / "backups"),
    )

    with pytest.raises(system.DeployError, match="unsafe symlink target"):
        system.prepare_directories(cfg)

    monkeypatch.setattr(os, "O_PATH", 0, raising=False)
    with pytest.raises(system.DeployError, match="cannot safely traverse"):
        system.prepare_directories(cfg)


def test_prepare_directories_traverses_trusted_root_symlinked_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fchown_inodes, _ = _patch_prepare_env(monkeypatch)
    real_open = os.open

    def assert_nofollow_open(
        path: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        if path != "/":
            assert flags & os.O_NOFOLLOW, f"os.open({path!r}) must always set O_NOFOLLOW"
        return real_open(path, flags, mode, dir_fd=dir_fd)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", assert_nofollow_open)

    app_dir = tmp_path / "app"
    app_dir.mkdir()
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    mount_link = data_dir / "mount"
    mount_link.symlink_to(real_parent)

    _override_fstat(
        monkeypatch,
        {
            data_dir.stat().st_ino: (0, 0o755),
            mount_link.lstat().st_ino: (0, None),
        },
    )

    cfg = make_config(
        app_dir=str(app_dir),
        db_path=str(data_dir / "oreno3d.sqlite3"),
        backup_dir=str(mount_link / "backups"),
    )
    with monkeypatch.context() as mp:
        mp.setattr(
            os,
            "lstat",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError(f"name-based os.lstat must not be called: {args!r} {kwargs!r}")
            ),
        )
        system.prepare_directories(cfg)
    created = real_parent / "backups"
    assert created.is_dir()
    assert stat.S_IMODE(created.stat().st_mode) == 0o750
    assert created.stat().st_ino in fchown_inodes


def test_prepare_directories_skips_non_regular_and_hard_linked_backup_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fchown_inodes, _ = _patch_prepare_env(monkeypatch)
    # Use a short temporary directory so AF_UNIX socket paths stay well below sun_path limits.
    with tempfile.TemporaryDirectory(prefix="si-") as short_tmp:
        root = Path(short_tmp)
        app_dir = root / "app"
        app_dir.mkdir()
        data_dir = root / "d"
        backup_dir = data_dir / "b"
        data_dir.mkdir()
        backup_dir.mkdir()

        regular_backup = backup_dir / "snap.sqlite3.gz"
        regular_backup.write_bytes(b"ok")
        subdir = backup_dir / "sub"
        subdir.mkdir()
        fifo_path = backup_dir / "pipe.fifo"
        os.mkfifo(fifo_path)
        sock_path = backup_dir / "a.sock"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(sock_path))
        finally:
            sock.close()
        outside_file = root / "outside"
        outside_file.write_text("canary", encoding="utf-8")
        os.link(outside_file, backup_dir / "hardlink.bak")

        cfg = make_config(
            app_dir=str(app_dir),
            db_path=str(data_dir / "oreno3d.sqlite3"),
            backup_dir=str(backup_dir),
        )
        system.prepare_directories(cfg)

        assert set(fchown_inodes) == {
            data_dir.stat().st_ino,
            backup_dir.stat().st_ino,
            regular_backup.stat().st_ino,
        }
        assert subdir.stat().st_ino not in fchown_inodes
        assert fifo_path.stat().st_ino not in fchown_inodes
        assert outside_file.stat().st_ino not in fchown_inodes


@pytest.mark.parametrize("kind", ["socket", "fifo", "dir", "hardlink"])
def test_prepare_directories_rejects_non_regular_and_hard_linked_db_entries(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    fchown_inodes, _ = _patch_prepare_env(monkeypatch)
    with tempfile.TemporaryDirectory(prefix="si-") as short_tmp:
        root = Path(short_tmp)
        app_dir = root / "app"
        app_dir.mkdir()
        data_dir = root / "d"
        backup_dir = data_dir / "b"
        data_dir.mkdir()
        backup_dir.mkdir()
        wal_path = data_dir / "oreno3d.sqlite3-wal"
        outside_file = root / "outside"
        outside_file.write_text("canary", encoding="utf-8")

        if kind == "socket":
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.bind(str(wal_path))
            finally:
                sock.close()
            expected_match = "non-regular"
        elif kind == "fifo":
            os.mkfifo(wal_path)
            expected_match = "non-regular"
        elif kind == "dir":
            wal_path.mkdir()
            expected_match = "non-regular"
        else:
            os.link(outside_file, wal_path)
            expected_match = "hard-linked"

        cfg = make_config(
            app_dir=str(app_dir),
            db_path=str(data_dir / "oreno3d.sqlite3"),
            backup_dir=str(backup_dir),
        )
        with pytest.raises(system.DeployError, match=expected_match):
            system.prepare_directories(cfg)
        assert outside_file.stat().st_ino not in fchown_inodes


def test_prepare_directories_closes_fds_on_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_prepare_env(monkeypatch)
    open_fds: set[int] = set()
    real_open = os.open
    real_close = os.close

    def track_open(path: object, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        fd = real_open(path, flags, mode, dir_fd=dir_fd)  # type: ignore[arg-type]
        open_fds.add(fd)
        return fd

    def track_close(fd: int) -> None:
        open_fds.discard(fd)
        real_close(fd)

    monkeypatch.setattr(os, "open", track_open)
    monkeypatch.setattr(os, "close", track_close)

    app_dir = tmp_path / "app"
    app_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(mode=0o700)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    backup_dir = data_dir / "backups"
    backup_dir.symlink_to(outside_dir)
    cfg = make_config(
        app_dir=str(app_dir),
        db_path=str(data_dir / "oreno3d.sqlite3"),
        backup_dir=str(backup_dir),
    )

    with pytest.raises(system.DeployError):
        system.prepare_directories(cfg)
    assert open_fds == set()
