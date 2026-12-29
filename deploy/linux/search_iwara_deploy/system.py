"""Apply a ``DeployConfig`` to the host: accounts, directories, venv, units, nginx."""

from __future__ import annotations

import contextlib
import errno
import grp
import os
import pwd
import secrets
import shlex
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import deque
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
    remove_temp_files,
    resolve_write_target,
    stage_text_file,
    validate_config,
    write_env_file,
)
from .render import (
    BACKUP_SERVICE,
    BACKUP_TIMER,
    SYNC_SERVICE,
    SYNC_TIMER,
    TIMER_UNITS,
    is_catch_all,
    parse_nginx_version,
    render_nginx_config,
    render_units,
    upstream_host,
)

_ACTIVE_STATES: Final = frozenset({"active", "activating", "reloading"})
_STOPPABLE_SERVICE_STATES: Final = frozenset({"active", "activating", "reloading", "deactivating"})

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
        # Older installed CLIs ignore this setting but reject the --compress flag.
        env["SEARCH_IWARA_BACKUP_COMPRESS"] = "1"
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


_DIR_OPEN_FLAGS: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
_FILE_OPEN_FLAGS: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_MAX_SYMLINK_DEPTH: Final = 8


def _read_trusted_ancestor_symlink(
    parent_fd: int,
    name: str,
    *,
    display_path: Path,
) -> Path:
    """Inspect an ancestor symlink via ``O_PATH | O_NOFOLLOW`` and return its target if trusted."""
    o_path = getattr(os, "O_PATH", 0)
    if not o_path:
        raise DeployError(
            f"cannot safely traverse symlinked ancestor {display_path}; "
            "configure a canonical real directory path"
        )
    try:
        link_fd = os.open(name, o_path | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
    except OSError as exc:
        raise DeployError(f"cannot traverse path: {display_path}") from exc
    try:
        link_st = os.fstat(link_fd)
        if not stat.S_ISLNK(link_st.st_mode):
            raise DeployError(f"refusing to use non-directory path: {display_path}")
        parent_st = os.fstat(parent_fd)
        if parent_st.st_uid != 0 or (parent_st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)) != 0:
            raise DeployError(
                f"refusing to traverse symlinked ancestor in untrusted parent directory: {display_path}; "
                "configure a canonical real directory path"
            )
        if link_st.st_uid != 0:
            raise DeployError(
                f"refusing to traverse non-root-owned symlinked ancestor: {display_path}; "
                "configure a canonical real directory path"
            )
        target = os.readlink("", dir_fd=link_fd)
    finally:
        os.close(link_fd)
    target_path = Path(target)
    if not target or ".." in target_path.parts:
        raise DeployError(
            f"refusing to traverse unsafe symlink target for ancestor {display_path}; "
            "configure a canonical real directory path"
        )
    return target_path


def _open_dir_component(
    parent_fd: int,
    name: str,
    *,
    mode: int,
    allow_create: bool,
    display_path: Path,
) -> int:
    try:
        return os.open(name, _DIR_OPEN_FLAGS | os.O_NOFOLLOW, dir_fd=parent_fd)
    except FileNotFoundError as exc:
        if not allow_create:
            raise DeployError(
                f"cannot traverse missing symlink target component: {display_path}; "
                "configure a canonical real directory path"
            ) from exc
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, mode, dir_fd=parent_fd)
        try:
            return os.open(name, _DIR_OPEN_FLAGS | os.O_NOFOLLOW, dir_fd=parent_fd)
        except OSError as retry_exc:
            if retry_exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise DeployError(
                    f"refusing to use symlink or non-directory path: {display_path}"
                ) from retry_exc
            raise


