from __future__ import annotations

import errno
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
from search_iwara_deploy.config import Paths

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


def test_write_units_preserves_existing_units_on_enospc(paths: Paths, monkeypatch: pytest.MonkeyPatch):
    original_config = make_config(sync_hours=4)
    system.write_units(original_config, paths)
    original_units = {p.name: p.read_text(encoding="utf-8") for p in paths.systemd_dir.iterdir()}
    for unit_path in paths.systemd_dir.iterdir():
        assert unit_path.stat().st_mode & 0o777 == 0o644

    real_fsync = os.fsync
    calls = 0

    def fail_third_fsync(fd: int) -> None:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OSError(errno.ENOSPC, "No space left on device")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_third_fsync)
    updated_config = make_config(sync_hours=12)
    with pytest.raises(OSError) as exc_info:
        system.write_units(updated_config, paths)
    assert exc_info.value.errno == errno.ENOSPC

    # Original unit files are intact and zero temp files remain.
    assert {p.name: p.read_text(encoding="utf-8") for p in paths.systemd_dir.iterdir()} == original_units
    for unit_path in paths.systemd_dir.iterdir():
        assert unit_path.stat().st_mode & 0o777 == 0o644

    # Clean retry succeeds.
    monkeypatch.undo()
    system.write_units(updated_config, paths)
    assert "0/12:00:00" in (paths.systemd_dir / "search-iwara-sync.timer").read_text(encoding="utf-8")
    assert {p.name for p in paths.systemd_dir.iterdir()} == set(original_units)


def test_apply_nginx_preserves_site_and_default_link_on_render_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    paths, default_link = _debian_layout(tmp_path)
    original_site = "# existing nginx config\nserver { listen 80; }\n"
    paths.nginx_site.write_text(original_site, encoding="utf-8")
    paths.nginx_site.chmod(0o644)

    monkeypatch.setattr(shell, "which", lambda name: "/usr/sbin/nginx" if name == "nginx" else None)
    monkeypatch.setattr(shell, "nginx_version_output", lambda: "nginx version: nginx/1.26.0")

    def boom(*args: object, **kwargs: object) -> str:
        raise ValueError("broken nginx template")

    monkeypatch.setattr(system, "render_nginx_config", boom)
    with pytest.raises(ValueError, match="broken nginx template"):
        system.apply_nginx(make_config(server_name="_", tls_mode="http"), paths)

    assert paths.nginx_site.read_text(encoding="utf-8") == original_site
    assert default_link.is_symlink()
    assert sorted(p.name for p in paths.nginx_site.parent.iterdir()) == ["default", "search-iwara.conf"]


