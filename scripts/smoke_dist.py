#!/usr/bin/env python3
"""Clean-artifact and container smoke tests for Search Iwara.

Verifies either:
1. One or more built Python distributions (``.whl`` / ``.tar.gz``) installed into an
   isolated temporary virtual environment outside the repository checkout, including
   ``site-packages`` import resolution, offline ``db migrate`` / ``db backup --compress``,
   ``search-iwara serve`` HTTP probes, ``SIGTERM`` clean exit, and relaunch.
2. A running server or container via ``--base-url`` (``/readyz``, localized ``/`` pages
   for every supported language, and packaged ``/static/`` assets).

Uses only the Python standard library so CI and release jobs need no extra dependencies.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Final

SQLITE_MAGIC: Final = b"SQLite format 3\x00"
DEFAULT_STARTUP_TIMEOUT: Final = 30.0
DEFAULT_REQUEST_TIMEOUT: Final = 10.0
SHUTDOWN_TIMEOUT: Final = 15.0


@dataclass(frozen=True, slots=True)
class LocaleProbe:
    code: str
    html_lang: str
    expected_markers: tuple[str, ...]
    forbidden_markers: tuple[str, ...] = ("a11y.skip", "header.search_label", "nav.characters")


@dataclass(frozen=True, slots=True)
class StaticProbe:
    path: str
    content_type_substring: str


# Mirrors search_iwara.i18n.LANGUAGES (zh-Hans, ja, en) and key strings rendered in base.html.
LOCALE_PROBES: Final[tuple[LocaleProbe, ...]] = (
    LocaleProbe(
        code="zh-Hans",
        html_lang="zh-Hans",
        expected_markers=("跳到主要内容", "搜索视频", "角色"),
    ),
    LocaleProbe(
        code="ja",
        html_lang="ja",
        expected_markers=("メインコンテンツへスキップ", "動画を検索", "キャラ"),
    ),
    LocaleProbe(
        code="en",
        html_lang="en",
        expected_markers=("Skip to main content", "Search videos", "Characters"),
    ),
)

STATIC_PROBES: Final[tuple[StaticProbe, ...]] = (
    StaticProbe("/static/app.js", "javascript"),
    StaticProbe("/static/style.css", "text/css"),
    StaticProbe("/static/theme-init.js", "javascript"),
    StaticProbe("/static/favicon.svg", "svg"),
)


class SmokeError(RuntimeError):
    """Raised when a clean-artifact or HTTP smoke check fails."""


def _log(message: str) -> None:
    sys.stdout.write(f"[smoke] {message}\n")
    sys.stdout.flush()


def _validate_base_url(base_url: str) -> str:
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise SmokeError(f"invalid --base-url '{base_url}': expected http(s)://host[:port]")
    return base_url.rstrip("/")


def _http_get(url: str, *, timeout: float) -> tuple[int, str, bytes]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise SmokeError(f"refusing non-HTTP URL: {url}")
    # Bypass host proxy env vars so loopback probes never hit external proxies.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, method="GET")  # noqa: S310
    try:
        with opener.open(request, timeout=timeout) as response:
            status = int(response.status)
            content_type = str(response.headers.get("Content-Type", ""))
            body = response.read()
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        raise SmokeError(f"probe {url} failed with HTTP {code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SmokeError(f"probe {url} failed: {exc}") from exc
    return status, content_type, body


def _check_readyz(base_url: str, *, timeout: float) -> None:
    url = f"{base_url}/readyz"
    status, _content_type, body = _http_get(url, timeout=timeout)
    if status != 200:
        raise SmokeError(f"probe {url} returned HTTP {status}, expected 200")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SmokeError(f"probe {url} returned invalid JSON: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        raise SmokeError(f"probe {url} returned unexpected payload: {payload!r}")
    schema = payload.get("schema")
    if not isinstance(schema, int) or isinstance(schema, bool) or schema < 1:
        raise SmokeError(f"probe {url} returned invalid schema version: {payload!r}")


def wait_for_readyz(
    base_url: str,
    *,
    startup_timeout: float,
    request_timeout: float,
    process: subprocess.Popen[str] | None = None,
) -> None:
    deadline = time.monotonic() + startup_timeout
    last_error: str = "no response received"
    while True:
        if process is not None:
            exit_code = process.poll()
            if exit_code is not None:
                raise SmokeError(f"server exited prematurely with code {exit_code} before /readyz succeeded")
        try:
            _check_readyz(base_url, timeout=min(request_timeout, 2.0))
            _log(f"OK GET {base_url}/readyz")
            return
        except SmokeError as exc:
            last_error = str(exc)
        if time.monotonic() >= deadline:
            raise SmokeError(
                f"timed out after {startup_timeout:.1f}s waiting for {base_url}/readyz ({last_error})"
            )
        time.sleep(0.25)


def probe_http_endpoints(
    base_url: str,
    *,
    startup_timeout: float = DEFAULT_STARTUP_TIMEOUT,
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
    process: subprocess.Popen[str] | None = None,
) -> None:
    normalized = _validate_base_url(base_url)
    wait_for_readyz(
        normalized,
        startup_timeout=startup_timeout,
        request_timeout=request_timeout,
        process=process,
    )

    for locale in LOCALE_PROBES:
        url = f"{normalized}/?lang={urllib.parse.quote(locale.code, safe='')}"
        status, content_type, body = _http_get(url, timeout=request_timeout)
        if status != 200:
            raise SmokeError(f"probe {url} returned HTTP {status}, expected 200")
        if "text/html" not in content_type.lower():
            raise SmokeError(f"probe {url} returned Content-Type '{content_type}', expected text/html")
        html = body.decode("utf-8", errors="replace")
        lang_marker = f'<html lang="{locale.html_lang}"'
        if lang_marker not in html:
            raise SmokeError(f"probe {url} missing expected lang attribute {lang_marker!r}")
        for marker in locale.expected_markers:
            if marker not in html:
                raise SmokeError(
                    f"probe {url} missing localized marker {marker!r} for locale '{locale.code}'"
                )
        for forbidden in locale.forbidden_markers:
            if forbidden in html:
                raise SmokeError(
                    f"probe {url} rendered untranslated key {forbidden!r} for locale '{locale.code}'"
                )
        _log(f"OK GET {url} (locale={locale.code})")

    for asset in STATIC_PROBES:
        url = f"{normalized}{asset.path}"
        status, content_type, body = _http_get(url, timeout=request_timeout)
        if status != 200:
            raise SmokeError(f"probe {url} returned HTTP {status}, expected 200")
        if asset.content_type_substring not in content_type.lower():
            raise SmokeError(
                f"probe {url} returned Content-Type '{content_type}', "
                f"expected substring '{asset.content_type_substring}'"
            )
        if not body:
            raise SmokeError(f"probe {url} returned empty body")
        _log(f"OK GET {url} ({len(body)} bytes)")


def _venv_bin_dir(venv_dir: Path) -> Path:
    scripts_dir = venv_dir / "Scripts"
    if scripts_dir.is_dir():
        return scripts_dir
    return venv_dir / "bin"


def _venv_executable(venv_dir: Path, name: str) -> Path:
    bin_dir = _venv_bin_dir(venv_dir)
    candidate = bin_dir / name
    if candidate.exists():
        return candidate
    exe_candidate = bin_dir / f"{name}.exe"
    if exe_candidate.exists():
        return exe_candidate
    raise SmokeError(f"expected executable '{name}' not found in {bin_dir}")


def _build_runtime_env(venv_dir: Path, *, home_dir: Path, xdg_data_dir: Path) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        # Settings also accepts unprefixed DB_PATH and case-insensitive aliases.
        if key.upper() in {"PATH", "SYSTEMROOT", "LANG", "LC_ALL", "TMPDIR", "TMP", "TEMP"}
    }
    env["HOME"] = str(home_dir)
    env["XDG_DATA_HOME"] = str(xdg_data_dir)
    env["PYTHONUNBUFFERED"] = "1"
    if not sys.platform.startswith("linux"):
        # Other platforms need not honor XDG_DATA_HOME.
        env["SEARCH_IWARA_DB"] = str(xdg_data_dir / "search-iwara" / "oreno3d.sqlite3")
    bin_dir = str(_venv_bin_dir(venv_dir))
    existing_path = env.get("PATH", "")
    env["PATH"] = f"{bin_dir}{os.pathsep}{existing_path}" if existing_path else bin_dir
    return env


def _build_install_env() -> dict[str, str]:
    # Keep index, proxy and certificate settings. A caller's pip/uv install
    # destination must never redirect files outside the disposable venv.
    overrides = {
        "PYTHONHOME",
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "PIP_PREFIX",
        "PIP_PYTHON",
        "PIP_ROOT",
        "PIP_TARGET",
        "PIP_USER",
        "PIP_CONFIG_FILE",
        "UV_CONFIG_FILE",
        "UV_FROZEN",
        "UV_NO_CONFIG",
        "UV_PREFIX",
        "UV_PROJECT_ENVIRONMENT",
        "UV_SYSTEM_PYTHON",
        "UV_TARGET",
    }
    env = {key: value for key, value in os.environ.items() if key.upper() not in overrides}
    env.update(PIP_CONFIG_FILE=os.devnull, UV_NO_CONFIG="1")
    return env


def _run_checked(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    context: str,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(  # noqa: S603
        cmd,
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        details = "\n".join(part for part in (result.stdout.strip(), result.stderr.strip()) if part)
        raise SmokeError(f"{context} failed (exit {result.returncode}):\n{details}")
    return result


def _create_venv_and_install(
    artifact: Path,
    *,
    venv_dir: Path,
    work_dir: Path,
    python_exe: str,
) -> tuple[Path, Path]:
    install_env = _build_install_env()
    uv_bin = shutil.which("uv")
    if uv_bin is not None:
        _run_checked(
            [uv_bin, "venv", "--python", python_exe, str(venv_dir)],
            cwd=work_dir,
            env=install_env,
            context=f"create venv for {artifact.name}",
        )
        venv_python = _venv_executable(venv_dir, "python")
        _run_checked(
            [uv_bin, "pip", "install", "--python", str(venv_python), str(artifact)],
            cwd=work_dir,
            env=install_env,
            context=f"install {artifact.name}",
        )
    else:
        _run_checked(
            [python_exe, "-m", "venv", str(venv_dir)],
            cwd=work_dir,
            env=install_env,
            context=f"create venv for {artifact.name}",
        )
        venv_python = _venv_executable(venv_dir, "python")
        _run_checked(
            [str(venv_python), "-m", "pip", "install", "--no-input", str(artifact)],
            cwd=work_dir,
            env=install_env,
            context=f"install {artifact.name}",
        )
    entry_point = _venv_executable(venv_dir, "search-iwara")
    return venv_python, entry_point


def verify_installed_package_location(
    package_file: Path,
    *,
    venv_dir: Path,
    repo_root: Path | None = None,
) -> None:
    resolved_pkg = package_file.resolve()
    resolved_venv = venv_dir.resolve()
    if not resolved_pkg.is_relative_to(resolved_venv):
        raise SmokeError(
            f"search_iwara.__file__ ({resolved_pkg}) is outside temporary venv ({resolved_venv})"
        )
    if "site-packages" not in resolved_pkg.parts:
        raise SmokeError(f"search_iwara.__file__ ({resolved_pkg}) is not inside a site-packages directory")
    if repo_root is not None and resolved_pkg.is_relative_to(repo_root.resolve()):
        raise SmokeError(
            f"search_iwara.__file__ ({resolved_pkg}) resolved inside repository checkout ({repo_root})"
        )


def _check_import_location(
    venv_python: Path,
    *,
    venv_dir: Path,
    work_dir: Path,
    env: dict[str, str],
    repo_root: Path,
) -> None:
    result = _run_checked(
        [
            str(venv_python),
            "-c",
            "import pathlib, search_iwara; print(pathlib.Path(search_iwara.__file__).resolve())",
        ],
        cwd=work_dir,
        env=env,
        context="import search_iwara",
    )
    imported_path = Path(result.stdout.strip().splitlines()[-1])
    verify_installed_package_location(imported_path, venv_dir=venv_dir, repo_root=repo_root)
    _log(f"OK import search_iwara -> {imported_path}")


def _check_offline_db_commands(
    entry_point: Path,
    *,
    work_dir: Path,
    tmp_root: Path,
    xdg_data_dir: Path,
    env: dict[str, str],
) -> None:
    _run_checked([str(entry_point), "--version"], cwd=work_dir, env=env, context="search-iwara --version")
    _run_checked(
        [str(entry_point), "db", "migrate"],
        cwd=work_dir,
        env=env,
        context="search-iwara db migrate",
    )
    if sys.platform.startswith("linux"):
        expected_db = xdg_data_dir / "search-iwara" / "oreno3d.sqlite3"
        if not expected_db.is_file():
            raise SmokeError(f"db migrate did not create expected database at {expected_db}")
    _log("OK search-iwara db migrate")

    backup_result = _run_checked(
        [str(entry_point), "db", "backup", "--compress"],
        cwd=work_dir,
        env=env,
        context="search-iwara db backup --compress",
    )
    output_lines = [line.strip() for line in backup_result.stdout.splitlines() if line.strip()]
    if not output_lines:
        raise SmokeError("search-iwara db backup --compress did not print a backup path")
    backup_path = Path(output_lines[-1]).resolve()
    if not backup_path.is_file() or not backup_path.name.endswith(".sqlite3.gz"):
        raise SmokeError(f"unexpected backup artifact path: {backup_path}")
    if not backup_path.is_relative_to(tmp_root.resolve()):
        raise SmokeError(f"backup written outside isolated temp root: {backup_path}")
    _verify_backup(backup_path)
    _log(f"OK search-iwara db backup --compress -> {backup_path.name}")


def _verify_backup(backup_path: Path) -> None:
    try:
        with gzip.open(backup_path, "rb") as handle:
            if handle.read(len(SQLITE_MAGIC)) != SQLITE_MAGIC:
                raise SmokeError(f"compressed backup {backup_path} has an invalid SQLite header")
            # Read to EOF so gzip verifies the checksum and length, even for large snapshots.
            while handle.read(64 * 1024):
                pass
    except (OSError, EOFError, zlib.error) as exc:
        raise SmokeError(f"cannot decompress backup {backup_path}: {exc}") from exc


def _allocate_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _stop_server(process: subprocess.Popen[str], *, log_path: Path, label: str) -> None:
    if process.poll() is not None:
        raise SmokeError(f"{label} exited before SIGTERM (exit {process.returncode})")
    process.send_signal(signal.SIGTERM)
    try:
        exit_code = process.wait(timeout=SHUTDOWN_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        process.wait(timeout=5.0)
        raise SmokeError(f"{label} did not exit within {SHUTDOWN_TIMEOUT:.0f}s of SIGTERM") from exc

    clean_codes = {0, -int(signal.SIGTERM)}
    if exit_code not in clean_codes:
        raise SmokeError(f"{label} exited with unexpected code {exit_code} after SIGTERM")
    if exit_code == -int(signal.SIGTERM):
        logs = log_path.read_text(encoding="utf-8", errors="replace")
        if "Application shutdown complete." not in logs:
            raise SmokeError(f"{label} terminated by SIGTERM without completing application shutdown")
    _log(f"OK {label} stopped cleanly on SIGTERM (exit {exit_code})")


def _run_server_cycle(
    entry_point: Path,
    *,
    port: int,
    work_dir: Path,
    log_path: Path,
    env: dict[str, str],
    startup_timeout: float,
    request_timeout: float,
    label: str,
) -> None:
    base_url = f"http://127.0.0.1:{port}"
    with log_path.open("w", encoding="utf-8") as log_file:
        process = subprocess.Popen(  # noqa: S603
            [str(entry_point), "serve", "--host", "127.0.0.1", "--port", str(port)],
            cwd=work_dir,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            probe_http_endpoints(
                base_url,
                startup_timeout=startup_timeout,
                request_timeout=request_timeout,
                process=process,
            )
            _stop_server(process, log_path=log_path, label=label)
        except BaseException:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5.0)
            log_file.flush()
            logs = log_path.read_text(encoding="utf-8", errors="replace").strip()
            if logs:
                sys.stderr.write(f"--- {label} logs ---\n{logs}\n--- end {label} logs ---\n")
            raise


def smoke_distribution(
    artifact_path: Path,
    *,
    python_exe: str = sys.executable,
    startup_timeout: float = DEFAULT_STARTUP_TIMEOUT,
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> None:
    artifact = artifact_path.resolve()
    if not artifact.is_file():
        raise SmokeError(f"distribution artifact not found: {artifact}")
    if not (artifact.name.endswith(".whl") or artifact.name.endswith(".tar.gz")):
        raise SmokeError(f"unsupported distribution format '{artifact.name}': expected .whl or .tar.gz")

    repo_root = Path(__file__).resolve().parents[1]
    _log(f"=== Verifying distribution: {artifact.name} ===")

    with tempfile.TemporaryDirectory(prefix="search-iwara-smoke-") as raw_tmp:
        tmp_root = Path(raw_tmp).resolve()
        venv_dir = tmp_root / "venv"
        home_dir = tmp_root / "home"
        xdg_data_dir = tmp_root / "xdg-data"
        work_dir = tmp_root / "work"
        for directory in (home_dir, xdg_data_dir, work_dir):
            directory.mkdir(parents=True, exist_ok=True)

        venv_python, entry_point = _create_venv_and_install(
            artifact,
            venv_dir=venv_dir,
            work_dir=work_dir,
            python_exe=python_exe,
        )
        runtime_env = _build_runtime_env(venv_dir, home_dir=home_dir, xdg_data_dir=xdg_data_dir)

        _check_import_location(
            venv_python,
            venv_dir=venv_dir,
            work_dir=work_dir,
            env=runtime_env,
            repo_root=repo_root,
        )
        _check_offline_db_commands(
            entry_point,
            work_dir=work_dir,
            tmp_root=tmp_root,
            xdg_data_dir=xdg_data_dir,
            env=runtime_env,
        )

        port = _allocate_loopback_port()
        _run_server_cycle(
            entry_point,
            port=port,
            work_dir=work_dir,
            log_path=tmp_root / "serve-first.log",
            env=runtime_env,
            startup_timeout=startup_timeout,
            request_timeout=request_timeout,
            label=f"{artifact.name} initial launch",
        )
        _run_server_cycle(
            entry_point,
            port=port,
            work_dir=work_dir,
            log_path=tmp_root / "serve-relaunch.log",
            env=runtime_env,
            startup_timeout=startup_timeout,
            request_timeout=request_timeout,
            label=f"{artifact.name} relaunch",
        )
    _log(f"PASSED distribution smoke check: {artifact.name}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run clean-artifact or live container smoke checks for Search Iwara."
    )
    parser.add_argument(
        "artifacts",
        nargs="*",
        type=Path,
        help="Built .whl and/or .tar.gz distribution archives to install and verify.",
    )
    parser.add_argument(
        "--base-url",
        help="Probe an already-running server/container at this base URL (e.g. http://127.0.0.1:8000).",
    )
    parser.add_argument(
        "--python",
        default=sys.executable,
        help="Python interpreter used to create temporary virtual environments (default: current Python).",
    )
    parser.add_argument(
        "--startup-timeout",
        type=float,
        default=DEFAULT_STARTUP_TIMEOUT,
        help=f"Seconds to wait for /readyz on startup (default: {DEFAULT_STARTUP_TIMEOUT:.0f}).",
    )
    parser.add_argument(
        "--request-timeout",
        type=float,
        default=DEFAULT_REQUEST_TIMEOUT,
        help=f"Per-request HTTP timeout in seconds (default: {DEFAULT_REQUEST_TIMEOUT:.0f}).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if bool(args.base_url) == bool(args.artifacts):
        parser.error("provide either --base-url or one or more distribution archive paths (not both)")

    try:
        if args.base_url:
            _log(f"=== Probing running server: {args.base_url} ===")
            probe_http_endpoints(
                args.base_url,
                startup_timeout=args.startup_timeout,
                request_timeout=args.request_timeout,
            )
            _log(f"PASSED HTTP smoke check: {args.base_url}")
            return 0

        for artifact in args.artifacts:
            smoke_distribution(
                artifact,
                python_exe=args.python,
                startup_timeout=args.startup_timeout,
                request_timeout=args.request_timeout,
            )
        return 0
    except SmokeError as exc:
        sys.stderr.write(f"smoke check failed: {exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
