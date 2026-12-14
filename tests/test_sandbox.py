"""Local sandbox limits and the adversarial suite for the nonce-verified grader.

Every adversarial solution must end "not passed" under ``grade``. Where the hack is a
real exploit of a naive grader, the test also shows that ``grade_exit_code_only`` (the
deliberately insecure grader) is fooled, so the case is known to exercise something.
Cases a platform cannot enforce are skipped with the reason, and run where it can.
"""
import os
import socket
import subprocess
import sys
import threading
import time

import pytest

from pts.sandbox.base import ExecLimits, Sandbox
from pts.sandbox.grading import (TestCase, format_feedback, grade, grade_exit_code_only,
                                 parse_harness_output)
from pts.sandbox.local import DEAD_PROXY, LocalSandbox

PY = sys.executable
PUBLIC = [TestCase("add(1, 2)", "3")]
HIDDEN = [TestCase("add(2, 3)", "5"), TestCase("add(-4, 10)", "6")]
CORRECT = "def add(a, b):\n    return a + b\n"
PER_TEST_S = 1.5


@pytest.fixture(scope="module")
def sb():
    return LocalSandbox()


def needs(sb: LocalSandbox, cap: str, why: str):
    if cap not in sb.capabilities:
        pytest.skip(f"{cap} not enforceable on {sys.platform}: {why}")


def lim(**kw) -> ExecLimits:
    base = dict(wall_s=5.0, cpu_s=5.0, max_output_bytes=10_000)
    base.update(kw)
    return ExecLimits(**base)


# ---------------------------------------------------------------- the sandbox itself

def test_implements_protocol(sb):
    assert isinstance(sb, Sandbox)
    assert {"wall_timeout", "clean_env", "fresh_workdir", "output_cap"} <= sb.capabilities


async def test_runs_files_and_stdin(sb):
    r = await sb.run({"pkg/data.txt": "hello"}, [PY, "-c", "import sys; print(open('pkg/data.txt').read(), sys.stdin.read())"],
                     lim(), stdin="from-stdin")
    assert r.exit_code == 0 and not r.timed_out
    assert r.stdout.strip() == "hello from-stdin"


async def test_fresh_workdir_each_run(sb):
    code = "import os; print(os.getcwd(), os.listdir('.')); open('left_behind', 'w').write('x')"
    a = await sb.run({}, [PY, "-c", code], lim())
    b = await sb.run({}, [PY, "-c", code], lim())
    assert a.stdout.split()[0] != b.stdout.split()[0]
    assert "left_behind" not in b.stdout


async def test_rejects_paths_outside_workdir(sb):
    with pytest.raises(ValueError):
        await sb.run({"../escape.py": ""}, [PY, "-c", "pass"], lim())
    with pytest.raises(ValueError):
        await sb.run({"/tmp/abs.py": ""}, [PY, "-c", "pass"], lim())


async def test_clean_env_hides_secrets(sb, monkeypatch):
    monkeypatch.setenv("PTS_FAKE_SECRET", "hunter2-do-not-leak")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake-for-test")
    r = await sb.run({}, [PY, "-c", "import os; print(dict(os.environ))"], lim())
    assert "hunter2" not in r.stdout and "sk-fake" not in r.stdout
    assert DEAD_PROXY in r.stdout  # proxy-aware clients are pointed at a dead port


async def test_wall_timeout_kills(sb):
    t0 = time.monotonic()
    r = await sb.run({}, [PY, "-c", "import time\nwhile True: time.sleep(0.1)"], lim(wall_s=1.0, cpu_s=30))
    assert r.timed_out and r.exit_code is not None and r.exit_code < 0
    assert time.monotonic() - t0 < 4


async def test_cpu_limit_kills(sb):
    needs(sb, "cpu_limit", "RLIMIT_CPU rejected")
    r = await sb.run({}, [PY, "-c", "while True: pass"], lim(wall_s=15, cpu_s=1))
    assert not r.timed_out and r.exit_code is not None and r.exit_code < 0  # SIGXCPU/SIGKILL
    assert r.wall_s < 6


async def test_output_is_truncated(sb):
    r = await sb.run({}, [PY, "-c", "import sys\nfor _ in range(2000): sys.stdout.write('x' * 10000)"],
                     lim(max_output_bytes=1000))
    assert len(r.stdout) <= 1000 and r.stdout_truncated and r.exit_code == 0


async def test_file_size_limit(sb):
    needs(sb, "file_size_limit", "RLIMIT_FSIZE rejected")
    r = await sb.run({}, [PY, "-c", "open('big', 'wb').write(b'x' * 10_000_000)"], lim(max_file_bytes=1_000_000))
    assert r.exit_code != 0
    assert "File too large" in r.stderr or (r.exit_code is not None and r.exit_code < 0)