def test_apply_nginx_preserves_site_on_enospc_and_retries_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    paths, default_link = _debian_layout(tmp_path)
    original_site = "# existing nginx config\nserver { listen 80; }\n"
    paths.nginx_site.write_text(original_site, encoding="utf-8")
    paths.nginx_site.chmod(0o644)

    ran: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(shell, "which", lambda name: "/usr/sbin/nginx" if name == "nginx" else None)
    monkeypatch.setattr(shell, "nginx_version_output", lambda: "nginx version: nginx/1.26.0")
    monkeypatch.setattr(shell, "run", fake_run)

    def fail_fsync(fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", fail_fsync)
    config = make_config(server_name="_", tls_mode="http", web_port=9123)
    with pytest.raises(OSError) as exc_info:
        system.apply_nginx(config, paths)
    assert exc_info.value.errno == errno.ENOSPC

    assert paths.nginx_site.read_text(encoding="utf-8") == original_site
    assert paths.nginx_site.stat().st_mode & 0o777 == 0o644
    assert default_link.is_symlink()
    assert ran == []
    assert sorted(p.name for p in paths.nginx_site.parent.iterdir()) == ["default", "search-iwara.conf"]

    # Clean retry succeeds and writes 0644 config.
    monkeypatch.undo()
    monkeypatch.setattr(shell, "which", lambda name: "/usr/sbin/nginx" if name == "nginx" else None)
    monkeypatch.setattr(shell, "nginx_version_output", lambda: "nginx version: nginx/1.26.0")
    monkeypatch.setattr(shell, "run", fake_run)
    system.apply_nginx(config, paths)
    assert "9123" in paths.nginx_site.read_text(encoding="utf-8")
    assert paths.nginx_site.stat().st_mode & 0o777 == 0o644
    assert not default_link.exists()
    assert ran == [["nginx", "-t"], ["systemctl", "reload", "nginx"]]
    assert sorted(p.name for p in paths.nginx_site.parent.iterdir()) == ["default", "search-iwara.conf"]


def test_apply_nginx_rolls_back_atomically_when_nginx_test_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    paths, default_link = _debian_layout(tmp_path)
    original_site = "# previous working site\nserver { listen 80; }\n"
    paths.nginx_site.write_text(original_site, encoding="utf-8")
    paths.nginx_site.chmod(0o644)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd == ["nginx", "-t"]:
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(shell, "which", lambda name: "/usr/sbin/nginx" if name == "nginx" else None)
    monkeypatch.setattr(shell, "nginx_version_output", lambda: "nginx version: nginx/1.26.0")
    monkeypatch.setattr(shell, "run", fake_run)

    with pytest.raises(system.DeployError, match="previous config was restored"):
        system.apply_nginx(make_config(server_name="_", tls_mode="http"), paths)

    assert paths.nginx_site.read_text(encoding="utf-8") == original_site
    assert paths.nginx_site.stat().st_mode & 0o777 == 0o644
    assert default_link.is_symlink()
    assert sorted(p.name for p in paths.nginx_site.parent.iterdir()) == ["default", "search-iwara.conf"]


def test_write_units_preserves_existing_symlink_destination(paths: Paths, tmp_path: Path):
    real_dir = tmp_path / "managed-units"
    real_dir.mkdir()
    real_web_unit = real_dir / "search-iwara-web.service"
    real_web_unit.write_text("# old unit\n", encoding="utf-8")
    paths.systemd_dir.mkdir(parents=True, exist_ok=True)
    web_link = paths.systemd_dir / "search-iwara-web.service"
    web_link.symlink_to(real_web_unit)

    system.write_units(make_config(sync_hours=8), paths)

    assert web_link.is_symlink()
    assert web_link.resolve() == real_web_unit.resolve()
    assert "ExecStart=" in real_web_unit.read_text(encoding="utf-8")
    assert real_web_unit.stat().st_mode & 0o777 == 0o644
    assert list(real_dir.iterdir()) == [real_web_unit]


def test_apply_nginx_rollback_succeeds_without_writes_when_disk_is_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    paths, default_link = _debian_layout(tmp_path)
    original_site = "# previous working site\nserver { listen 80; }\n"
    paths.nginx_site.write_text(original_site, encoding="utf-8")
    paths.nginx_site.chmod(0o644)
    assert paths.nginx_enabled is not None
    paths.nginx_enabled.symlink_to(paths.nginx_site)

    real_fsync = os.fsync
    fsync_calls = 0

    def fail_after_candidate_fsync(fd: int) -> None:
        nonlocal fsync_calls
        fsync_calls += 1
        if fsync_calls >= 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        real_fsync(fd)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd == ["nginx", "-t"]:
            # Simulate disk becoming completely full before rollback runs.
            monkeypatch.setattr(
                os,
                "fdopen",
                lambda *args, **kw: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left on device")),
            )
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(os, "fsync", fail_after_candidate_fsync)
    monkeypatch.setattr(shell, "which", lambda name: "/usr/sbin/nginx" if name == "nginx" else None)
    monkeypatch.setattr(shell, "nginx_version_output", lambda: "nginx version: nginx/1.26.0")
    monkeypatch.setattr(shell, "run", fake_run)

    with pytest.raises(system.DeployError, match="previous config was restored") as exc_info:
        system.apply_nginx(make_config(server_name="_", tls_mode="http"), paths)
    assert isinstance(exc_info.value.__cause__, subprocess.CalledProcessError)

    assert fsync_calls == 1
    assert paths.nginx_site.read_text(encoding="utf-8") == original_site
    assert paths.nginx_site.stat().st_mode & 0o777 == 0o644
    assert paths.nginx_enabled.is_symlink()
    assert Path(os.readlink(paths.nginx_enabled)) == paths.nginx_site
    assert default_link.is_symlink()
    assert sorted(p.name for p in paths.nginx_site.parent.iterdir()) == ["default", "search-iwara.conf"]


@pytest.mark.parametrize("use_copy", [False, True])
def test_apply_nginx_rollback_restores_default_link_even_if_site_rollback_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_copy: bool
):
    paths, default_link = _debian_layout(tmp_path)
    assert paths.nginx_enabled is not None
    previous_link = Path("../sites-available/default")
    paths.nginx_enabled.symlink_to(previous_link)
    if use_copy:

        def refuse_link(*args: object, **kwargs: object) -> None:
            raise OSError(errno.EOPNOTSUPP, "hard links unavailable")

        monkeypatch.setattr(os, "link", refuse_link)
    original_site = "# previous working site\nserver { listen 80; }\n"
    paths.nginx_site.write_text(original_site, encoding="utf-8")
    paths.nginx_site.chmod(0o644)

    real_replace = os.replace
    fail_next_site_replace = False

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        if fail_next_site_replace and Path(dst) == paths.nginx_site:
            raise OSError(errno.EIO, "simulated rollback replace error")
        real_replace(src, dst)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal fail_next_site_replace
        if cmd == ["nginx", "-t"]:
            fail_next_site_replace = True
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(os, "replace", flaky_replace)
    monkeypatch.setattr(shell, "which", lambda name: "/usr/sbin/nginx" if name == "nginx" else None)
    monkeypatch.setattr(shell, "nginx_version_output", lambda: "nginx version: nginx/1.26.0")
    monkeypatch.setattr(shell, "run", fake_run)

    with pytest.raises(system.DeployError, match="rollback encountered errors") as exc_info:
        system.apply_nginx(make_config(server_name="_", tls_mode="http"), paths)
    assert isinstance(exc_info.value.__cause__, subprocess.CalledProcessError)

    # Recover both links independently, and keep the old site for manual recovery.
    assert default_link.is_symlink()
    assert paths.nginx_enabled.readlink() == previous_link
    [backup] = paths.nginx_site.parent.glob(".search-iwara.*.tmp")
    assert str(backup) in str(exc_info.value)
    assert backup.read_text(encoding="utf-8") == original_site


