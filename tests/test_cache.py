import dataclasses
import json
import os
import time

import pytest
from qqrecipes import runner

from qqrbe import cache as qqcache, cli, executor, selftest
from qqrbe.errors import BackendUnavailable, BadRequest, InputRootMismatch, RemoteExecutionFailed
from qqrbe.executor import Executor


@pytest.fixture(autouse=True)
def pinned_image(monkeypatch):
    """Make the selftest cacheable, as on a GitHub-hosted runner."""
    monkeypatch.setenv("ImageOS", "ubuntu24")
    monkeypatch.setenv("ImageVersion", "20260928.1")


class Counting(Executor):
    def __init__(self, inner, backend=None):
        self.inner, self.runs = inner, 0
        self.backend = backend or inner.backend

    def execute(self, request, env):
        self.runs += 1
        return self.inner.execute(request, env)


class Down(Executor):
    backend = "github"

    def __init__(self, error):
        self.error = error

    def execute(self, request, env):
        raise self.error


def env(repo, tmp_path):
    return runner.Env(repo=repo, out=tmp_path / "out")


def test_rerun_is_a_reported_hit_that_restores_outputs(repo, tmp_path):
    inner = Counting(executor.load("local"))
    ex = qqcache.CachingExecutor(inner, qqcache.ActionCache(tmp_path / "cache"))
    req = selftest.request(repo)
    first = ex.execute(req, env(repo, tmp_path))
    (repo / selftest.OUTPUT).unlink()
    second = ex.execute(req, env(repo, tmp_path))
    assert first.details["cache"] == "miss" and second.details["cache"] == "hit"
    assert inner.runs == 1
    assert second.output_digests == first.output_digests and second.backend == "local"
    assert (repo / selftest.OUTPUT).is_file() and second.log.is_file() and second.junit.is_file()
    stats = json.loads((tmp_path / "cache" / "stats.json").read_text())
    assert stats["cache"] == {"hit": 1, "miss": 1, "uncacheable": 0}


def test_changed_input_misses(repo, tmp_path):
    ex = qqcache.CachingExecutor(executor.load("local"), qqcache.ActionCache(tmp_path / "cache"))
    ex.execute(selftest.request(repo), env(repo, tmp_path))
    (repo / selftest.FIXTURE).write_text("zebra\nant\n")
    assert ex.execute(selftest.request(repo), env(repo, tmp_path)).details["cache"] == "miss"


def test_stale_request_is_refused_not_served_from_cache(repo, tmp_path):
    ex = qqcache.CachingExecutor(executor.load("local"), qqcache.ActionCache(tmp_path / "cache"))
    req = selftest.request(repo)
    ex.execute(req, env(repo, tmp_path))
    (repo / selftest.FIXTURE).write_text("zebra\n")
    with pytest.raises(InputRootMismatch):
        ex.execute(req, env(repo, tmp_path))


def test_uncacheable_and_failed_actions_always_run(repo, tmp_path, monkeypatch):
    inner = Counting(executor.load("local"))
    ex = qqcache.CachingExecutor(inner, qqcache.ActionCache(tmp_path / "cache"))
    monkeypatch.delenv("ImageOS")
    ambient = selftest.request(repo)
    for _ in range(2):
        assert ex.execute(ambient, env(repo, tmp_path)).details["cache"] == "uncacheable"
    monkeypatch.setenv("ImageOS", "ubuntu24")
    req = selftest.request(repo)
    failing = dataclasses.replace(req, action=dataclasses.replace(req.action, argv=("sh", "-c", "exit 3")))
    for _ in range(2):
        assert ex.execute(failing, env(repo, tmp_path)).exit_code == 3
    assert inner.runs == 4


def test_missing_blobs_are_a_miss(repo, tmp_path):
    cache = qqcache.ActionCache(tmp_path / "cache")
    ex = qqcache.CachingExecutor(executor.load("local"), cache)
    req = selftest.request(repo)
    first = ex.execute(req, env(repo, tmp_path))
    for blob in (tmp_path / "cache" / "cas").iterdir():
        blob.unlink()
    assert ex.execute(req, env(repo, tmp_path)).details["cache"] == "miss"
    assert first.ok


