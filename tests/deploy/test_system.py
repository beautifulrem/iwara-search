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
    [backup] = paths.nginx_site.parent.glob(".search-iwara.conf.*.tmp")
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
