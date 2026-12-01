"""Unit tests for the cross-worker file-locked cache in tests/route_table_support.py."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.route_table_support import (
    _load_cached_probe,
    _probe_cache_key,
    _shared_cache_dir,
)


def _fake_factory(basetemp: Path):
    return SimpleNamespace(getbasetemp=lambda: basetemp)


def test_shared_cache_dir_serial_vs_xdist(tmp_path):
    root = tmp_path / "basetemp"
    gw0 = root / "gw0"
    gw1 = root / "gw1"

    assert _shared_cache_dir(_fake_factory(root), env={}) == root
    assert _shared_cache_dir(_fake_factory(root), env={"PYTEST_XDIST_WORKER": "master"}) == root
    assert _shared_cache_dir(_fake_factory(gw0), env={"PYTEST_XDIST_WORKER": "gw0"}) == root
    assert _shared_cache_dir(_fake_factory(gw1), env={"PYTEST_XDIST_WORKER": "gw1"}) == root


def test_probe_cache_key_isolates_plugin_and_env_config():
    base = _probe_cache_key({})
    assert _probe_cache_key({"QUEST_ENCRYPTION_KEY_FILE": "/tmp/worker0/key.json"}) == base
    assert _probe_cache_key({"QUEST_ENCRYPTION_KEY_FILE": "/tmp/worker1/key.json"}) == base

    with_plugins_a = _probe_cache_key({"QUEST_PLUGIN_PATH": "/plugins/a"})
    with_plugins_b = _probe_cache_key({"QUEST_PLUGIN_PATH": "/plugins/b"})
    with_env = _probe_cache_key({"QUEST_ENV": "local"})
    with_data = _probe_cache_key({"QUEST_DATA_DIR": "/tmp/data"})

    keys = {base, with_plugins_a, with_plugins_b, with_env, with_data}
    assert len(keys) == 5


def test_disk_cache_shared_across_workers_and_isolated_by_plugin_path(tmp_path):
    calls: list[str] = []

    def runner_for(tag: str):
        def _run() -> dict:
            calls.append(tag)
            return {"tag": tag, "routes": [["GET", f"/{tag}"]]}
        return _run

    # Worker 0 populates cache for default env.
    first = _load_cached_probe(tmp_path, env={}, runner=runner_for("default"), mem_cache={})
    # Worker 1 (fresh in-process cache) reads the on-disk cache without re-running.
    second = _load_cached_probe(tmp_path, env={}, runner=runner_for("default-2"), mem_cache={})
    assert first == second == {"tag": "default", "routes": [["GET", "/default"]]}
    assert calls == ["default"]

    # Different QUEST_PLUGIN_PATH gets its own cache entry and does not collide.
    out_of_tree = _load_cached_probe(
        tmp_path,
        env={"QUEST_PLUGIN_PATH": "/extra/plugins"},
        runner=runner_for("extra"),
        mem_cache={},
    )
    assert out_of_tree == {"tag": "extra", "routes": [["GET", "/extra"]]}
    assert calls == ["default", "extra"]

    # No stray temp files remain after atomic replace.
    assert not list(tmp_path.glob("*.tmp"))


def test_concurrent_workers_boot_only_once(tmp_path):
    n_workers = 4
    barrier = threading.Barrier(n_workers)
    calls = 0
    calls_lock = threading.Lock()

    def slow_runner() -> dict:
        nonlocal calls
        with calls_lock:
            calls += 1
        time.sleep(0.05)
        return {"booted_once": True}

    def worker() -> dict:
        barrier.wait(timeout=5)
        return _load_cached_probe(tmp_path, env={}, runner=slow_runner, mem_cache={})

    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        results = [f.result() for f in [pool.submit(worker) for _ in range(n_workers)]]

    assert calls == 1
    assert results == [{"booted_once": True}] * n_workers


def test_runner_failure_leaves_no_cache_file(tmp_path):
    def boom() -> dict:
        raise RuntimeError("import quest failed")

    with pytest.raises(RuntimeError, match="import quest failed"):
        _load_cached_probe(tmp_path, env={}, runner=boom, mem_cache={})

    assert not list(tmp_path.glob("quest_app_probe_*.json"))
    assert not list(tmp_path.glob("*.tmp"))

    # A subsequent call recovers cleanly once the runner succeeds.
    recovered = _load_cached_probe(tmp_path, env={}, runner=lambda: {"ok": True}, mem_cache={})
    assert recovered == {"ok": True}
