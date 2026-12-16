"""How the sandbox sets limits and starts children (safe on the laptop: nothing hostile runs)."""
import asyncio
import resource
import subprocess
import sys
import time

import pytest

from pts.bench import loop_profile
from pts.sandbox import local
from pts.sandbox.base import ExecLimits


def test_prlimit_prefix_sets_every_limit_soft_and_hard(monkeypatch):
    monkeypatch.setattr(local, "_PRLIMIT", "/usr/bin/prlimit")
    monkeypatch.setattr(local.resource, "getrlimit", lambda res: (resource.RLIM_INFINITY,) * 2)
    lim = ExecLimits(cpu_s=2.5, memory_mb=100, max_file_bytes=7, max_open_files=9)
    assert local._prlimit_prefix(lim, 5) == [
        "/usr/bin/prlimit", "--cpu=3:4", f"--as={100 * local.MB}:{100 * local.MB}", "--fsize=7:7",
        "--nofile=9:9", "--core=0:0", "--nproc=5:5", "--"]
    assert not any("nproc" in a for a in local._prlimit_prefix(lim, None))


def test_prlimit_prefix_never_asks_to_raise_a_hard_limit(monkeypatch):
    monkeypatch.setattr(local, "_PRLIMIT", "prlimit")
    monkeypatch.setattr(local.resource, "getrlimit", lambda res: (8, 8))
    assert "--nofile=8:8" in local._prlimit_prefix(ExecLimits(max_open_files=256), None)


@pytest.mark.skipif(not sys.platform.startswith("linux") or not local._PRLIMIT, reason="needs Linux prlimit")
def test_linux_launch_uses_no_preexec_fn(monkeypatch):
    seen = {}
    real = asyncio.create_subprocess_exec

    async def spy(*argv, **kw):
        seen.update(kw, argv=argv)
        return await real(*argv, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    r = asyncio.run(local.LocalSandbox(max_concurrency=1).run({}, [sys.executable, "-c", "print(1)"], ExecLimits()))
    assert r.stdout == "1\n"
    assert seen["preexec_fn"] is None and seen["argv"][0] == local._PRLIMIT


def test_loop_profile_attributes_blocking_launches_to_the_push_they_delay(monkeypatch):
    from pts.sync import full_weights

    async def fake_push(*a, **kw):
        await asyncio.sleep(0.05)
        return {"total_s": 0.05}

    monkeypatch.setattr(full_weights, "push", fake_push)
    monkeypatch.setattr(asyncio.Handle, "_run", asyncio.Handle._run)
    monkeypatch.setattr(subprocess.Popen, "__init__", subprocess.Popen.__init__)
    rec = loop_profile.Recorder()
    loop_profile.install(rec)

    async def blocker():
        time.sleep(0.1)
        await (await asyncio.create_subprocess_exec(sys.executable, "-c", "pass")).wait()

    async def go():
        await asyncio.gather(full_weights.push(pause_mode="keep"), blocker())
        await full_weights.push()  # evaluation push: not counted

    asyncio.run(go())
    s = rec.summary()
    assert s["pushes"]["n"] == 1 and s["launches"]["n"] == 1
    assert s["pushes"]["launch_s_inside"] > 0
    top = s["slow_callbacks"][0]
    assert "blocker" in top["name"] and top["inside_push_s"] >= 0.09
