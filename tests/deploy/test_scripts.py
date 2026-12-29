from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_DIR = REPO_ROOT / "deploy" / "linux"
SCRIPTS = sorted(
    [*DEPLOY_DIR.glob("*.sh"), *(REPO_ROOT / "deploy" / "docker").glob("*.sh")], key=lambda path: path.name
)


@pytest.mark.parametrize("path", SCRIPTS, ids=lambda path: path.name)
def test_shell_scripts_parse_and_avoid_unsafe_patterns(path: Path):
    subprocess.run(["bash", "-n", str(path)], check=True)
    text = path.read_text(encoding="utf-8")
    assert "eval " not in text
    assert "uv run search-iwara" not in text


def test_all_expected_scripts_exist():
    names = {path.name for path in SCRIPTS}
    assert {
        "install.sh",
        "run-web.sh",
        "run-sync-latest.sh",
        "run-backup.sh",
        "run-alert.sh",
        "common.sh",
    } <= names
    assert {"sync-loop.sh", "backup-loop.sh"} <= names


def test_install_script_pins_uv_version():
    text = (DEPLOY_DIR / "install.sh").read_text(encoding="utf-8")
    assert re.search(r'UV_VERSION="\$\{UV_VERSION:-\d+\.\d+\.\d+\}"', text)
    assert "https://astral.sh/uv/${UV_VERSION}/install.sh" in text
    assert not re.search(r"\|\s*(ba)?sh\b", text)  # download to a file first, never pipe to a shell


def test_dockerfile_pins_base_images_by_digest():
    text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    images = re.findall(r"^FROM\s+(\S+)", text, flags=re.MULTILINE)
    assert len(images) == 3
    for image in images:
        # literal tag@digest so Dependabot can bump both
        assert re.fullmatch(r"[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}", image), image


def test_sync_loop_runs_immediately_and_exits_on_sigterm(tmp_path: Path):
    import os
    import signal
    import time

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "synced"
    fake_cli = bin_dir / "search-iwara"
    fake_cli.write_text(
        f'#!/bin/sh\nif [ "$1" = "--version" ]; then echo 0.3.0; exit 0; fi\ntouch {marker}\nexit 0\n',
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "SYNC_INTERVAL_SECONDS": "300",
        "SYNC_JITTER_SECONDS": "0",
        "SYNC_DRIFT_MARKER": str(tmp_path / "drift"),
    }
    proc = subprocess.Popen(["sh", str(REPO_ROOT / "deploy" / "docker" / "sync-loop.sh")], env=env)
    try:
        for _ in range(40):
            if marker.exists():
                break
            time.sleep(0.05)
        assert marker.exists(), "sync-loop did not run initial sync immediately"
        time.sleep(0.1)
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        code = proc.wait(timeout=3.0)
        assert code == 0
        assert time.monotonic() - t0 < 1.5
    finally:
        if proc.poll() is None:
            proc.kill()