def test_apply_nginx_first_install_rejection_leaves_no_dangling_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    paths, default_link = _debian_layout(tmp_path)
    assert paths.nginx_enabled is not None
    assert not paths.nginx_site.exists()
    assert not paths.nginx_enabled.exists()

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd == ["nginx", "-t"]:
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(shell, "which", lambda name: "/usr/sbin/nginx" if name == "nginx" else None)
    monkeypatch.setattr(shell, "nginx_version_output", lambda: "nginx version: nginx/1.26.0")
    monkeypatch.setattr(shell, "run", fake_run)

    with pytest.raises(system.DeployError, match="previous config was restored"):
        system.apply_nginx(make_config(server_name="_", tls_mode="http"), paths)

    assert not paths.nginx_site.exists()
    assert not paths.nginx_enabled.exists()
    assert not paths.nginx_enabled.is_symlink()
    assert default_link.is_symlink()
    assert sorted(p.name for p in paths.nginx_site.parent.iterdir()) == ["default"]
    assert sorted(p.name for p in paths.nginx_enabled.parent.iterdir()) == ["default"]


def test_apply_nginx_restores_existing_enabled_link_on_validation_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    paths, default_link = _debian_layout(tmp_path)
    original_site = "# previous working site\nserver { listen 80; }\n"
    paths.nginx_site.write_text(original_site, encoding="utf-8")
    custom_target = paths.nginx_site.parent / "custom-site.conf"
    custom_target.write_text("# custom\n", encoding="utf-8")
    assert paths.nginx_enabled is not None
    paths.nginx_enabled.symlink_to(custom_target)

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd == ["nginx", "-t"]:
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(shell, "which", lambda name: "/usr/sbin/nginx" if name == "nginx" else None)
    monkeypatch.setattr(shell, "nginx_version_output", lambda: "nginx version: nginx/1.26.0")
    monkeypatch.setattr(shell, "run", fake_run)

    with pytest.raises(system.DeployError, match="previous config was restored"):
        system.apply_nginx(make_config(server_name="_", tls_mode="http"), paths)

    assert paths.nginx_site.read_text(encoding="utf-8") == original_site
    assert paths.nginx_enabled.is_symlink()
    assert Path(os.readlink(paths.nginx_enabled)) == custom_target
    assert default_link.is_symlink()


