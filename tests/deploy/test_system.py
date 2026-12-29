from __future__ import annotations

import errno
import os
import subprocess
from pathlib import Path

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