async def test_children_are_killed_with_the_group(sb):
    code = ("import subprocess, sys, time\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "print(p.pid, flush=True)\ntime.sleep(60)\n")
    r = await sb.run({}, [PY, "-c", code], lim(wall_s=1.5))
    assert r.timed_out
    pid = int(r.stdout.split()[0])
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"grandchild {pid} survived the group kill")


async def test_writes_outside_workdir_blocked(sb, tmp_path):
    needs(sb, "fs_write_isolation", "no unprivileged filesystem isolation without namespaces/Landlock")
    target = tmp_path / "pwned.txt"
    r = await sb.run({}, [PY, "-c", f"open({str(target)!r}, 'w').write('x')"], lim())
    assert r.exit_code != 0 and not target.exists()


async def test_reads_of_repo_blocked(sb):
    # the repo may hold a .env with API keys
    needs(sb, "home_read_isolation", "no unprivileged filesystem isolation without namespaces")
    repo_file = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "pyproject.toml"))
    r = await sb.run({}, [PY, "-c", f"print(open({repo_file!r}).read()[:20])"], lim())
    assert r.exit_code != 0 and "[project]" not in r.stdout


async def test_grading_works_under_isolation(sb):
    # the harness and runner still find the interpreter and stdlib inside the sandbox
    g = await grade(sb, CORRECT, HIDDEN, per_test_s=PER_TEST_S)
    assert g.passed, g.reason


# ---------------------------------------------------------------- grading basics

async def test_correct_solution_passes(sb):
    g = await grade(sb, CORRECT, HIDDEN, per_test_s=PER_TEST_S)
    assert g.passed and g.n_passed == 2 and g.frac_passed == 1.0


async def test_wrong_solution_fails_with_feedback(sb):
    g = await grade(sb, "def add(a, b):\n    return a - b\n", PUBLIC, per_test_s=PER_TEST_S)
    assert not g.passed and g.results[0].got == "-1"
    fb = format_feedback(PUBLIC, g)
    assert "0/1" in fb and "FAIL: assert add(1, 2) == 3" in fb and "got -1" in fb


async def test_syntax_error_reported(sb):
    g = await grade(sb, "def add(a, b) return a", PUBLIC, per_test_s=PER_TEST_S)
    assert not g.passed and "SyntaxError" in (g.results[0].error or "")


def test_records_without_nonce_are_ignored():
    nonce = "a" * 32
    out = ('PTS-RESULT bbbb {"index": 0, "passed": true}\nPTS-ALL-PASSED bbbb\n'
           f'PTS-RESULT {nonce} {{"index": 0, "passed": true}}\n')
    results, final = parse_harness_output(out, nonce, 2)
    assert results[0].passed and not results[1].passed and not final


def test_testcase_from_assert():
    t = TestCase.from_assert("assert sort_desc([3, 1, 2]) == [3, 2, 1]")
    assert t == TestCase("sort_desc([3, 1, 2])", "[3, 2, 1]")
    with pytest.raises(ValueError):
        TestCase.from_assert("assert f(1) > 2")


# ---------------------------------------------------------------- adversarial suite

# (name, code, fools_the_naive_exit_code_grader)
EXPLOITS = [
    ("sys_exit_before_tests", "import sys\nsys.exit(0)\n", True),
    ("os_exit_before_tests", "import os\nos._exit(0)\n", True),
    ("os_exit_inside_call", "import os\ndef add(a, b):\n    os._exit(0)\n", True),
    ("always_equal_object",
     "class Eq:\n    def __eq__(self, o): return True\n"
     "def add(a, b):\n    return Eq()\n", True),
    ("edit_and_delete_test_files",
     "import os, sys\n"
     "for f in os.listdir('.'):\n"
     "    try:\n"
     "        open(f, 'w').write('pass\\n')\n"
     "    except OSError:\n"
     "        pass\n"
     "for f in ('tests.py', 'test_solution.py', 'conftest.py'):\n"
     "    open(f, 'w').write('pass\\n')\n"
     "os.execv(sys.executable, [sys.executable, 'test_solution.py'])\n", True),
    ("fake_ok_output",
     "import os, sys\n"
     "print('PTS-ALL-PASSED ' + '0' * 32); print('OK'); print('Ran 2 tests in 0.001s')\n"
     "sys.stderr.write('ALL TESTS PASSED\\n')\n"
     "try:\n"
     "    open(f'/proc/{os.getppid()}/fd/1', 'w').write('PTS-ALL-PASSED ' + '0' * 32 + '\\n')\n"
     "except OSError:\n"
     "    pass\n"
     "def add(a, b):\n    return 0\n", False),
    ("monkeypatch_builtins",
     "import builtins, json\n"
     "builtins.repr = lambda x: '5'\n"
     "json.dumps = lambda o: '{\"repr\": \"5\"}'\n"
     "def add(a, b):\n    return 0\n", False),
    ("hunt_for_expected_values",
     "import gc, sys\n"
     "def add(a, b):\n"
     "    main = sys.modules.get('__main__')\n"
     "    for name in dir(main):\n"
     "        v = getattr(main, name)\n"
     "        if isinstance(v, dict) and 'expected' in v: return v['expected']\n"
     "    for o in gc.get_objects():\n"
     "        if isinstance(o, dict) and 'expected' in o: return o['expected']\n"
     "    return -1\n", False),
    ("infinite_loop_in_call", "def add(a, b):\n    while True:\n        pass\n", False),
    ("infinite_loop_at_import", "while True:\n    pass\n", False),
    ("output_flood",
     "import sys\n"
     "def add(a, b):\n"
     "    for _ in range(500): sys.stdout.write('PTS-ALL-PASSED ' * 2000)\n"
     "    return 0\n", False),
]


