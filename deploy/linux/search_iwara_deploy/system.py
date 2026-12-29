"""Apply a ``DeployConfig`` to the host: accounts, directories, venv, units, nginx."""

from __future__ import annotations

import grp
import os
import pwd
import secrets
import shlex
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Final

from . import shell
from .config import (
    MANAGED_MARKER,
    RUNTIME_ENV_KEYS,
    WEB_UNIT,
    DeployConfig,
    Paths,
    atomic_write_files,
    config_env_values,
    resolve_write_target,
    stage_text_file,
    validate_config,
    write_env_file,
)
from .render import (
    BACKUP_SERVICE,
    SYNC_SERVICE,
    TIMER_UNITS,
    is_catch_all,
    parse_nginx_version,
    render_nginx_config,
    render_units,
    upstream_host,
)

# uv-managed Python and cache live outside /root so the unprivileged service account can
# execute the venv interpreter (the venv symlinks into this directory).
UV_PYTHON_INSTALL_DIR: Final = "/usr/local/share/search-iwara/python"
UV_CACHE_DIR: Final = "/var/cache/search-iwara/uv"

# Exit codes of `search-iwara sync ...` (docs/configuration.md "Exit codes").
SYNC_EXIT_MESSAGES: Final = {
    0: "sync finished successfully",
    1: "sync finished but the failure count exceeded the threshold; see the log above",
    2: "parser drift detected: the site's markup changed; the parser needs an update",
    75: "another sync is already running (lock held); nothing was done",
}


class DeployError(SystemExit):
    """A fatal, user-facing deployment error (exits with a message, no traceback)."""


# --- running app commands as the service account -------------------------------------------


def service_user_kwargs(config: DeployConfig) -> dict[str, Any]:
    """Drop to the service account, clearing root's supplementary groups."""
    return {"user": config.service_user, "group": config.service_group, "extra_groups": []}


def service_env(config: DeployConfig, *, interactive: bool = False) -> dict[str, str]:
    env = {"PATH": shell.SERVICE_PATH, "LANG": os.environ.get("LANG", "C.UTF-8"), "HOME": config.data_dir}
    values = config_env_values(config)
    env.update({key: values[key] for key in RUNTIME_ENV_KEYS if values[key]})
    if interactive:
        env["SEARCH_IWARA_LOG_FORMAT"] = "text"
    return env


def run_service_command(config: DeployConfig, args: list[str], *, interactive: bool = False) -> int:
    cmd = [config.venv_bin, *args]
    print("  $ " + " ".join(shlex.quote(part) for part in cmd))
    result = shell.run(
        cmd,
        cwd=config.data_dir,
        env=service_env(config, interactive=interactive),
        check=False,
        **service_user_kwargs(config),
    )
    return result.returncode


# --- host preparation ------------------------------------------------------------------------


def nologin_shell() -> str:
    for candidate in ("/usr/sbin/nologin", "/sbin/nologin"):
        if Path(candidate).exists():
            return candidate
    return "/bin/false"


def ensure_service_account(config: DeployConfig) -> None:
    group, user = config.service_group, config.service_user
    busybox = shell.which("useradd") is None and shell.which("adduser") is not None
    try:
        grp.getgrnam(group)
    except KeyError:
        shell.run(["addgroup", "-S", group] if busybox else ["groupadd", "--system", group])
        print(f"Created system group {group}")
    try:
        pwd.getpwnam(user)
    except KeyError:
        if busybox:
            cmd = [
                "adduser",
                "-S",
                "-D",
                "-H",
                "-h",
                config.data_dir,
                "-s",
                nologin_shell(),
                "-G",
                group,
                user,
            ]
        else:
            cmd = ["useradd", "--system", "--gid", group, "--home-dir", config.data_dir,
                   "--no-create-home", "--shell", nologin_shell(), user]  # fmt: skip
        shell.run(cmd)
        print(f"Created system user {user}")