def _expand_symlink_target(
    current_fd: int,
    target_path: Path,
    *,
    parent_display: Path,
) -> tuple[int, list[tuple[str, bool, bool, Path]]]:
    if target_path.is_absolute():
        root_fd = os.open("/", _DIR_OPEN_FLAGS)
        os.close(current_fd)
        current_fd = root_fd
        target_parts = [p for p in target_path.parts[1:] if p and p != "."]
        base_path = Path("/")
    else:
        target_parts = [p for p in target_path.parts if p and p != "."]
        base_path = parent_display
    expanded: list[tuple[str, bool, bool, Path]] = []
    running_path = base_path
    for target_part in target_parts:
        running_path = running_path / target_part
        expanded.append((target_part, False, False, running_path))
    return current_fd, expanded


def _open_owned_dir(path: Path) -> int:
    if not path.is_absolute() or len(path.parts) <= 1 or ".." in path.parts:
        raise DeployError(f"refusing to prepare invalid directory path: {path}")
    components = [part for part in path.parts[1:] if part and part != "."]
    if not components:
        raise DeployError(f"refusing to prepare invalid directory path: {path}")

    current_fd = os.open("/", _DIR_OPEN_FLAGS)
    remaining_symlinks = _MAX_SYMLINK_DEPTH
    queue: deque[tuple[str, bool, bool, Path]] = deque()
    running_path = Path("/")
    for index, part in enumerate(components):
        running_path = running_path / part
        queue.append((part, index == len(components) - 1, True, running_path))

    try:
        while queue:
            part, is_final, allow_create, display_path = queue.popleft()
            try:
                next_fd = _open_dir_component(
                    current_fd,
                    part,
                    mode=0o750 if is_final else 0o755,
                    allow_create=allow_create,
                    display_path=display_path,
                )
            except OSError as exc:
                if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
                    raise
                if is_final:
                    raise DeployError(
                        f"refusing to use symlink or non-directory path: {display_path}"
                    ) from exc
                if remaining_symlinks <= 0:
                    raise DeployError(
                        f"too many symlink levels while traversing ancestor: {display_path}; "
                        "configure a canonical real directory path"
                    ) from exc
                target_path = _read_trusted_ancestor_symlink(current_fd, part, display_path=display_path)
                remaining_symlinks -= 1
                current_fd, expanded = _expand_symlink_target(
                    current_fd, target_path, parent_display=display_path.parent
                )
                for item in reversed(expanded):
                    queue.appendleft(item)
                continue
            os.close(current_fd)
            current_fd = next_fd
    except BaseException:
        os.close(current_fd)
        raise
    return current_fd