@pytest.mark.parametrize("error", [BackendUnavailable("no token"), RemoteExecutionFailed("timed out")])
def test_fallback_is_typed_counted_and_reported(repo, tmp_path, error):
    stats = qqcache.Stats(tmp_path / "stats.json")
    warnings = []
    ex = qqcache.FallbackExecutor(Down(error), executor.load("local"), stats, warn=warnings.append)
    result = ex.execute(selftest.request(repo), env(repo, tmp_path))
    assert result.ok and result.backend == "local"
    assert result.details["fallback"] == {"from": "github", "reason": error.reason}
    assert "FALLBACK github->local" in warnings[0]
    saved = json.loads((tmp_path / "stats.json").read_text())
    assert saved["fallbacks"] == {"github->local": {error.reason: 1}}
    assert saved["events"][0]["action_digest"] == selftest.request(repo).action.digest()


def test_requests_that_would_fail_anywhere_do_not_fall_back(repo, tmp_path):
    stats = qqcache.Stats(tmp_path / "stats.json")
    ex = qqcache.FallbackExecutor(Down(BadRequest("bad")), executor.load("local"), stats)
    with pytest.raises(BadRequest):
        ex.execute(selftest.request(repo), env(repo, tmp_path))
    assert stats.data["fallbacks"] == {}