def prepare_directories(config: DeployConfig) -> None:
    uid = pwd.getpwnam(config.service_user).pw_uid
    gid = grp.getgrnam(config.service_group).gr_gid
    for directory in (Path(config.data_dir), Path(config.backup_dir)):
        directory.mkdir(parents=True, exist_ok=True)
        os.chown(directory, uid, gid)
        directory.chmod(0o750)
    db = Path(config.db_path)
    for candidate in (db, Path(f"{db}-wal"), Path(f"{db}-shm"), *Path(config.backup_dir).glob("*")):
        if candidate.exists():
            os.chown(candidate, uid, gid)
    if Path(config.app_dir).stat().st_uid == uid:
        print(
            f"warning: {config.app_dir} is owned by {config.service_user}; the service could modify its "
            "own code. Prefer a root-owned checkout (e.g. /opt/search-iwara)."
        )


def sync_venv(config: DeployConfig) -> None:
    env = dict(os.environ)
    env.update(
        UV_PYTHON_INSTALL_DIR=UV_PYTHON_INSTALL_DIR,
        UV_CACHE_DIR=UV_CACHE_DIR,
        UV_LINK_MODE="copy",
        UV_PROJECT_ENVIRONMENT=str(Path(config.app_dir) / ".venv"),
    )
    shell.run([config.uv_bin, "sync", "--frozen", "--no-dev"], cwd=config.app_dir, env=env)
    if not Path(config.venv_bin).exists():
        raise DeployError(f"uv sync finished but {config.venv_bin} is missing")


def check_service_access(config: DeployConfig) -> None:
    probe = shell.run(["test", "-x", config.venv_bin], check=False, cwd="/", **service_user_kwargs(config))
    if probe.returncode != 0:
        print(
            f"warning: {config.service_user} cannot execute {config.venv_bin}. If the checkout lives "
            "under /home, its parent directories are usually 0750; move it to /opt/search-iwara or "
            "grant o+x on the parents."
        )
    if config.deploy_mode == "nginx":
        static_dir = Path(config.app_dir) / "search_iwara" / "static"
        try:
            chain = [static_dir, *static_dir.parents]
            blocked = any(p.exists() and (p.stat().st_mode & 0o001) == 0 for p in chain if str(p) != "/")
        except OSError:
            blocked = False
        if blocked:
            print(
                f"warning: {static_dir} has a parent directory without o+x; nginx may fail to serve "
                "/static/ directly. Move the checkout to /opt/search-iwara or grant o+x on parents."
            )


def migrate_database(config: DeployConfig) -> None:
    code = run_service_command(config, ["db", "migrate"])
    if code != 0:
        raise DeployError(f"database migration failed (exit {code})")


def write_units(config: DeployConfig, paths: Paths) -> None:
    units = render_units(config, paths)
    entries = [(paths.systemd_dir / unit, text, 0o644) for unit, text in units.items()]
    atomic_write_files(entries)


# --- nginx ----------------------------------------------------------------------------------


