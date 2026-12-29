from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest
from search_iwara_deploy import cli
from search_iwara_deploy import config as cfg
from search_iwara_deploy.config import Paths

from tests.deploy.conftest import make_config


def parse(*argv: str):  # type: ignore[no-untyped-def]
    return cli.build_parser().parse_args(list(argv))


def test_install_args_force_loopback_in_nginx_mode(paths: Paths):
    config = cli.config_from_install_args(
        parse("install", "--non-interactive", "--app-dir", "/opt/search-iwara", "--web-host", "0.0.0.0",
              "--sync-hours", "3"),
        paths,
    )  # fmt: skip
    assert config.deploy_mode == "nginx"
    assert config.web_host == "127.0.0.1"
    assert config.sync_hours == 3
    assert config.metrics_token == ""  # nginx denies remote /metrics; no token needed

    config = cli.config_from_install_args(
        parse("install", "--non-interactive", "--app-dir", "/opt/search-iwara", "--web-host", "0.0.0.0",
              "--skip-nginx"),
        paths,
    )  # fmt: skip
    assert config.deploy_mode == "public"
    assert config.web_host == "0.0.0.0"
    assert len(config.metrics_token) >= 32  # public bind -> /metrics protected by a bearer token
    assert cfg.validate_config(config) == []


def test_install_args_explicit_token_and_api_docs(paths: Paths):
    config = cli.config_from_install_args(
        parse("install", "--app-dir", "/opt/x", "--skip-nginx", "--web-host", "0.0.0.0",
              "--metrics-token", "my-own-token-1234567", "--api-docs"),
        paths,
    )  # fmt: skip
    assert config.metrics_token == "my-own-token-1234567"
    assert config.api_docs_enabled is True


def test_render_command_writes_all_files(tmp_path: Path, paths: Paths):
    cfg.write_env_file(paths.env_file, make_config())
    out = tmp_path / "out"
    cli.main(
        ["render", "--env-file", str(paths.env_file), "--systemd-dir", str(paths.systemd_dir),
         "--nginx-site", str(paths.nginx_site), "--output", str(out)]
    )  # fmt: skip
    names = {path.name for path in out.iterdir()}
    assert {"search-iwara.env", "search-iwara-web.service", "search-iwara.nginx.conf"} <= names


def test_render_to_directory_preserves_existing_bundle_on_render_failure(
    tmp_path: Path, paths: Paths, monkeypatch: pytest.MonkeyPatch
):
    out = tmp_path / "out"
    original_config = make_config(web_port=9000, metrics_token="original-secret-token-0123456789")
    cli.render_to_directory(original_config, paths, out)
    original_files = {p.name: p.read_text(encoding="utf-8") for p in out.iterdir()}

    assert (out / "search-iwara.env").stat().st_mode & 0o777 == 0o600
    assert (out / "search-iwara-web.service").stat().st_mode & 0o777 == 0o644
    assert (out / "search-iwara.nginx.conf").stat().st_mode & 0o777 == 0o644

    def boom(*args: object, **kwargs: object) -> dict[str, str]:
        raise ValueError("simulated template render error")

    monkeypatch.setattr(cli, "render_units", boom)
    updated_config = make_config(web_port=9111, metrics_token="updated-secret-token-9876543210")
    with pytest.raises(ValueError, match="simulated template render error"):
        cli.render_to_directory(updated_config, paths, out)

    assert {p.name: p.read_text(encoding="utf-8") for p in out.iterdir()} == original_files

    monkeypatch.undo()
    cli.render_to_directory(updated_config, paths, out)
    assert "SEARCH_IWARA_PORT=9111" in (out / "search-iwara.env").read_text(encoding="utf-8")
    assert "9111" in (out / "search-iwara.nginx.conf").read_text(encoding="utf-8")
    assert {p.name for p in out.iterdir()} == set(original_files)