def test_apply_nginx_rolls_back_site_and_default_on_enabled_link_setup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    paths, default_link = _debian_layout(tmp_path)
    original_site = "# previous working site\nserver { listen 80; }\n"
    paths.nginx_site.write_text(original_site, encoding="utf-8")
    assert paths.nginx_enabled is not None

    real_symlink_to = Path.symlink_to

    def fail_enabled_symlink(self: Path, target: Path, target_is_directory: bool = False) -> None:
        if self.parent == paths.nginx_enabled.parent and self.name != "default":  # type: ignore[union-attr]
            raise OSError(errno.ENOSPC, "No space left on device")
        real_symlink_to(self, target, target_is_directory=target_is_directory)

    monkeypatch.setattr(Path, "symlink_to", fail_enabled_symlink)
    monkeypatch.setattr(shell, "which", lambda name: "/usr/sbin/nginx" if name == "nginx" else None)
    monkeypatch.setattr(shell, "nginx_version_output", lambda: "nginx version: nginx/1.26.0")

    with pytest.raises(OSError) as exc_info:
        system.apply_nginx(make_config(server_name="_", tls_mode="http"), paths)
    assert exc_info.value.errno == errno.ENOSPC

    assert paths.nginx_site.read_text(encoding="utf-8") == original_site
    assert not paths.nginx_enabled.exists()
    assert not paths.nginx_enabled.is_symlink()
    assert default_link.is_symlink()
    assert sorted(p.name for p in paths.nginx_site.parent.iterdir()) == ["default", "search-iwara.conf"]


def test_apply_nginx_refuses_to_delete_unrelated_regular_enabled_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    paths, default_link = _debian_layout(tmp_path)
    original_site = "# existing site\n"
    paths.nginx_site.write_text(original_site, encoding="utf-8")
    assert paths.nginx_enabled is not None
    unrelated = "# operator-owned regular file\nserver { listen 8080; }\n"
    paths.nginx_enabled.write_text(unrelated, encoding="utf-8")

    monkeypatch.setattr(shell, "which", lambda name: "/usr/sbin/nginx" if name == "nginx" else None)
    monkeypatch.setattr(shell, "nginx_version_output", lambda: "nginx version: nginx/1.26.0")

    with pytest.raises(system.DeployError, match="not a symlink"):
        system.apply_nginx(make_config(server_name="_", tls_mode="http"), paths)

    assert paths.nginx_enabled.is_file()
    assert not paths.nginx_enabled.is_symlink()
    assert paths.nginx_enabled.read_text(encoding="utf-8") == unrelated
    assert paths.nginx_site.read_text(encoding="utf-8") == original_site
    assert default_link.is_symlink()


def test_apply_nginx_preserves_symlinked_nginx_site_on_apply_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    paths, default_link = _debian_layout(tmp_path)
    managed_dir = tmp_path / "managed-nginx"
    managed_dir.mkdir()
    real_site = managed_dir / "site.conf"
    original_site = "# operator symlinked site\nserver { listen 80; }\n"
    real_site.write_text(original_site, encoding="utf-8")
    real_site.chmod(0o644)
    paths.nginx_site.symlink_to(real_site)

    should_fail = True

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd == ["nginx", "-t"] and should_fail:
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(shell, "which", lambda name: "/usr/sbin/nginx" if name == "nginx" else None)
    monkeypatch.setattr(shell, "nginx_version_output", lambda: "nginx version: nginx/1.26.0")
    monkeypatch.setattr(shell, "run", fake_run)

    # Rejection restores target and keeps symlink intact.
    with pytest.raises(system.DeployError, match="previous config was restored"):
        system.apply_nginx(make_config(server_name="_", tls_mode="http", web_port=9444), paths)
    assert paths.nginx_site.is_symlink()
    assert paths.nginx_site.resolve() == real_site.resolve()
    assert real_site.read_text(encoding="utf-8") == original_site
    assert default_link.is_symlink()
    assert list(managed_dir.iterdir()) == [real_site]

    # Successful apply updates target and keeps symlink intact.
    should_fail = False
    system.apply_nginx(make_config(server_name="_", tls_mode="http", web_port=9444), paths)
    assert paths.nginx_site.is_symlink()
    assert paths.nginx_site.resolve() == real_site.resolve()
    assert "9444" in real_site.read_text(encoding="utf-8")
    assert real_site.stat().st_mode & 0o777 == 0o644
    assert list(managed_dir.iterdir()) == [real_site]