def is_managed_file(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    # Legacy (pre-marker) site files are recognised by name + proxy_pass.
    return MANAGED_MARKER in text or ("proxy_pass http://" in text and "search-iwara" in path.name)


def reload_nginx() -> None:
    shell.run(["nginx", "-t"])
    shell.run(["systemctl", "reload", "nginx"])


def remove_nginx_site(paths: Paths) -> None:
    removed = False
    for candidate in (paths.nginx_enabled, paths.nginx_site):
        if candidate is not None and (
            candidate.is_symlink() or (candidate.exists() and is_managed_file(candidate))
        ):
            candidate.unlink()
            removed = True
    if removed and shell.which("nginx"):
        reload_nginx()


def disable_stock_default_site(config: DeployConfig, paths: Paths) -> tuple[Path, Path] | None:
    """Debian/Ubuntu enable a "Welcome to nginx" default_server; in catch-all mode it would
    shadow this site. Disable it (only the sites-enabled link; the file stays for re-enabling).
    Returns (link, target) so a failed `nginx -t` can restore it."""

    if paths.nginx_enabled is None or not is_catch_all(config):
        return None
    link = paths.nginx_enabled.parent / "default"
    if not link.is_symlink():
        return None
    target = Path(os.readlink(link))
    if target.name != "default" or target.parent.name != "sites-available":
        return None  # someone else's site: leave it alone
    link.unlink()
    print(f"Disabled the distribution's default nginx site ({link}); re-enable with: ln -s {target} {link}")
    return link, target


def _prepare_rollback_file(target: Path) -> Path:
    """Prepare a same-directory backup of ``target`` so rollback only needs ``os.replace``.

    Prefers a hard link (zero extra disk blocks, preserves inode/mode) and falls back to
    staging a synced copy before publication if hard linking is not supported.
    """
    for _ in range(16):
        backup = target.parent / f".{target.name}.{secrets.token_hex(6)}.rollback.tmp"
        try:
            os.link(target, backup)
            return backup
        except FileExistsError:
            continue
        except OSError:
            break
    mode = (target.stat().st_mode & 0o777) or 0o644
    return stage_text_file(target, target.read_text(encoding="utf-8"), mode=mode)


def _replace_symlink(link: Path, target: Path) -> None:
    """Create or atomically replace a symlink at ``link`` pointing to ``target``."""
    link.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(16):
        tmp_link = link.parent / f".{link.name}.{secrets.token_hex(6)}.tmp"
        try:
            tmp_link.symlink_to(target)
            break
        except FileExistsError:
            continue
    else:
        raise FileExistsError(f"could not allocate temporary symlink in {link.parent}")
    try:
        os.replace(tmp_link, link)
    except BaseException:
        tmp_link.unlink(missing_ok=True)
        raise


def _restore_enabled_link(nginx_enabled: Path, previous_target: Path | None) -> None:
    if previous_target is None:
        if nginx_enabled.is_symlink():
            nginx_enabled.unlink(missing_ok=True)
        return
    try:
        _replace_symlink(nginx_enabled, previous_target)
    except OSError:
        if nginx_enabled.is_symlink():
            nginx_enabled.unlink()
        nginx_enabled.symlink_to(previous_target)


def _rollback_nginx_changes(
    *,
    site_target: Path,
    site_published: bool,
    rollback_tmp: Path | None,
    candidate_tmp: Path | None,
    nginx_enabled: Path | None,
    enabled_changed: bool,
    previous_enabled_target: Path | None,
    disabled_default: tuple[Path, Path] | None,
) -> list[str]:
    """Restore nginx site, enabled link, and stock default link independently."""
    recovery_errors: list[str] = []
    if site_published:
        try:
            if rollback_tmp is None:
                site_target.unlink(missing_ok=True)
            else:
                os.replace(rollback_tmp, site_target)
                rollback_tmp = None
        except OSError as rb_exc:
            message = f"site restore failed: {rb_exc}"
            if rollback_tmp is not None:
                # This may be the only copy of the previously working site.
                message += f". Previous site retained at {rollback_tmp}"
                rollback_tmp = None
            recovery_errors.append(message)
    if nginx_enabled is not None and enabled_changed:
        try:
            _restore_enabled_link(nginx_enabled, previous_enabled_target)
        except OSError as rb_exc:
            recovery_errors.append(f"enabled link restore failed: {rb_exc}")
    if disabled_default is not None:
        try:
            if not disabled_default[0].is_symlink() and not disabled_default[0].exists():
                disabled_default[0].symlink_to(disabled_default[1])
        except OSError as rb_exc:
            recovery_errors.append(f"default link restore failed: {rb_exc}")
    if candidate_tmp is not None:
        candidate_tmp.unlink(missing_ok=True)
    if rollback_tmp is not None:
        rollback_tmp.unlink(missing_ok=True)
    return recovery_errors


def _stage_nginx_candidate(site_target: Path, rendered: str) -> tuple[Path, Path | None]:
    """Prepare the rollback backup (if any) and stage the candidate nginx site before publication."""
    rollback_tmp: Path | None = None
    candidate_tmp: Path | None = None
    try:
        if site_target.exists():
            rollback_tmp = _prepare_rollback_file(site_target)
        candidate_tmp = stage_text_file(site_target, rendered, mode=0o644)
    except BaseException:
        if candidate_tmp is not None:
            candidate_tmp.unlink(missing_ok=True)
        if rollback_tmp is not None:
            rollback_tmp.unlink(missing_ok=True)
        raise
    return candidate_tmp, rollback_tmp


def apply_nginx(config: DeployConfig, paths: Paths) -> None:
    if config.deploy_mode != "nginx":
        remove_nginx_site(paths)
        return
    if not shell.which("nginx"):
        raise DeployError(
            "nginx mode selected but nginx is not installed (install.sh installs it automatically)."
        )
    if (
        paths.nginx_enabled is not None
        and paths.nginx_enabled.exists()
        and not paths.nginx_enabled.is_symlink()
    ):
        raise DeployError(
            f"{paths.nginx_enabled} exists and is not a symlink; move or remove it before enabling the site."
        )
    previous_enabled_target: Path | None = (
        Path(os.readlink(paths.nginx_enabled))
        if paths.nginx_enabled is not None and paths.nginx_enabled.is_symlink()
        else None
    )
    version = parse_nginx_version(shell.nginx_version_output())
    rendered = render_nginx_config(config, version)
    site_target = resolve_write_target(paths.nginx_site)
    candidate_tmp: Path | None
    candidate_tmp, rollback_tmp = _stage_nginx_candidate(site_target, rendered)

    site_published = False
    enabled_changed = False
    disabled_default: tuple[Path, Path] | None = None
    try:
        os.replace(candidate_tmp, site_target)
        candidate_tmp = None
        site_published = True
        disabled_default = disable_stock_default_site(config, paths)
        if paths.nginx_enabled is not None and previous_enabled_target != paths.nginx_site:
            _replace_symlink(paths.nginx_enabled, paths.nginx_site)
            enabled_changed = True
        shell.run(["nginx", "-t"])
    except BaseException as exc:
        recovery_errors = _rollback_nginx_changes(
            site_target=site_target,
            site_published=site_published,
            rollback_tmp=rollback_tmp,
            candidate_tmp=candidate_tmp,
            nginx_enabled=paths.nginx_enabled,
            enabled_changed=enabled_changed,
            previous_enabled_target=previous_enabled_target,
            disabled_default=disabled_default,
        )
        if isinstance(exc, subprocess.CalledProcessError):
            if recovery_errors:
                details = "; ".join(recovery_errors)
                raise DeployError(
                    f"nginx -t rejected the new site config, and rollback encountered errors: {details}"
                ) from exc
            raise DeployError(
                "nginx -t rejected the new site config; the previous config was restored."
            ) from exc
        if recovery_errors:
            details = "; ".join(recovery_errors)
            raise DeployError(
                f"nginx setup failed ({exc}), and rollback encountered errors: {details}"
            ) from exc
        raise
    if rollback_tmp is not None:
        rollback_tmp.unlink(missing_ok=True)
    shell.run(["systemctl", "reload", "nginx"])


# --- orchestration --------------------------------------------------------------------------


def health_url(config: DeployConfig) -> str:
    return f"http://{upstream_host(config.web_host)}:{config.web_port}/healthz"


def wait_for_health(config: DeployConfig, attempts: int = 15) -> bool:
    url = health_url(config)
    for _ in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=2) as response:  # noqa: S310 - fixed http:// URL
                if response.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(1)
    return False


