from __future__ import annotations

import errno
import io
import os
from pathlib import Path

import pytest
from search_iwara_deploy import config as cfg
from search_iwara_deploy.config import Paths

from tests.deploy.conftest import make_config


def test_env_roundtrip_preserves_every_field(paths: Paths):
    config = make_config(metrics_token="abcdefghijklmnopqrstuvwxyz_-0123", api_docs_enabled=True)
    cfg.write_env_file(paths.env_file, config)
    loaded, notes = cfg.load_config(paths)
    assert loaded == config
    assert notes == []
    assert paths.env_file.stat().st_mode & 0o777 == 0o600


def test_env_file_comments_out_empty_values_and_quotes_special_ones(paths: Paths):
    config = make_config(proxy="", max_pages="")
    text = cfg.render_env_file(config)
    assert "# SEARCH_IWARA_PROXY=\n" in text
    assert "# SEARCH_IWARA_MAX_PAGES=\n" in text
    assert "# SEARCH_IWARA_METRICS_TOKEN=\n" in text
    assert "SEARCH_IWARA_API_DOCS_ENABLED=false" in text
    assert 'SEARCH_IWARA_ALERT_WEBHOOK="https://ntfy.sh/topic?token=a b"' in text
    assert "SEARCH_IWARA_TRUST_ENV=false" in text
    assert "REQUEST_DELAY_MS" not in text
    assert "DETAIL_BATCH_SIZE" not in text
    cfg.write_env_file(paths.env_file, config)
    assert cfg.load_config(paths)[0] == config


def test_legacy_env_is_migrated(paths: Paths):
    paths.env_file.write_text(
        "\n".join(
            [
                "APP_DIR=/srv/search-iwara",
                "UV_BIN=/usr/local/bin/uv",
                "SEARCH_IWARA_DB=/srv/search-iwara/data/oreno3d.sqlite3",
                "SEARCH_IWARA_HOST=127.0.0.1",
                "SEARCH_IWARA_PORT=8000",
                "SEARCH_IWARA_STABLE_PAGES=3",
                "SEARCH_IWARA_MAX_PAGES=",
                "SEARCH_IWARA_REQUEST_CONCURRENCY=12",
                "SEARCH_IWARA_REQUEST_DELAY_MS=1000",
                "SEARCH_IWARA_LIST_PREFETCH_PAGES=8",
                "SEARCH_IWARA_DETAIL_BATCH_SIZE=96",
                "SEARCH_IWARA_SYNC_HOURS=6",
                "SEARCH_IWARA_DEPLOY_MODE=local",
                "SEARCH_IWARA_SERVICE_USER=alice",
                "SEARCH_IWARA_SERVICE_GROUP=alice",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    config, notes = cfg.load_config(paths)
    assert config.request_rate == 1.0  # 1000 ms delay -> 1 req/s (slower than the 2/s default)
    assert config.request_concurrency == 4  # old aggressive default lowered
    assert config.list_prefetch_pages == 4
    assert config.service_user == "alice"  # existing account is kept, not silently changed
    assert config.backup_dir == "/srv/search-iwara/data/backups"
    assert config.log_format == "json"
    assert config.api_docs_enabled is False
    assert any("REQUEST_DELAY_MS" in note for note in notes)
    assert any("DETAIL_BATCH_SIZE" in note for note in notes)

    cfg.write_env_file(paths.env_file, config)
    rewritten = paths.env_file.read_text(encoding="utf-8")
    assert "REQUEST_DELAY_MS" not in rewritten
    assert "SEARCH_IWARA_REQUEST_RATE=1.0" in rewritten


def test_legacy_zero_delay_uses_polite_default_rate():
    values, _ = cfg.migrate_legacy_env(
        {"SEARCH_IWARA_REQUEST_DELAY_MS": "0", "SEARCH_IWARA_REQUEST_CONCURRENCY": "24"}
    )
    assert values["SEARCH_IWARA_REQUEST_RATE"] == "2.0"
    assert values["SEARCH_IWARA_REQUEST_CONCURRENCY"] == "24"  # explicit user choice kept


def test_env_value_parsing():
    assert cfg.parse_env_value('"a \\"b\\" c"') == 'a "b" c'
    assert cfg.parse_env_value("'x y'") == "x y"
    assert cfg.format_env_value("plain/value:1") == "plain/value:1"
    assert cfg.format_env_value('needs "quotes"') == '"needs \\"quotes\\""'


def test_default_config_is_polite_and_uses_dedicated_account():
    config = cfg.default_config("/opt/search-iwara")
    assert config.service_user == config.service_group == "searchiwara"
    assert config.request_concurrency == 4
    assert config.request_rate == 2.0
    assert config.backup_dir == "/opt/search-iwara/data/backups"
    assert config.api_docs_enabled is False
    assert cfg.validate_config(config) == []


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"sync_hours": 0}, "sync_hours"),
        ({"sync_hours": 48}, "sync_hours"),
        ({"request_rate": 0}, "request_rate"),
        ({"deploy_mode": "nginx", "tls_mode": "https", "tls_cert_file": ""}, "tls_cert_file"),
        ({"service_user": "bad user"}, "invalid account"),
        ({"db_path": "relative/db.sqlite3"}, "absolute"),
        ({"app_dir": "/opt/with space"}, "whitespace"),
        ({"log_format": "xml"}, "log_format"),
        ({"max_pages": "²"}, "max_pages"),
        ({"metrics_token": "short"}, "metrics_token"),
        ({"metrics_token": "has spaces in the token value"}, "metrics_token"),
        ({"alert_webhook": "file:///etc/passwd"}, "alert_webhook"),
        ({"alert_webhook": "http://remote.example.com/hook"}, "alert_webhook"),
        ({"alert_webhook": "https://user:pass@ntfy.sh/topic"}, "alert_webhook"),
    ],
)
def test_validate_config_rejects_bad_values(overrides, fragment):
    errors = cfg.validate_config(make_config(**overrides))
    assert any(fragment in error for error in errors), errors