def test_run_alert_rejects_unsafe_file_webhook(tmp_path: Path):
    import os

    env = {
        **os.environ,
        "APP_DIR": str(REPO_ROOT),
        "SEARCH_IWARA_ALERT_WEBHOOK": "file:///etc/passwd",
    }
    res = subprocess.run(
        ["bash", str(DEPLOY_DIR / "run-alert.sh"), "search-iwara-sync.service"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1
    assert "refusing unsafe webhook URL" in res.stdout


def test_run_alert_rejects_metadata_ip_and_http_redirect(tmp_path: Path):
    import http.server
    import os
    import threading

    for bad_url in ("https://169.254.169.254/latest/meta-data/", "https://user:pw@example.com/hook"):
        res = subprocess.run(
            ["bash", str(DEPLOY_DIR / "run-alert.sh"), "search-iwara-sync.service"],
            env={**os.environ, "APP_DIR": str(REPO_ROOT), "SEARCH_IWARA_ALERT_WEBHOOK": bad_url},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 1
        assert "refusing unsafe webhook URL" in res.stdout

    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest")
            self.end_headers()

        def log_message(self, fmt: str, *args: object) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _RedirectHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        res = subprocess.run(
            ["bash", str(DEPLOY_DIR / "run-alert.sh"), "search-iwara-sync.service"],
            env={
                **os.environ,
                "APP_DIR": str(REPO_ROOT),
                "SEARCH_IWARA_ALERT_WEBHOOK": f"http://127.0.0.1:{srv.server_port}/hook",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 1
        assert "refusing webhook redirect" in res.stdout
    finally:
        srv.shutdown()
        srv.server_close()


def test_sync_loop_forwards_sigterm_to_running_child(tmp_path: Path):
    import os
    import signal
    import time

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ready = tmp_path / "child_ready"
    term_flag = tmp_path / "child_got_term"
    fake_cli = bin_dir / "search-iwara"
    fake_cli.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo 0.2.2; exit 0; fi\n'
        "sleep 30 &\n"
        "sleeper=$!\n"
        'trap \'kill "$sleeper"; wait "$sleeper"; touch "$TERM_FLAG"; exit 143\' TERM INT\n'
        'touch "$READY_FLAG"\n'
        'wait "$sleeper"\n',
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)
    proc = subprocess.Popen(
        ["sh", str(REPO_ROOT / "deploy" / "docker" / "sync-loop.sh")],
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "SYNC_DRIFT_MARKER": str(tmp_path / ".drift"),
            "SYNC_INITIAL_DELAY_SECONDS": "0",
            "READY_FLAG": str(ready),
            "TERM_FLAG": str(term_flag),
        },
    )
    try:
        # A child PID may still be the --version probe or a shell that has not installed its trap.
        deadline = time.monotonic() + 5
        while not ready.exists() and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists(), "sync child did not install its signal handler"
        proc.send_signal(signal.SIGTERM)
        code = proc.wait(timeout=3)
        assert code == 0
        assert term_flag.exists()
    finally:
        if proc.poll() is None:
            proc.kill()


@pytest.mark.parametrize(
    "path",
    sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml"), key=lambda item: item.name),
    ids=lambda item: item.name,
)
def test_github_workflows_pin_actions_by_commit_sha(path: Path):
    text = path.read_text(encoding="utf-8")
    uses = re.findall(r"^\s*-?\s*uses:\s*([^\s#]+)", text, flags=re.MULTILINE)
    assert uses, f"{path.name} has no action steps"
    for ref in uses:
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref), f"{path.name}: unpinned action {ref}"


def test_release_script_prepare_and_notes(tmp_path: Path):
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location("release_script", REPO_ROOT / "scripts" / "release.py")
    assert spec is not None
    assert spec.loader is not None
    rel = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = rel
    spec.loader.exec_module(rel)

    (tmp_path / "search_iwara").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "search-iwara"\nversion = "0.2.2"\n',
        encoding="utf-8",
    )
    (tmp_path / "search_iwara" / "__init__.py").write_text(
        '__version__ = "0.2.2"\n',
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [Unreleased]\n\n### Added\n- Facet sidebar.\n\n## [0.2.2] - 2026-10-01\n\n### Fixed\n- Nginx.\n",
        encoding="utf-8",
    )

    with pytest.raises(rel.ReleaseError, match="version mismatch"):
        rel.build_notes(tmp_path, raw_version="v0.3.0", repo="owner/repo")

    assert (
        rel.main(["--repo-root", str(tmp_path), "prepare", "0.3.0", "--date", "2026-11-25", "--no-lock"]) == 0
    )
    assert rel.read_versions(tmp_path) == ("0.3.0", "0.3.0")

    notes_file = tmp_path / "notes.md"
    assert (
        rel.main(
            [
                "--repo-root",
                str(tmp_path),
                "notes",
                "v0.3.0",
                "--repo",
                "BeautifulRem/iwara-search",
                "--output",
                str(notes_file),
            ]
        )
        == 0
    )
    notes = notes_file.read_text(encoding="utf-8")
    assert "### Added\n- Facet sidebar." in notes
    assert "ghcr.io/beautifulrem/iwara-search:0.3.0" in notes
    assert "## [0.2.2]" not in notes

    with pytest.raises(rel.ReleaseError, match="already contains"):
        rel.prepare_release(tmp_path, raw_version="0.3.0", release_date="2026-11-25", run_lock=False)


def test_run_sync_latest_script_refuses_to_migrate_old_schema_offline(tmp_path: Path):
    import hashlib
    import os
    import sqlite3
    import sys

    from search_iwara.storage import SCHEMA_VERSION, connect, migrate

    db_file = tmp_path / "oreno3d.sqlite3"
    conn = connect(db_file)
    try:
        migrate(conn)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION - 1}")
        conn.commit()
    finally:
        conn.close()
    before_sha256 = hashlib.sha256(db_file.read_bytes()).hexdigest()

    fake_app_dir = tmp_path / "app"
    fake_venv_bin = fake_app_dir / ".venv" / "bin"
    fake_venv_bin.mkdir(parents=True)
    wrapper = fake_venv_bin / "search-iwara"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" -m search_iwara "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    env = {
        **os.environ,
        "APP_DIR": str(fake_app_dir),
        "PYTHONPATH": str(REPO_ROOT),
        "SEARCH_IWARA_DB": str(db_file),
        "SEARCH_IWARA_STABLE_PAGES": "1",
    }
    res = subprocess.run(
        ["bash", str(DEPLOY_DIR / "run-sync-latest.sh")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 1, res.stdout + res.stderr
    assert "--no-migrate" in res.stderr
    assert hashlib.sha256(db_file.read_bytes()).hexdigest() == before_sha256
    verify = sqlite3.connect(db_file)
    try:
        assert verify.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION - 1
    finally:
        verify.close()


def _load_smoke_dist_module():
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location(
        "smoke_dist_script", REPO_ROOT / "scripts" / "smoke_dist.py"
    )
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_smoke_dist_verify_installed_package_location(tmp_path: Path):
    smoke = _load_smoke_dist_module()
    venv_dir = tmp_path / "venv"
    repo_dir = tmp_path / "repo"
    site_pkg = venv_dir / "lib" / "python3.13" / "site-packages" / "search_iwara" / "__init__.py"
    site_pkg.parent.mkdir(parents=True)
    site_pkg.write_text("", encoding="utf-8")

    smoke.verify_installed_package_location(site_pkg, venv_dir=venv_dir, repo_root=repo_dir)

    repo_pkg = repo_dir / "search_iwara" / "__init__.py"
    repo_pkg.parent.mkdir(parents=True)
    repo_pkg.write_text("", encoding="utf-8")
    with pytest.raises(smoke.SmokeError, match="outside temporary venv"):
        smoke.verify_installed_package_location(repo_pkg, venv_dir=venv_dir, repo_root=repo_dir)

    non_site = venv_dir / "search_iwara" / "__init__.py"
    non_site.parent.mkdir(parents=True)
    non_site.write_text("", encoding="utf-8")
    with pytest.raises(smoke.SmokeError, match="site-packages"):
        smoke.verify_installed_package_location(non_site, venv_dir=venv_dir, repo_root=repo_dir)


def test_smoke_dist_http_probes_pass_and_fail():
    import threading
    import urllib.parse
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    smoke = _load_smoke_dist_module()

    responses: dict[str, tuple[int, str, bytes]] = {
        "/readyz": (200, "application/json", b'{"status":"ok","schema":1}'),
        "/?lang=zh-Hans": (
            200,
            "text/html; charset=utf-8",
            '<html lang="zh-Hans">跳到主要内容 搜索视频 角色</html>'.encode(),
        ),
        "/?lang=ja": (
            200,
            "text/html; charset=utf-8",
            '<html lang="ja">メインコンテンツへスキップ 動画を検索 キャラ</html>'.encode(),
        ),
        "/?lang=en": (
            200,
            "text/html; charset=utf-8",
            b'<html lang="en">Skip to main content Search videos Characters</html>',
        ),
        "/static/app.js": (200, "text/javascript", b"console.log('ok');"),
        "/static/style.css": (200, "text/css", b"body{}"),
        "/static/theme-init.js": (200, "text/javascript", b"(() => {})();"),
        "/static/favicon.svg": (200, "image/svg+xml", b"<svg></svg>"),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            key = f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
            status, ctype, body = responses.get(key, (404, "text/plain", b"not found"))
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    try:
        assert smoke.main(["--base-url", base_url, "--startup-timeout", "5"]) == 0

        # Missing localized marker (e.g., empty locale catalog falling back to zh-Hans) must fail.
        responses["/?lang=ja"] = (
            200,
            "text/html; charset=utf-8",
            '<html lang="ja">跳到主要内容</html>'.encode(),
        )
        with pytest.raises(smoke.SmokeError, match="missing localized marker"):
            smoke.probe_http_endpoints(base_url, startup_timeout=2.0)

        # Untranslated key fallback must fail.
        responses["/?lang=ja"] = (
            200,
            "text/html; charset=utf-8",
            '<html lang="ja">メインコンテンツへスキップ 動画を検索 キャラ a11y.skip</html>'.encode(),
        )
        with pytest.raises(smoke.SmokeError, match="untranslated key"):
            smoke.probe_http_endpoints(base_url, startup_timeout=2.0)

        # Restore ja and break static asset.
        responses["/?lang=ja"] = (
            200,
            "text/html; charset=utf-8",
            '<html lang="ja">メインコンテンツへスキップ 動画を検索 キャラ</html>'.encode(),
        )
        responses["/static/style.css"] = (404, "text/plain", b"missing")
        with pytest.raises(smoke.SmokeError, match="HTTP 404"):
            smoke.probe_http_endpoints(base_url, startup_timeout=2.0)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_smoke_runtime_ignores_inherited_database_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import os
    from unittest.mock import patch

    from search_iwara import config

    smoke = _load_smoke_dist_module()
    for key in ("DB_PATH", "search_iwara_db", "Search_Iwara_Db_Path", "search_iwara_backup_dir"):
        monkeypatch.setenv(key, str(tmp_path / "outside"))
    root = tmp_path / "smoke"
    runtime = smoke._build_runtime_env(root / "venv", home_dir=root / "home", xdg_data_dir=root / "data")
    # Reproduce the installed package layout, where there is no checkout-local data directory.
    monkeypatch.setattr(config, "PROJECT_ROOT", root / "venv" / "site-packages")
    with patch.dict(os.environ, runtime, clear=True):
        settings = config.Settings(_env_file=None)
        assert settings.db_path.is_relative_to(root)
        assert settings.resolved_backup_dir.is_relative_to(root)


def test_smoke_reads_entire_backup(tmp_path: Path):
    import gzip

    smoke = _load_smoke_dist_module()
    path = tmp_path / "snapshot.sqlite3.gz"
    data = gzip.compress(smoke.SQLITE_MAGIC + bytes(128 * 1024))
    path.write_bytes(data)
    smoke._verify_backup(path)
    path.write_bytes(data[:-4])
    with pytest.raises(smoke.SmokeError, match="cannot decompress"):
        smoke._verify_backup(path)


def test_smoke_rejects_server_that_exited_before_sigterm(tmp_path: Path):
    from unittest.mock import Mock

    smoke = _load_smoke_dist_module()
    process = Mock(returncode=0)
    process.poll.return_value = 0
    with pytest.raises(smoke.SmokeError, match="exited before SIGTERM"):
        smoke._stop_server(process, log_path=tmp_path / "server.log", label="server")
    process.send_signal.assert_not_called()


def test_smoke_install_ignores_destination_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import os

    smoke = _load_smoke_dist_module()
    keys = (
        "PIP_TARGET",
        "PIP_PREFIX",
        "PIP_ROOT",
        "PIP_USER",
        "PIP_PYTHON",
        "UV_TARGET",
        "UV_PREFIX",
        "UV_SYSTEM_PYTHON",
        "UV_CONFIG_FILE",
        "PYTHONHOME",
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "UV_PROJECT_ENVIRONMENT",
    )
    for key in keys:
        monkeypatch.setenv(key, str(tmp_path / "outside"))
    monkeypatch.setenv("PIP_CONFIG_FILE", str(tmp_path / "pip.conf"))
    monkeypatch.setenv("PIP_INDEX_URL", "https://example.invalid/simple")
    env = smoke._build_install_env()
    assert not set(keys).intersection(env)
    assert env["PIP_CONFIG_FILE"] == os.devnull
    assert env["UV_NO_CONFIG"] == "1"
    assert env["PIP_INDEX_URL"] == "https://example.invalid/simple"