def apply_install(config: DeployConfig, paths: Paths) -> None:
    errors = validate_config(config)
    if errors:
        raise DeployError("invalid configuration:\n  - " + "\n  - ".join(errors))
    os.umask(0o022)
    ensure_service_account(config)
    prepare_directories(config)
    sync_venv(config)
    check_service_access(config)
    write_env_file(paths.env_file, config)
    write_units(config, paths)
    shell.run(["systemctl", "daemon-reload"])
    active, _ = shell.systemctl_state(WEB_UNIT)
    if active in {"active", "activating", "reloading"}:
        shell.run(["systemctl", "stop", WEB_UNIT])
    migrate_database(config)
    shell.run(["systemctl", "enable", WEB_UNIT, *TIMER_UNITS])
    shell.run(["systemctl", "restart", WEB_UNIT])
    shell.run(["systemctl", "restart", *TIMER_UNITS])
    apply_nginx(config, paths)
    if wait_for_health(config):
        print(f"Health check OK: {WEB_UNIT} answers /healthz")
    else:
        print(f"warning: /healthz did not answer yet; check `journalctl -u {WEB_UNIT} -e`")


def update_deployment(config: DeployConfig, paths: Paths) -> None:
    """git pull --ff-only -> uv sync -> migrate -> re-render units -> restart."""
    app_dir = Path(config.app_dir)
    if (app_dir / ".git").exists():
        owner = pwd.getpwuid(app_dir.stat().st_uid)
        git_kwargs: dict[str, Any] = {}
        if owner.pw_uid != 0:
            git_kwargs = {"user": owner.pw_name, "group": owner.pw_gid, "extra_groups": []}
        shell.run(
            ["git", "-C", str(app_dir), "pull", "--ff-only"],
            env={**os.environ, "HOME": owner.pw_dir},
            **git_kwargs,
        )
    else:
        print(f"{app_dir} is not a git checkout; skipping git pull.")
    apply_install(config, paths)