def _chown_regular_entry(
    dir_fd: int,
    name: str,
    uid: int,
    gid: int,
    *,
    parent_path: Path,
    reject_non_regular: bool,
) -> None:
    try:
        fd = os.open(name, _FILE_OPEN_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise DeployError(f"refusing to chown symlink: {parent_path / name}") from exc
        if exc.errno in (errno.ENXIO, errno.EOPNOTSUPP):
            if reject_non_regular:
                raise DeployError(f"refusing to chown non-regular file: {parent_path / name}") from exc
            return
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            if reject_non_regular:
                raise DeployError(f"refusing to chown non-regular file: {parent_path / name}")
            return
        if st.st_nlink != 1:
            if reject_non_regular:
                raise DeployError(
                    f"refusing to chown hard-linked file ({st.st_nlink} links): {parent_path / name}"
                )
            return
        os.fchown(fd, uid, gid)
    finally:
        os.close(fd)


def prepare_directories(config: DeployConfig) -> None:
    """Create and chown ``data_dir`` and ``backup_dir`` via file descriptors.

    Policy and layout assumptions:
    - ``data_dir`` and ``backup_dir`` must be absolute canonical paths without ``..``, and both
      final directories must be real directories (not symlinks).
    - Intermediate ancestor symlinks are traversed only via ``O_PATH | O_NOFOLLOW`` when both the
      symlink and its parent directory are owned by ``root``, the parent is not group- or
      world-writable, and the target does not contain ``..``. Otherwise preparation fails closed.
    - Database files (``<db>``, ``-wal``, ``-shm``) must be single-link regular files if present;
      symlinks, hard-linked files, and non-regular entries raise ``DeployError``.
    - Backup directory entries are chowned only when they are single-link regular files; symlinks
      raise ``DeployError``, while non-regular entries (subdirectories, sockets, FIFOs) and
      hard-linked files are skipped.
    - Host hardening assumes Linux ``fs.protected_hardlinks=1`` and ``fs.protected_symlinks=1``
      remain enabled for service-owned directories.
    """
    uid = pwd.getpwnam(config.service_user).pw_uid
    gid = grp.getgrnam(config.service_group).gr_gid
    data_dir = Path(config.data_dir)
    backup_dir = Path(config.backup_dir)
    db_name = Path(config.db_path).name

    data_dir_fd = _open_owned_dir(data_dir)
    try:
        os.fchown(data_dir_fd, uid, gid)
        os.fchmod(data_dir_fd, 0o750)
        backup_dir_fd = _open_owned_dir(backup_dir)
        try:
            os.fchown(backup_dir_fd, uid, gid)
            os.fchmod(backup_dir_fd, 0o750)
            for name in (db_name, f"{db_name}-wal", f"{db_name}-shm"):
                _chown_regular_entry(
                    data_dir_fd,
                    name,
                    uid,
                    gid,
                    parent_path=data_dir,
                    reject_non_regular=True,
                )
            for name in os.listdir(backup_dir_fd):
                _chown_regular_entry(
                    backup_dir_fd,
                    name,
                    uid,
                    gid,
                    parent_path=backup_dir,
                    reject_non_regular=False,
                )
        finally:
            os.close(backup_dir_fd)
    finally:
        os.close(data_dir_fd)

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
    # An operator may intentionally manage sites-enabled/default itself.
    if link == paths.nginx_enabled or not link.is_symlink():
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
        backup = target.parent / f".search-iwara.{secrets.token_hex(6)}.rollback.tmp"
        try:
            os.link(target, backup)
            return backup
        except FileExistsError:
            continue
        except OSError:
            break
    mode = target.stat().st_mode & 0o777
    return stage_text_file(target, target.read_text(encoding="utf-8"), mode=mode)


def _replace_symlink(link: Path, target: Path) -> None:
    """Create or atomically replace a symlink at ``link`` pointing to ``target``."""
    link.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(16):
        tmp_link = link.parent / f".search-iwara.{secrets.token_hex(6)}.tmp"
        try:
            tmp_link.symlink_to(target)
            break
        except FileExistsError:
            continue
    else:
        raise FileExistsError(f"could not allocate temporary symlink in {link.parent}")
    try:
        os.replace(tmp_link, link)
    except BaseException as exc:
        remove_temp_files(tmp_link, error=exc)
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
    recovery_errors.extend(remove_temp_files(candidate_tmp, rollback_tmp))
    return recovery_errors


def _stage_nginx_candidate(site_target: Path, rendered: str) -> tuple[Path, Path | None]:
    """Prepare the rollback backup (if any) and stage the candidate nginx site before publication."""
    rollback_tmp: Path | None = None
    candidate_tmp: Path | None = None
    try:
        if site_target.exists():
            rollback_tmp = _prepare_rollback_file(site_target)
        candidate_tmp = stage_text_file(site_target, rendered, mode=0o644)
    except BaseException as exc:
        failures = remove_temp_files(candidate_tmp, rollback_tmp)
        if failures:
            details = "; ".join(failures)
            raise DeployError(f"nginx staging failed ({exc}). Cleanup errors: {details}") from exc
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
    failures = remove_temp_files(rollback_tmp)
    try:
        shell.run(["systemctl", "reload", "nginx"])
    finally:
        for failure in failures:
            with contextlib.suppress(OSError, ValueError):  # closed stderr must not mask a reload failure
                print(f"warning: {failure}", file=sys.stderr)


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


def _prepare_release(config: DeployConfig, paths: Paths, *, skip_backup: bool, update: bool) -> None:
    needs_backup = not skip_backup and Path(config.db_path).exists()
    # uv installs the project editable. Even git pull can change the code
    # run by the existing web unit's ExecStartPre on an automatic restart.
    # Only a first install with an imported database needs a new CLI first.
    first_install = (
        not update and not (paths.systemd_dir / WEB_UNIT).exists() and not Path(config.venv_bin).exists()
    )
    if needs_backup and not first_install:
        _pre_upgrade_backup(config)
    if update:
        _pull_checkout(config)
    sync_venv(config)
    check_service_access(config)
    if needs_backup and first_install:
        _pre_upgrade_backup(config)


def _restore_stopped_timers(stopped: list[str]) -> None:
    for timer in stopped:
        try:
            shell.run(["systemctl", "start", timer])
        except (subprocess.CalledProcessError, OSError):
            with contextlib.suppress(OSError, ValueError):
                print(f"warning: failed to restore {timer} after deployment failure")


def apply_install(
    config: DeployConfig, paths: Paths, *, skip_backup: bool = False, update: bool = False
) -> None:
    errors = validate_config(config)
    if errors:
        raise DeployError("invalid configuration:\n  - " + "\n  - ".join(errors))
    os.umask(0o022)
    ensure_service_account(config)
    prepare_directories(config)
    stopped_timers: list[str] = []
    try:
        for timer, service in ((SYNC_TIMER, SYNC_SERVICE), (BACKUP_TIMER, BACKUP_SERVICE)):
            timer_active, _ = shell.systemctl_state(timer)
            if timer_active in _ACTIVE_STATES:
                shell.run(["systemctl", "stop", timer])
                stopped_timers.append(timer)
            service_active, _ = shell.systemctl_state(service)
            if service_active in _STOPPABLE_SERVICE_STATES:
                shell.run(["systemctl", "stop", service])
        _prepare_release(config, paths, skip_backup=skip_backup, update=update)
        write_env_file(paths.env_file, config)
        write_units(config, paths)
        shell.run(["systemctl", "daemon-reload"])
        web_active, _ = shell.systemctl_state(WEB_UNIT)
        if web_active in _STOPPABLE_SERVICE_STATES:
            shell.run(["systemctl", "stop", WEB_UNIT])
    except BaseException:
        _restore_stopped_timers(stopped_timers)
        raise

    # An incomplete migration is the one point at which scheduled writers and
    # backup rotation must stay paused until an operator verifies the database.
    migrate_database(config)
    try:
        shell.run(["systemctl", "enable", WEB_UNIT, *TIMER_UNITS])
        shell.run(["systemctl", "restart", WEB_UNIT])
        shell.run(["systemctl", "restart", *TIMER_UNITS])
    except BaseException:
        _restore_stopped_timers(stopped_timers)
        raise
    apply_nginx(config, paths)
    if wait_for_health(config):
        print(f"Health check OK: {WEB_UNIT} answers /healthz")
    else:
        print(f"warning: /healthz did not answer yet; check `journalctl -u {WEB_UNIT} -e`")


def update_deployment(config: DeployConfig, paths: Paths, *, skip_backup: bool = False) -> None:
    """Back up with the installed release before changing the live checkout or venv."""
    apply_install(config, paths, skip_backup=skip_backup, update=True)


def _pre_upgrade_backup(config: DeployConfig) -> None:
    print("Taking pre-upgrade database backup...")
    try:
        code = backup_now(config)
    except (FileNotFoundError, PermissionError) as exc:
        raise DeployError(
            f"Cannot run the installed backup command {config.venv_bin} as {config.service_user}. "
            "Repair the installed release or take a verified backup separately before retrying "
            "with --skip-backup."
        ) from exc
    if code != 0:
        raise DeployError(
            f"pre-upgrade backup failed (exit {code}); aborting before migration "
            "(pass --skip-backup to bypass)"
        )


def _pull_checkout(config: DeployConfig) -> None:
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


def backup_now(config: DeployConfig) -> int:
    code = run_service_command(
        config,
        ["db", "backup", "--dest", config.backup_dir, "--keep", str(config.backup_keep)],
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