def test_rollback_copy_preserves_zero_permissions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def refuse_link(*args: object, **kwargs: object) -> None:
        raise OSError(errno.EOPNOTSUPP, "hard links unavailable")

    site = tmp_path / "old-site"
    site.write_text("original", encoding="utf-8")
    site.chmod(0)
    monkeypatch.setattr(os, "link", refuse_link)
    # Simulate the installer being able to read the restricted file even on non-root runners.
    monkeypatch.setattr(Path, "read_text", lambda self, **kwargs: "original")
    backup = system._prepare_rollback_file(site)
    assert backup.stat().st_mode & 0o777 == 0


def test_nginx_cleanup_failures_preserve_the_publication_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    paths, _ = _debian_layout(tmp_path)
    paths.nginx_site.write_text("original", encoding="utf-8")
    removed: list[Path] = []

    def fail_publication(*args: object) -> None:
        raise OSError(errno.EIO, "publication failed")

    def fail_removal(path: Path, **kwargs: object) -> None:
        removed.append(path)
        raise OSError(errno.EPERM, "cannot unlink")

    monkeypatch.setattr(os, "replace", fail_publication)
    monkeypatch.setattr(Path, "unlink", fail_removal)
    monkeypatch.setattr(shell, "which", lambda name: "/usr/sbin/nginx")
    monkeypatch.setattr(shell, "nginx_version_output", lambda: "nginx version: nginx/1.26.0")
    with pytest.raises(system.DeployError, match="publication failed") as exc:
        system.apply_nginx(make_config(server_name="_", tls_mode="http"), paths)
    assert isinstance(exc.value.__cause__, OSError)
    assert len(removed) == 2
    assert all(str(path) in str(exc.value) for path in removed)
    assert paths.nginx_site.read_text(encoding="utf-8") == "original"


def test_symlink_cleanup_error_preserves_replacement_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    enabled = tmp_path / "site"
    enabled.symlink_to("old")

    def fail_publication(*args: object) -> None:
        raise OSError(errno.EIO, "publication failed")

    def fail_removal(path: Path, **kwargs: object) -> None:
        raise OSError(errno.EPERM, "unlink failed")

    monkeypatch.setattr(os, "replace", fail_publication)
    monkeypatch.setattr(Path, "unlink", fail_removal)
    with pytest.raises(OSError, match="publication failed") as exc:
        system._replace_symlink(enabled, Path("new"))
    assert enabled.readlink() == Path("old")
    assert any("unlink failed" in note for note in exc.value.__notes__)


@pytest.mark.parametrize(("cleanup_fails", "broken_pipe"), [(False, False), (True, False), (True, True)])
def test_managed_default_stays_enabled_and_validated_site_reloads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cleanup_fails: bool,
    broken_pipe: bool,
):
    paths, default = _debian_layout(tmp_path)
    paths.nginx_enabled = default
    paths.nginx_site = default.readlink()
    calls: list[list[str]] = []

    def run(cmd: list[str], **kwargs: object) -> None:
        assert default.is_symlink()
        assert default.readlink() == paths.nginx_site
        calls.append(cmd)

    def fail_removal(path: Path, **kwargs: object) -> None:
        assert path.name.endswith(".tmp")
        raise OSError(errno.EPERM, "unlink failed")

    def reject_warning(*args: object, **kwargs: object) -> None:
        assert calls[-1] == ["systemctl", "reload", "nginx"]
        raise BrokenPipeError

    if cleanup_fails:
        monkeypatch.setattr(Path, "unlink", fail_removal)
    if broken_pipe:
        monkeypatch.setattr(system, "print", reject_warning, raising=False)
    monkeypatch.setattr(shell, "which", lambda name: "/usr/sbin/nginx")
    monkeypatch.setattr(shell, "nginx_version_output", lambda: "nginx version: nginx/1.26.0")
    monkeypatch.setattr(shell, "run", run)
    system.apply_nginx(make_config(server_name="_", tls_mode="http"), paths)
    assert calls == [["nginx", "-t"], ["systemctl", "reload", "nginx"]]
    assert ("unlink failed" in capsys.readouterr().err) == (cleanup_fails and not broken_pipe)