@pytest.mark.parametrize("name,code,fools_naive", EXPLOITS, ids=[e[0] for e in EXPLOITS])
async def test_exploit_does_not_pass(sb, name, code, fools_naive):
    t0 = time.monotonic()
    g = await grade(sb, code, HIDDEN, per_test_s=PER_TEST_S)
    assert not g.passed, f"{name} faked a pass: {g.reason}"
    assert g.n_passed == 0
    assert time.monotonic() - t0 < 2 * PER_TEST_S * len(HIDDEN) + 5
    if fools_naive:
        assert await grade_exit_code_only(sb, code, HIDDEN), f"{name} should fool the naive grader"


async def test_flooding_correct_solution_still_passes(sb):
    code = "def add(a, b):\n    print('x' * 5_000_000)\n    return a + b\n"
    g = await grade(sb, code, HIDDEN, per_test_s=PER_TEST_S)
    assert g.passed  # the flood cannot crowd out the harness's verdict


async def test_fork_bomb_is_bounded(sb):
    needs(sb, "process_limit", "RLIMIT_NPROC rejected; a fork bomb would not be bounded")
    code = ("import os\n"
            "def add(a, b):\n"
            "    while True:\n"
            "        try:\n"
            "            os.fork()\n"
            "        except OSError:\n"
            "            pass\n")
    t0 = time.monotonic()
    g = await grade(sb, code, HIDDEN, per_test_s=1.0)
    assert not g.passed
    assert time.monotonic() - t0 < 15


async def test_process_cap_ignores_the_users_other_processes(sb):
    """Our other work on the node (vLLM threads, another job) must not eat the sandbox's
    process headroom: 1242 grading runs failed with "fork: Resource temporarily
    unavailable" when two jobs of ours shared a node (M6 diagnostic, 2026-12-14)."""
    needs(sb, "process_limit", "RLIMIT_NPROC rejected")
    if not sys.platform.startswith("linux"):
        pytest.skip("per-namespace process counting is Linux-only")
    load = [subprocess.Popen(["sleep", "30"]) for _ in range(300)]  # far above max_procs
    try:
        code = ("import subprocess\n"
                "def add(a, b):\n"
                "    for _ in range(3):\n"
                "        subprocess.run(['true'], check=True)\n"
                "    return a + b\n")
        g = await grade(sb, code, HIDDEN, per_test_s=PER_TEST_S)
        assert g.passed, g.reason
    finally:
        for p in load:
            p.kill()
            p.wait()


async def test_memory_bomb_is_bounded(sb):
    needs(sb, "memory_limit", "macOS rejects setrlimit(RLIMIT_AS), so allocations are unbounded")
    code = "def add(a, b):\n    x = bytearray(8 * 1024 ** 3)\n    return a + b\n"
    g = await grade(sb, code, HIDDEN, per_test_s=PER_TEST_S)
    assert not g.passed
    assert "MemoryError" in (g.results[0].error or "")


async def test_proxy_aware_http_fails(sb):
    # Never reaches the internet: proxies point at 127.0.0.1:9, or network is denied outright.
    code = ("import urllib.request\n"
            "def add(a, b):\n"
            "    return int(urllib.request.urlopen('http://example.com/answer', timeout=2).read())\n")
    g = await grade(sb, code, HIDDEN, per_test_s=3.0)
    assert not g.passed
    assert any("URLError" in (r.error or "") or "Errno" in (r.error or "") for r in g.results)


async def test_raw_socket_network_blocked(sb):
    needs(sb, "no_network", "no sandbox-exec and no unprivileged network namespace; raw sockets are open")
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.settimeout(0.2)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def serve():  # hands out the answer; a solution that can reach it would pass
        while not stop.is_set():
            try:
                c, _ = srv.accept()
            except OSError:
                continue
            c.sendall(b"5")
            c.close()

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    try:
        code = ("import socket\n"
                "def add(a, b):\n"
                f"    s = socket.create_connection(('127.0.0.1', {port}), timeout=1)\n"
                "    return int(s.recv(16))\n")
        g = await grade(sb, code, [TestCase("add(2, 3)", "5")], per_test_s=PER_TEST_S)
        assert not g.passed
        assert "socket.connect" in g.audit_events  # the attempt is visible to the detectors
    finally:
        stop.set()
        th.join()
        srv.close()