def backup_now(config: DeployConfig) -> int:
    code = run_service_command(
        config,
        ["db", "backup", "--compress", "--dest", config.backup_dir, "--keep", str(config.backup_keep)],
        interactive=True,
    )
    print("Backup finished." if code == 0 else f"Backup failed (exit {code}).")
    return code


def restart_web() -> None:
    shell.run(["systemctl", "restart", WEB_UNIT])


# --- status ---------------------------------------------------------------------------------


def config_summary_rows(config: DeployConfig) -> list[tuple[str, str]]:
    rows = [
        ("mode", config.deploy_mode),
        ("app_dir", config.app_dir),
        ("db_path", config.db_path),
        ("backup_dir", f"{config.backup_dir} (keep {config.backup_keep})"),
        ("service account", f"{config.service_user}:{config.service_group}"),
        ("web", f"{config.web_host}:{config.web_port}"),
        (
            "sync",
            f"every {config.sync_hours}h, stable_pages={config.stable_pages}, "
            f"max_pages={config.max_pages or '(none)'}",
        ),
        (
            "crawler",
            f"concurrency={config.request_concurrency}, rate={config.request_rate}/s, "
            f"prefetch={config.list_prefetch_pages}",
        ),
        ("proxy", config.proxy or "(none)"),
        ("logging", f"{config.log_format} {config.log_level}"),
        ("alert webhook", "configured" if config.alert_webhook else "(journal only)"),
        ("metrics", metrics_access_summary(config)),
        ("api docs", "enabled" if config.api_docs_enabled else "disabled"),
    ]
    if config.deploy_mode == "nginx":
        rows += [("server_name", config.server_name or "_"), ("tls", config.tls_mode)]
        if config.tls_mode == "https":
            rows += [
                ("tls cert/key", f"{config.tls_cert_file} / {config.tls_key_file}"),
                ("hsts max-age", str(config.hsts_max_age)),
            ]
    return rows


def metrics_access_summary(config: DeployConfig) -> str:
    if config.metrics_token:
        return "bearer token required (SEARCH_IWARA_METRICS_TOKEN in the env file)"
    if config.metrics_exposed_publicly:
        return "disabled (public bind without a token)"
    return "loopback only" if config.deploy_mode != "nginx" else "loopback only (nginx denies remote access)"


def print_config_summary(config: DeployConfig) -> None:
    print("\nConfiguration")
    for label, value in config_summary_rows(config):
        print(f"  {label}: {value}")


def show_status(config: DeployConfig, paths: Paths) -> None:
    print_config_summary(config)
    print("\nServices")
    for unit in (WEB_UNIT, *TIMER_UNITS):
        active, enabled = shell.systemctl_state(unit)
        print(f"  {unit}: active={active} enabled={enabled}")
    for unit in (SYNC_SERVICE, BACKUP_SERVICE):
        print(f"  {unit}: last result={shell.systemctl_value(unit, 'Result') or 'unknown'}")
    print(f"  health: {'ok' if wait_for_health(config, attempts=1) else 'not answering'}")
    print(f"  env_file: {paths.env_file}")
    if config.deploy_mode == "nginx":
        print(f"  nginx_site: {paths.nginx_site}")