def test_validate_config_allows_loopback_http_webhook():
    assert cfg.validate_config(make_config(alert_webhook="http://127.0.0.1:9099/hook")) == []
    assert cfg.validate_config(make_config(alert_webhook="http://localhost:9099/hook")) == []


def test_metrics_token_is_generated_only_for_public_binds():
    public = make_config(deploy_mode="public", web_host="0.0.0.0", metrics_token="")
    assert public.metrics_exposed_publicly
    assert cfg.ensure_metrics_token(public)
    assert len(public.metrics_token) >= 32
    assert cfg.validate_config(public) == []
    assert not cfg.ensure_metrics_token(public)  # an existing token is kept

    for mode, host in (("nginx", "127.0.0.1"), ("local", "127.0.0.1")):
        private = make_config(deploy_mode=mode, web_host=host, metrics_token="")
        assert not cfg.ensure_metrics_token(private)
        assert private.metrics_token == ""


def test_write_env_file_preserves_existing_secrets_on_enospc(paths: Paths, monkeypatch: pytest.MonkeyPatch):
    original_config = make_config(
        metrics_token="original-secret-token-0123456789",
        alert_webhook="https://ntfy.sh/original-secret",
    )
    cfg.write_env_file(paths.env_file, original_config)
    original_text = paths.env_file.read_text(encoding="utf-8")

    real_fdopen = os.fdopen

    class PartialEnospcWriter:
        def __init__(self, inner: io.TextIOWrapper) -> None:
            self._inner = inner

        def __enter__(self) -> PartialEnospcWriter:
            return self

        def __exit__(self, *args: object) -> None:
            self._inner.close()

        def write(self, data: str) -> int:
            self._inner.write(data[:32])
            self._inner.flush()
            raise OSError(errno.ENOSPC, "No space left on device")

        def flush(self) -> None:
            self._inner.flush()

        def fileno(self) -> int:
            return self._inner.fileno()

    monkeypatch.setattr(
        os,
        "fdopen",
        lambda fd, mode="r", *args, **kwargs: PartialEnospcWriter(real_fdopen(fd, mode, *args, **kwargs)),
    )

    updated_config = make_config(
        metrics_token="updated-secret-token-9876543210",
        alert_webhook="https://ntfy.sh/updated-secret",
    )
    with pytest.raises(OSError) as exc_info:
        cfg.write_env_file(paths.env_file, updated_config)
    assert exc_info.value.errno == errno.ENOSPC

    # Existing env file and its 0600 permissions are intact, with zero leftover temp files.
    assert paths.env_file.read_text(encoding="utf-8") == original_text
    assert paths.env_file.stat().st_mode & 0o777 == 0o600
    assert list(paths.env_file.parent.iterdir()) == [paths.env_file]

    # Retry succeeds cleanly once disk space is available.
    monkeypatch.undo()
    cfg.write_env_file(paths.env_file, updated_config)
    assert cfg.load_config(paths)[0] == updated_config
    assert paths.env_file.stat().st_mode & 0o777 == 0o600
    assert list(paths.env_file.parent.iterdir()) == [paths.env_file]


def test_atomic_write_text_cleans_up_temp_file_on_replace_failure(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
):
    paths.env_file.write_text("existing-secret\n", encoding="utf-8")
    paths.env_file.chmod(0o600)

    def fail_replace(src: object, dst: object) -> None:
        raise OSError(errno.EIO, "replace failed")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError) as exc_info:
        cfg.atomic_write_text(paths.env_file, "new-content\n", mode=0o600)
    assert exc_info.value.errno == errno.EIO

    assert paths.env_file.read_text(encoding="utf-8") == "existing-secret\n"
    assert paths.env_file.stat().st_mode & 0o777 == 0o600
    assert list(paths.env_file.parent.iterdir()) == [paths.env_file]