def test_cli_reports_hit_and_fallback_counts(repo, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("QQ_GITHUB_TOKEN", raising=False)
    base = ["--repo", str(repo), "--out", str(tmp_path / "out"), "--json"]
    assert cli.main(["selftest", *base]) == 0
    assert cli.main(["selftest", *base]) == 0
    second = json.loads(capsys.readouterr().out.split("\n}\n")[1] + "\n}")
    assert second["details"]["cache"] == "hit"
    assert cli.main(["selftest", "--backend", "github", "--fallback", "local", "--no-cache", *base]) == 0
    assert "FALLBACK github->local (backend-unavailable)" in capsys.readouterr().err
    assert cli.main(["stats", "--repo", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "cache: 1 hit, 1 miss" in out and "fallback github->local (backend-unavailable): 1" in out


def _cached(repo, tmp_path):
    cache = qqcache.ActionCache(tmp_path / "cache")
    ex = qqcache.CachingExecutor(executor.load("local"), cache)
    req = selftest.request(repo)
    first = ex.execute(req, env(repo, tmp_path))
    return cache, ex, req, first


def test_corrupt_blob_is_a_miss_not_a_poisoned_hit(repo, tmp_path):
    cache, ex, req, first = _cached(repo, tmp_path)
    blob = cache._cas(first.output_digests[selftest.OUTPUT])
    blob.write_text("POISON\n")
    again = ex.execute(req, env(repo, tmp_path))
    assert again.details["cache"] == "miss"
    assert (repo / selftest.OUTPUT).read_text() != "POISON\n"


def test_tampered_entry_cannot_write_outside_the_repo(repo, tmp_path):
    cache, ex, req, first = _cached(repo, tmp_path)
    ac = cache._ac(req.action.digest())
    entry = json.loads(ac.read_text())
    dg = entry["result"]["output_digests"].pop(selftest.OUTPUT)
    entry["result"]["output_digests"]["../../escaped.txt"] = dg
    ac.write_text(json.dumps(entry))
    assert ex.execute(req, env(repo, tmp_path)).details["cache"] == "miss"
    assert not (repo.parent.parent / "escaped.txt").exists()
    entry["result"]["output_digests"] = {selftest.OUTPUT: dg}
    entry["result"]["action_digest"] = "sha256:" + "0" * 64
    ac.write_text(json.dumps(entry))
    assert ex.execute(req, env(repo, tmp_path)).details["cache"] == "miss"


def test_hit_does_not_repeat_an_old_fallback(repo, tmp_path):
    cache = qqcache.ActionCache(tmp_path / "cache")
    fb = qqcache.FallbackExecutor(Down(BackendUnavailable("down")), executor.load("local"), cache.stats,
                                  warn=lambda m: None)
    ex = qqcache.CachingExecutor(fb, cache)
    req = selftest.request(repo)
    assert ex.execute(req, env(repo, tmp_path)).details["fallback"]["reason"] == "backend-unavailable"
    hit = ex.execute(req, env(repo, tmp_path))
    assert hit.details["cache"] == "hit" and "fallback" not in hit.details
    assert cache.stats.data["fallbacks"] == {"github->local": {"backend-unavailable": 1}}


def test_restore_does_not_write_through_a_symlink(repo, tmp_path_factory, tmp_path):
    cache, ex, req, first = _cached(repo, tmp_path)
    target = tmp_path_factory.mktemp("outside") / "target.txt"
    target.write_text("keep\n")
    out = repo / selftest.OUTPUT
    out.unlink()
    out.symlink_to(target)
    assert ex.execute(req, env(repo, tmp_path)).details["cache"] == "hit"
    assert target.read_text() == "keep\n" and not out.is_symlink()


@pytest.mark.parametrize("mutate", [
    lambda r: r.pop("backend"),
    lambda r: r.update(details=[]),
    lambda r: r.update(exit_code=3),
])
def test_malformed_or_failed_entry_is_a_miss(repo, tmp_path, mutate):
    cache, ex, req, first = _cached(repo, tmp_path)
    ac = cache._ac(req.action.digest())
    entry = json.loads(ac.read_text())
    mutate(entry["result"])
    ac.write_text(json.dumps(entry))
    again = ex.execute(req, env(repo, tmp_path))
    assert again.details["cache"] == "miss" and again.ok


def test_result_whose_output_is_missing_is_not_cached(repo, tmp_path):
    class Claims(Executor):
        backend = "github"

        def execute(self, request, env):
            return executor.ActionResult(request.action.digest(), "github", 0, 0.1,
                                         {selftest.OUTPUT: "sha256:" + "1" * 64})

    cache = qqcache.ActionCache(tmp_path / "cache")
    ex = qqcache.CachingExecutor(Claims(), cache)
    req = selftest.request(repo)
    assert ex.execute(req, env(repo, tmp_path)).details["cache"] == "miss"
    assert cache.lookup(req.action.digest()) is None


def test_fallback_on_a_result_without_its_files(repo, tmp_path):
    stats = qqcache.Stats(tmp_path / "stats.json")
    ex = qqcache.FallbackExecutor(Down(RemoteExecutionFailed("did not send the files")),
                                  executor.load("local"), stats, warn=lambda m: None)
    assert ex.execute(selftest.request(repo), env(repo, tmp_path)).ok
    assert stats.data["fallbacks"] == {"github->local": {"remote-execution-failed": 1}}


def test_prune_drops_old_entries_and_unused_blobs_and_keeps_the_rest(repo, tmp_path):
    cache, ex, req, first = _cached(repo, tmp_path)
    blobs = sorted(p.name for p in (cache.root / "cas").iterdir())
    (cache.root / "cas" / "stray.tmp1").write_text("left by an interrupted write")
    assert cache.prune(keep_days=14) == {"entries": 0, "blobs": 1}
    assert sorted(p.name for p in (cache.root / "cas").iterdir()) == blobs
    (repo / selftest.OUTPUT).unlink()
    assert ex.execute(req, env(repo, tmp_path)).details["cache"] == "hit"
    assert cache.prune(keep_days=14, now=time.time() + 15 * 86400) == {"entries": 1, "blobs": len(blobs)}
    assert not list((cache.root / "ac").iterdir()) and not list((cache.root / "cas").iterdir())
    assert ex.execute(req, env(repo, tmp_path)).details["cache"] == "miss"


def test_prune_drops_an_unreadable_entry(repo, tmp_path):
    cache, *_ = _cached(repo, tmp_path)
    entry = next((cache.root / "ac").iterdir())
    entry.write_text("{not json")
    assert cache.prune(keep_days=14)["entries"] == 1 and not entry.exists()
    assert not list((cache.root / "cas").iterdir())


def test_prune_of_a_missing_cache_does_nothing(tmp_path):
    assert qqcache.ActionCache(tmp_path / "none").prune(keep_days=1) == {"entries": 0, "blobs": 0}


def test_cli_min_hit_rate(repo, tmp_path, capsys):
    base = ["--repo", str(repo), "--out", str(tmp_path / "out"), "--cache", str(tmp_path / "c")]
    stats = ["stats", "--cache", str(tmp_path / "c")]
    assert cli.main([*stats, "--min-hit-rate", "90"]) == 1
    assert "no cacheable action ran" in capsys.readouterr().err
    assert cli.main(["selftest", *base]) == 0
    assert cli.main([*stats, "--min-hit-rate", "90"]) == 1
    assert "hit rate 0.0% is below 90%" in capsys.readouterr().err
    (tmp_path / "c" / "stats.json").unlink()  # what cache/restore does: counts are per job
    assert cli.main(["selftest", *base]) == 0
    assert cli.main([*stats, "--min-hit-rate", "90", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out[captured.out.rindex('{\n  "cache"'):])["cache"]["hit"] == 1
    assert "hit rate: 100.0%" in captured.err
    with pytest.raises(SystemExit):
        cli.main([*stats, "--min-hit-rate", "101"])


def test_cli_prune(repo, tmp_path, capsys):
    base = ["--repo", str(repo), "--out", str(tmp_path / "out"), "--cache", str(tmp_path / "c")]
    assert cli.main(["selftest", *base]) == 0
    capsys.readouterr()
    assert cli.main(["prune", "--cache", str(tmp_path / "c"), "--keep-days", "0"]) == 0
    assert capsys.readouterr().out.startswith("pruned: 1 entries,")
    with pytest.raises(SystemExit):
        cli.main(["prune", "--cache", str(tmp_path / "c"), "--keep-days", "-1"])


def test_entry_that_is_not_utf8_is_a_miss(repo, tmp_path):
    cache, ex, req, first = _cached(repo, tmp_path)
    next((cache.root / "ac").iterdir()).write_bytes(b"\xff\xfe not utf-8")
    assert ex.execute(req, env(repo, tmp_path)).details["cache"] == "miss"


class MakesExecutable(Executor):
    backend = "local"

    def __init__(self):
        self.inner = executor.load("local")

    def execute(self, request, env):
        result = self.inner.execute(request, env)
        (env.repo / selftest.OUTPUT).chmod(0o755)
        return result


def test_hit_keeps_the_executable_bit(repo, tmp_path):
    cache = qqcache.ActionCache(tmp_path / "cache")
    req = selftest.request(repo)
    qqcache.CachingExecutor(MakesExecutable(), cache).execute(req, env(repo, tmp_path))
    (repo / selftest.OUTPUT).unlink()
    hit = qqcache.CachingExecutor(executor.load("local"), cache).execute(req, env(repo, tmp_path))
    assert hit.details["cache"] == "hit" and (repo / selftest.OUTPUT).stat().st_mode & 0o111 == 0o111
    # A plain output stays plain.
    (repo / selftest.OUTPUT).unlink()
    cache2 = qqcache.ActionCache(tmp_path / "cache2")
    ex2 = qqcache.CachingExecutor(executor.load("local"), cache2)
    ex2.execute(req, env(repo, tmp_path))
    (repo / selftest.OUTPUT).unlink()
    assert ex2.execute(req, env(repo, tmp_path)).details["cache"] == "hit"
    assert (repo / selftest.OUTPUT).stat().st_mode & 0o111 == 0


def test_entry_naming_an_undeclared_executable_is_a_miss(repo, tmp_path):
    cache, ex, req, first = _cached(repo, tmp_path)
    path = next((cache.root / "ac").iterdir())
    entry = json.loads(path.read_text())
    entry["executable"] = ["../elsewhere"]
    path.write_text(json.dumps(entry))
    assert ex.execute(req, env(repo, tmp_path)).details["cache"] == "miss"


class Remote(Counting):
    def execute(self, request, env):
        return dataclasses.replace(super().execute(request, env), backend="github")


def test_remote_results_are_not_stored(repo, tmp_path):
    cache = qqcache.ActionCache(tmp_path / "cache")
    remote = Remote(executor.load("local"), backend="github")
    req = selftest.request(repo)
    ex = qqcache.CachingExecutor(remote, cache)
    ex.execute(req, env(repo, tmp_path))
    assert not (cache.root / "ac").exists() or not list((cache.root / "ac").iterdir())
    assert ex.execute(req, env(repo, tmp_path)).details["cache"] == "miss" and remote.runs == 2