def test_render_to_directory_preserves_existing_bundle_on_enospc(
    tmp_path: Path, paths: Paths, monkeypatch: pytest.MonkeyPatch
):
    out = tmp_path / "out"
    original_config = make_config(web_port=9000, metrics_token="original-secret-token-0123456789")
    cli.render_to_directory(original_config, paths, out)
    original_files = {p.name: p.read_text(encoding="utf-8") for p in out.iterdir()}

    real_fsync = os.fsync
    calls = 0

    def fail_third_fsync(fd: int) -> None:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OSError(errno.ENOSPC, "No space left on device")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_third_fsync)
    updated_config = make_config(web_port=9222, metrics_token="updated-secret-token-9876543210")
    with pytest.raises(OSError) as exc_info:
        cli.render_to_directory(updated_config, paths, out)
    assert exc_info.value.errno == errno.ENOSPC

    # Every pre-existing file is intact and zero staged temp files remain.
    assert {p.name: p.read_text(encoding="utf-8") for p in out.iterdir()} == original_files
    assert (out / "search-iwara.env").stat().st_mode & 0o777 == 0o600
    assert (out / "search-iwara-web.service").stat().st_mode & 0o777 == 0o644
    assert (out / "search-iwara.nginx.conf").stat().st_mode & 0o777 == 0o644

    # Clean retry succeeds.
    monkeypatch.undo()
    cli.render_to_directory(updated_config, paths, out)
    assert "SEARCH_IWARA_PORT=9222" in (out / "search-iwara.env").read_text(encoding="utf-8")
    assert {p.name for p in out.iterdir()} == set(original_files)


def test_render_to_directory_preserves_existing_symlink_destinations(tmp_path: Path, paths: Paths):
    out = tmp_path / "out"
    out.mkdir()
    managed = tmp_path / "managed"
    managed.mkdir()
    env_target = managed / "env.conf"
    nginx_target = managed / "site.conf"
    env_target.write_text("# old env\n", encoding="utf-8")
    nginx_target.write_text("# old nginx\n", encoding="utf-8")
    (out / "search-iwara.env").symlink_to(env_target)
    (out / "search-iwara.nginx.conf").symlink_to(nginx_target)

    config = make_config(web_port=9333, metrics_token="symlink-export-token-0123456789")
    cli.render_to_directory(config, paths, out)

    assert (out / "search-iwara.env").is_symlink()
    assert (out / "search-iwara.nginx.conf").is_symlink()
    assert "SEARCH_IWARA_PORT=9333" in env_target.read_text(encoding="utf-8")
    assert "9333" in nginx_target.read_text(encoding="utf-8")
    assert env_target.stat().st_mode & 0o777 == 0o600
    assert nginx_target.stat().st_mode & 0o777 == 0o644
    assert sorted(p.name for p in managed.iterdir()) == ["env.conf", "site.conf"]


def test_menu_lists_every_action():
    assert list(cli.MENU) == [str(i) for i in range(1, 9)]


def test_manage_entry_point_runs_standalone(tmp_path: Path, paths: Paths):
    import subprocess
    import sys

    cfg.write_env_file(paths.env_file, make_config())
    script = Path(__file__).resolve().parents[2] / "deploy" / "linux" / "manage.py"
    result = subprocess.run(
        [
            sys.executable,
            str(script),
            "render",
            "--env-file",
            str(paths.env_file),
            "--output",
            str(tmp_path / "o"),
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd="/",
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "o" / "search-iwara-web.service").exists()


def test_skip_backup_flag_parsed_and_forwarded(paths: Paths, monkeypatch):  # type: ignore[no-untyped-def]
    assert parse("update").skip_backup is False
    assert parse("update", "--skip-backup").skip_backup is True
    assert parse("install").skip_backup is False
    assert parse("install", "--skip-backup").skip_backup is True

    cfg.write_env_file(paths.env_file, make_config())
    calls: list[bool] = []
    monkeypatch.setattr(cli, "require_root", lambda: None)
    monkeypatch.setattr(
        cli.system,
        "update_deployment",
        lambda _cfg, _paths, *, skip_backup=False: calls.append(skip_backup),
    )

    cli.main(["update", "--env-file", str(paths.env_file)])
    cli.main(["update", "--skip-backup", "--env-file", str(paths.env_file)])
    assert calls == [False, True]