def test_write_env_file_preserves_existing_symlink_destination(paths: Paths, tmp_path: Path):
    real_dir = tmp_path / "operator-managed"
    real_dir.mkdir()
    real_target = real_dir / "shared.env"
    real_target.write_text("# old\n", encoding="utf-8")
    paths.env_file.symlink_to(real_target)

    config = make_config(metrics_token="symlink-secret-token-0123456789")
    cfg.write_env_file(paths.env_file, config)

    assert paths.env_file.is_symlink()
    assert paths.env_file.resolve() == real_target.resolve()
    assert "symlink-secret-token-0123456789" in real_target.read_text(encoding="utf-8")
    assert real_target.stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in paths.env_file.parent.iterdir()) == ["operator-managed", "search-iwara.env"]
    assert list(real_dir.iterdir()) == [real_target]


def test_atomic_write_files_cleans_up_remaining_temp_files_on_publication_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    first = tmp_path / "a.conf"
    second = tmp_path / "b.conf"
    third = tmp_path / "c.conf"
    for p, text in ((first, "old-a\n"), (second, "old-b\n"), (third, "old-c\n")):
        p.write_text(text, encoding="utf-8")
        p.chmod(0o644)

    real_replace = os.replace
    calls = 0

    def fail_second_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError(errno.EIO, "simulated publication failure")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_second_replace)
    with pytest.raises(OSError) as exc_info:
        cfg.atomic_write_files(
            [
                (first, "new-a\n", 0o600),
                (second, "new-b\n", 0o644),
                (third, "new-c\n", 0o644),
            ]
        )
    assert exc_info.value.errno == errno.EIO

    # First file was atomically published; remaining files retain their original contents and
    # zero staged temporary files are left behind.
    assert first.read_text(encoding="utf-8") == "new-a\n"
    assert first.stat().st_mode & 0o777 == 0o600
    assert second.read_text(encoding="utf-8") == "old-b\n"
    assert third.read_text(encoding="utf-8") == "old-c\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.conf", "b.conf", "c.conf"]


@pytest.mark.parametrize("via_link", [False, True])
def test_atomic_write_rejects_special_files_before_publishing(tmp_path: Path, via_link: bool):
    # Model a masked unit using a disposable non-regular target.
    special = tmp_path / "special"
    os.mkfifo(special)
    destination = special
    if via_link:
        destination = tmp_path / "masked.service"
        destination.symlink_to(special)
    existing = tmp_path / "unchanged.service"
    existing.write_text("original", encoding="utf-8")
    with pytest.raises(OSError, match="non-regular"):
        cfg.atomic_write_files([(existing, "new", 0o644), (destination, "unit", 0o644)])
    assert existing.read_text(encoding="utf-8") == "original"
    assert special.is_fifo()
    assert destination.is_symlink() == via_link
    assert not list(tmp_path.glob(".*.tmp"))


def test_atomic_write_accepts_a_full_length_basename(tmp_path: Path):
    dest = tmp_path / ("a" * os.pathconf(tmp_path, "PC_NAME_MAX"))
    dest.write_text("before", encoding="utf-8")
    cfg.atomic_write_text(dest, "after", mode=0o600)
    assert dest.read_text(encoding="utf-8") == "after"
    assert list(tmp_path.iterdir()) == [dest]


@pytest.mark.parametrize("failure", ["stage", "replace", "batch"])
def test_temp_removal_failure_preserves_primary_error_and_continues_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
):
    removed: list[Path] = []
    real_unlink = Path.unlink

    def fail_publication(*args: object) -> None:
        raise OSError(errno.EIO, "primary failure")

    def fail_first_removal(path: Path, *, missing_ok: bool = False) -> None:
        removed.append(path)
        if len(removed) == 1:
            raise OSError(errno.EPERM, "unlink failed")
        real_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(os, "fsync" if failure == "stage" else "replace", fail_publication)
    monkeypatch.setattr(Path, "unlink", fail_first_removal)

    def publish() -> None:
        if failure == "batch":
            cfg.atomic_write_files([(tmp_path / str(n), "content", 0o600) for n in range(3)])
        else:
            cfg.atomic_write_text(tmp_path / "example.conf", "contents", mode=0o600)

    with pytest.raises(OSError, match="primary failure") as exc:
        publish()
    assert exc.value.errno == errno.EIO
    assert len(removed) == (3 if failure == "batch" else 1)
    assert list(tmp_path.iterdir()) == [removed[0]]
    assert any(str(removed[0]) in text for text in exc.value.__notes__)
