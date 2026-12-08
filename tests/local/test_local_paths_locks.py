"""local.paths and local.locks."""

from __future__ import annotations

import os
import stat
import threading
from pathlib import Path

import pytest

from loopkeeper.errors import ConfigError
from loopkeeper.local.locks import metadata_lock, review_lock
from loopkeeper.local.paths import (
    atomic_write_text,
    config_file,
    default_trust_key_file,
    load_json_strict,
    reject_inside_work_tree,
    state_dir,
)


def test_state_dir_precedence(tmp_path):
    home = tmp_path / "h"
    assert state_dir({"HOME": str(home)}) == home / ".local" / "state" / "loopkeeper"
    assert state_dir({"HOME": str(home), "XDG_STATE_HOME": str(tmp_path / "x")}) == tmp_path / "x" / "loopkeeper"
    assert state_dir({"HOME": str(home), "XDG_STATE_HOME": "/x", "LOOPKEEPER_STATE_DIR": str(tmp_path / "s")}) == tmp_path / "s"


def test_config_and_key_defaults(tmp_path):
    env = {"HOME": str(tmp_path)}
    assert config_file(env) == tmp_path / ".config" / "loopkeeper" / "local.json"
    assert default_trust_key_file(env) == tmp_path / ".config" / "loopkeeper" / "local-trust-keys.json"
    assert default_trust_key_file({**env, "LOOPKEEPER_TRUST_KEY_FILE": str(tmp_path / "k.json")}) == tmp_path / "k.json"


def test_reject_inside_work_tree(tmp_path):
    work = tmp_path / "repo"
    work.mkdir()
    with pytest.raises(ConfigError, match="outside the reviewed work tree"):
        reject_inside_work_tree(work / ".state", work, "state directory")
    with pytest.raises(ConfigError):
        reject_inside_work_tree(work, work, "state directory")
    assert reject_inside_work_tree(tmp_path / "elsewhere", work, "state directory") == (tmp_path / "elsewhere").resolve()


def test_atomic_write_is_private_and_leaves_no_temp(tmp_path):
    target = tmp_path / "state" / "file.json"
    atomic_write_text(target, "{}\n")
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(target.parent).st_mode) == 0o700
    assert [p.name for p in target.parent.iterdir()] == ["file.json"]


def test_load_json_strict_rejects_duplicates_and_garbage(tmp_path):
    dup = tmp_path / "dup.json"
    dup.write_text('{"a": 1, "a": 2}', encoding="utf-8")
    with pytest.raises(ConfigError, match="registry is corrupt"):
        load_json_strict(dup, "registry")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="corrupt"):
        load_json_strict(bad, "registry")


def test_load_json_strict_rejects_symlink(tmp_path):
    real = tmp_path / "real.json"
    real.write_text("{}", encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(real)
    with pytest.raises(ConfigError, match="symlink"):
        load_json_strict(link, "registry")


def test_review_lock_times_out_naming_holder(tmp_path):
    state = tmp_path / "state"
    with review_lock(state, "0123456789abcdef", timeout=1):
        with pytest.raises(ConfigError, match=rf"review lock is busy \(held by PID {os.getpid()}\)"):
            with review_lock(state, "0123456789abcdef", timeout=0.1):
                pass


def test_metadata_lock_is_independent_of_review_lock(tmp_path):
    state = tmp_path / "state"
    with review_lock(state, "0123456789abcdef", timeout=1):
        with metadata_lock(state, timeout=0.1):
            pass


def test_lock_released_after_block(tmp_path):
    state = tmp_path / "state"
    with metadata_lock(state, timeout=0.1):
        pass
    acquired = threading.Event()

    def worker():
        with metadata_lock(state, timeout=1):
            acquired.set()

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(timeout=5)
    assert acquired.is_set()
    assert Path(state / "meta.lock").exists()
