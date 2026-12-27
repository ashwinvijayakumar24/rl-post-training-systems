"""A local, process-level sandbox: good enough for research, weaker than a container.

Every call gets a fresh temporary working directory, a clean environment, resource
limits (set by ``prlimit``, or in the child before ``exec`` where that is missing), a wall-clock kill of the whole process
group, and output capped at a byte budget. Concurrency is bounded by a semaphore sized
to the CPU count, so many concurrent episodes queue instead of oversubscribing cores.

What each protection does, and where it holds (``LocalSandbox.capabilities`` reports
what the current machine actually enforces; it is probed, not assumed):

=====================  ===========================================  =================
protection             Linux                                        macOS
=====================  ===========================================  =================
wall-clock timeout     SIGKILL to the process group                 same
CPU time               RLIMIT_CPU (SIGXCPU, then SIGKILL)            same
memory                 RLIMIT_AS (allocation fails -> MemoryError)  NOT enforced:
                                                                    setrlimit(AS)
                                                                    is rejected
file size              RLIMIT_FSIZE (write fails with EFBIG)        same
process count          RLIMIT_NPROC (counts threads)                same (processes)
open files             RLIMIT_NOFILE                                same
core dumps             RLIMIT_CORE = 0                              same
clean environment      only PATH/LANG/HOME/TMPDIR + dead proxies    same
network                ``unshare --user --net`` if unprivileged     ``sandbox-exec``
                       user namespaces are allowed, else NONE       deny network*
writes outside workdir user + mount namespace: /storage, /home,     ``sandbox-exec``
                       /tmp, /var/tmp, /dev/shm hidden under empty  deny file-write*
                       tmpfs; only workdir bound back writable
reads of $HOME, repo   same namespace: hidden; only the Python      ``sandbox-exec``
                       install is bound back, read-only             deny file-read-data
=====================  ===========================================  =================

Known gaps, stated plainly so nobody over-trusts this:

- RLIMIT_NPROC: on Linux with user namespaces it is set inside the sandbox's own
  namespace (``prlimit``), where the kernel counts only that sandbox's processes, so the
  cap is exactly ``max_procs``. Elsewhere it counts *all* processes of the real user; we
  then set it to (the user's process count + ``max_procs`` per slot), the bound is
  approximate, and other work of the same user on the machine can exhaust it.
- A process that calls ``setsid()`` leaves the process group and survives the group
  kill. RLIMIT_CPU still ends it if it spins; a sleeping one lingers until it exits.
  Real tree tracking needs cgroups or a container.
- Without ``sandbox-exec`` or a network namespace, network is blocked only for code
  that honours the proxy variables (urllib, requests). Raw sockets still work, so the
  capability ``no_network`` is absent and callers must treat network as open.
- Linux filesystem isolation needs unprivileged user namespaces (the cluster allows them; the
  probe checks). It hides the usual user-data trees, not every path: system directories
  stay visible read-only (they are owned by real root, which the namespace cannot write
  as), and a site with user data somewhere else must add it to ``_LINUX_FS_SCRIPT``.
  Without namespaces there is no filesystem isolation; the grading harness still cannot
  be faked (hidden tests never touch the disk), but files could be damaged.
"""
from __future__ import annotations

import asyncio
import os
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import weakref
from functools import lru_cache
from pathlib import Path

from pts.sandbox.base import ExecLimits, ExecResult

MB = 1024 * 1024
DEAD_PROXY = "http://127.0.0.1:9"  # discard port: connections are refused immediately
_READ_CHUNK = 65536
_DRAIN_AFTER_EXIT_S = 1.0


# ---------------------------------------------------------------- probing (cached)

def _run_probe(argv: list[str], preexec=None) -> bool:
    try:
        r = subprocess.run(argv, preexec_fn=preexec, capture_output=True, timeout=10)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@lru_cache(maxsize=1)
def probe_capabilities() -> frozenset[str]:
    """Check, by trying them in a throwaway child, which protections this OS enforces."""
    caps = {"wall_timeout", "clean_env", "fresh_workdir", "output_cap"}

    def try_limit(res: int, value: int):
        def pre():
            resource.setrlimit(res, (value, value))
        return pre

    py = [sys.executable, "-c", "pass"]
    if _run_probe(py, try_limit(resource.RLIMIT_CPU, 30)):
        caps.add("cpu_limit")
    if _run_probe(py, try_limit(resource.RLIMIT_AS, 4096 * MB)):
        caps.add("memory_limit")
    if _run_probe(py, try_limit(resource.RLIMIT_FSIZE, 64 * MB)):
        caps.add("file_size_limit")
    n = _count_user_processes()
    if n is not None and _run_probe(py, try_limit(resource.RLIMIT_NPROC, n + 64)):
        caps.add("process_limit")
    if sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").exists():
        prof = _seatbelt_profile(os.path.realpath(tempfile.gettempdir()))
        if _run_probe(["/usr/bin/sandbox-exec", "-p", prof, *py]):
            caps |= {"no_network", "fs_write_isolation", "home_read_isolation"}
    elif sys.platform.startswith("linux") and shutil.which("unshare"):
        if _run_probe(_unshare_prefix() + ["true"]):
            caps.add("no_network")
            # filesystem isolation: the probe must run Python through the wrapper AND
            # fail to see the user's home
            wd = tempfile.mkdtemp(prefix="pts-probe-")
            try:
                home = os.path.realpath(os.path.expanduser("~"))
                # home must be gone or empty from inside, and the workdir writable
                check = (f"import os,sys; h={home!r}; "
                         f"hidden = not os.path.isdir(h) or not os.listdir(h); "
                         f"sys.exit(0 if hidden and os.access({wd!r}, os.W_OK) else 1)")
                if _run_probe(_linux_fs_prefix(wd) + [os.path.realpath(sys.executable), "-c", check]):
                    caps |= {"fs_write_isolation", "home_read_isolation"}
            finally:
                shutil.rmtree(wd, ignore_errors=True)
    return frozenset(caps)


_PRLIMIT = shutil.which("prlimit") if sys.platform.startswith("linux") else None


def _count_user_processes() -> int | None:
    """What RLIMIT_NPROC counts for our real uid: on Linux every thread (task), on
    macOS every process. Undercounting would make the cap fail all spawns."""
    uid = os.getuid()
    if sys.platform.startswith("linux"):
        n = 0
        for d in os.listdir("/proc"):
            if d.isdigit():
                try:
                    if os.stat(f"/proc/{d}").st_uid == uid:
                        n += len(os.listdir(f"/proc/{d}/task"))
                except OSError:
                    pass
        return n
    try:
        out = subprocess.run(["ps", "-U", str(uid), "-o", "pid="], capture_output=True,
                             text=True, timeout=5).stdout
        return len(out.split())
    except (OSError, subprocess.SubprocessError):
        return None


def _unshare_prefix() -> list[str]:
    # A new user namespace lets an unprivileged user create a network namespace,
    # which starts with only a down loopback interface: no route anywhere.
    return ["unshare", "--user", "--map-root-user", "--net", "--"]


# Linux filesystem isolation, run as root of a fresh user + mount namespace (unprivileged).
# $1 = workdir (stays writable); $2 = number of read-only paths; then those paths; then the
# command. Hidden trees are covered by empty tmpfs mounts, so user files can be neither
# read nor written; the workdir and the Python install are bind-mounted back first from a
# staging tmpfs. Everything is discarded when the namespace exits.
_LINUX_FS_SCRIPT = r"""
set -e
W=$1; N=$2; shift 2
S=/mnt
[ -d "$S" ] || S=/media
mount -t tmpfs -o size=1m,mode=755 pts-stage "$S"
mkdir "$S/w"; mount --bind "$W" "$S/w"
i=0; RO=""
while [ "$i" -lt "$N" ]; do
  p=$1; shift; i=$((i+1))
  [ -d "$p" ] || continue
  mkdir "$S/r$i"; mount --bind "$p" "$S/r$i"; mount -o remount,bind,ro "$S/r$i"
  RO="$RO $i:$p"
done
for d in /storage /home /tmp /var/tmp /dev/shm /scratch /nethome /hdd; do
  [ -d "$d" ] && mount -t tmpfs -o size=64m,mode=1777 pts-hide "$d" || true
done
mkdir -p "$W"; mount --bind "$S/w" "$W"
for e in $RO; do
  i=${e%%:*}; p=${e#*:}
  mkdir -p "$p"; mount --bind "$S/r$i" "$p"; mount -o remount,bind,ro "$p"
done
cd "$W"
exec "$@"
"""


def _python_dirs() -> list[str]:
    dirs = {os.path.realpath(p) for p in (sys.prefix, sys.base_prefix, sys.exec_prefix)}
    dirs.add(os.path.dirname(os.path.realpath(sys.executable)))
    # keep only the outermost of nested paths
    return sorted(d for d in dirs if not any(d != o and d.startswith(o + os.sep) for o in dirs))


def _linux_fs_prefix(workdir: str) -> list[str]:
    ro = _python_dirs()
    return ["unshare", "--user", "--map-root-user", "--net", "--mount", "--",
            "/bin/sh", "-c", _LINUX_FS_SCRIPT, "pts-sandbox", workdir, str(len(ro)), *ro]


def _seatbelt_profile(workdir: str) -> str:
    """macOS sandbox-exec profile: no network, writes only inside workdir, and no reads
    of file contents under $HOME or this repository (which may hold a .env with keys).

    Later rules win in Seatbelt, so the allows after the denies carve out exceptions.
    The Python install may live under $HOME (uv puts it there) and the venv lives in the
    repo, so their directories are re-allowed. Only ``file-read-data`` is denied:
    denying metadata too stops dyld from following the interpreter's symlinks.
    """
    home = os.path.realpath(os.path.expanduser("~"))
    repo = os.path.realpath(Path(__file__).resolve().parents[2])
    py_dirs = {os.path.realpath(p) for p in (sys.prefix, sys.base_prefix, sys.exec_prefix)}
    py_dirs.add(os.path.dirname(os.path.realpath(sys.executable)))
    allow_read = " ".join(f'(subpath "{_q(p)}")' for p in sorted(py_dirs | {workdir}))
    return (
        "(version 1)(allow default)"
        "(deny network*)"
        f'(deny file-read-data (subpath "{_q(home)}") (subpath "{_q(repo)}"))'
        f"(allow file-read-data {allow_read})"
        '(deny file-write* (subpath "/"))'
        f'(allow file-write* (subpath "{_q(workdir)}") (literal "/dev/null"))'
    )


def _q(path: str) -> str:
    return path.replace("\\", "\\\\").replace('"', '\\"')


# ---------------------------------------------------------------- child setup

def clean_env(workdir: str, network: bool) -> dict[str, str]:
    """A minimal environment: nothing from the parent, so no API keys or tokens leak."""
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": workdir,
        "TMPDIR": workdir,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
    }
    if not network:
        # Only stops proxy-aware clients; see the module docstring.
        for k in ("http_proxy", "https_proxy", "ftp_proxy", "all_proxy"):
            env[k] = env[k.upper()] = DEAD_PROXY
        env["no_proxy"] = env["NO_PROXY"] = ""
    return env


def _limit_plan(limits: ExecLimits, nproc_cap: int | None) -> list[tuple[int, tuple[int, int]]]:
    """(rlimit, (soft, hard)) pairs. Hard limits are lowered together with soft ones so
    the untrusted code cannot raise them back."""
    cpu = max(1, int(limits.cpu_s + 0.999))
    plan = [
        (resource.RLIMIT_CPU, (cpu, cpu + 1)),
        (resource.RLIMIT_AS, (limits.memory_mb * MB,) * 2),
        (resource.RLIMIT_FSIZE, (limits.max_file_bytes,) * 2),
        (resource.RLIMIT_NOFILE, (limits.max_open_files,) * 2),
        (resource.RLIMIT_CORE, (0, 0)),
    ]
    if nproc_cap is not None:
        plan.append((resource.RLIMIT_NPROC, (nproc_cap, nproc_cap)))
    return plan


_PRLIMIT_FLAGS = {resource.RLIMIT_CPU: "cpu", resource.RLIMIT_AS: "as", resource.RLIMIT_FSIZE: "fsize",
                  resource.RLIMIT_NOFILE: "nofile", resource.RLIMIT_CORE: "core", resource.RLIMIT_NPROC: "nproc"}


def _prlimit_prefix(limits: ExecLimits, nproc_cap: int | None) -> list[str]:
    """Set the limits with the ``prlimit`` tool as the first link of the exec chain.

    This replaces ``preexec_fn`` on Linux. With a ``preexec_fn`` Python cannot use
    vfork: it does a full fork(), which copies the parent's page tables, on the event
    loop's thread. The parent here can be the RL trainer, so the cost per launch grows
    with the trainer's memory. Limits are clipped to our own hard limits, because
    ``prlimit`` exits with an error when asked to raise one."""
    flags = []
    for res, (soft, hard) in _limit_plan(limits, nproc_cap):
        have = resource.getrlimit(res)[1]
        if have != resource.RLIM_INFINITY:
            soft, hard = min(soft, have), min(hard, have)
        flags.append(f"--{_PRLIMIT_FLAGS[res]}={soft}:{hard}")
    return [_PRLIMIT, *flags, "--"]


def _limit_setter(limits: ExecLimits, nproc_cap: int | None):
    """Build the preexec_fn, where ``prlimit`` does not exist (macOS). Runs in the child
    after fork, before exec. Each limit is guarded: macOS rejects RLIMIT_AS, and a
    failure here must not stop the child from starting (``capabilities`` reports the gap).
    """
    plan = _limit_plan(limits, nproc_cap)

    def pre():
        for res, val in plan:
            try:
                resource.setrlimit(res, val)
            except (ValueError, OSError):
                pass

    return pre


def _write_files(workdir: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        p = Path(rel)
        if p.is_absolute() or ".." in p.parts:
            raise ValueError(f"sandbox file path must be relative and inside workdir: {rel!r}")
        dest = workdir / p
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content)


def _kill_group(pgid: int, rounds: int = 5) -> None:
    """SIGKILL the whole group, repeatedly, so children forked mid-kill also die."""
    for _ in range(rounds):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(0.02)


class _Capture:
    """First ``cap`` bytes of a stream; kept even if the reading task is cancelled."""

    def __init__(self, cap: int):
        self.cap = cap
        self.buf = bytearray()
        self.truncated = False

    async def drain(self, stream: asyncio.StreamReader) -> None:
        # Keep reading after the cap and discard, so the child never blocks on a full pipe.
        while True:
            chunk = await stream.read(_READ_CHUNK)
            if not chunk:
                return
            room = self.cap - len(self.buf)
            if room > 0:
                self.buf += chunk[:room]
            if len(chunk) > max(room, 0):
                self.truncated = True


# ---------------------------------------------------------------- the sandbox

class LocalSandbox:
    """Subprocess sandbox. See the module docstring for what it does and does not stop."""

    def __init__(self, max_concurrency: int | None = None, root: str | None = None,
                 keep_workdirs: bool = False, use_os_isolation: bool = True):
        self.max_concurrency = max_concurrency or os.cpu_count() or 4
        self.root = root
        self.keep_workdirs = keep_workdirs
        self.use_os_isolation = use_os_isolation
        self._sems: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self._nproc_base: int | None = None
        self._nproc_at = 0.0

    @property
    def capabilities(self) -> set[str]:
        caps = set(probe_capabilities())
        if not self.use_os_isolation:
            caps -= {"no_network", "fs_write_isolation", "home_read_isolation"}
        return caps

    def _sem(self) -> asyncio.Semaphore:
        # One semaphore per event loop: a semaphore bound to a closed loop would break
        # callers that use asyncio.run more than once with the same sandbox.
        loop = asyncio.get_running_loop()
        if loop not in self._sems:
            self._sems[loop] = asyncio.Semaphore(self.max_concurrency)
        return self._sems[loop]

    def _nproc_cap(self, limits: ExecLimits) -> int | None:
        """RLIMIT_NPROC counts every process (on Linux, thread) of the user, so a cap of
        "current count + max_procs" per run makes concurrent sandboxes compete for one
        small headroom and healthy code fails to spawn (seen in the M5 benchmark: 77%
        reference pass rate at 10 slots vs 100% at 1). Instead the cap is a baseline
        count taken outside the sandbox's own runs, plus max_procs for every concurrency
        slot. A fork bomb is still bounded, at the cost of being able to use idle slots'
        headroom. The baseline is refreshed at most every 10 s (one ``ps`` per refresh
        on macOS instead of one per run)."""
        if "process_limit" not in self.capabilities:
            return None
        now = time.monotonic()
        if self._nproc_base is None or now - self._nproc_at > 10.0:
            n = _count_user_processes()
            if n is None:
                return None
            # processes our own running sandboxes hold are not part of the baseline
            in_use = self.max_concurrency - self._sem()._value
            base = max(0, n - in_use * limits.max_procs) if self._nproc_base is not None else n
            self._nproc_base, self._nproc_at = base, now
        return self._nproc_base + limits.max_procs * self.max_concurrency

    def _wrap(self, cmd: list[str], workdir: str, limits: ExecLimits) -> list[str]:
        caps = self.capabilities
        if limits.network or "no_network" not in caps:
            return cmd
        if sys.platform == "darwin":
            return ["/usr/bin/sandbox-exec", "-p", _seatbelt_profile(workdir), *cmd]
        if "fs_write_isolation" in caps:
            # inside the namespace only the real path of the interpreter exists
            if cmd and cmd[0] == sys.executable:
                cmd = [os.path.realpath(sys.executable), *cmd[1:]]
            return _linux_fs_prefix(workdir) + cmd
        return _unshare_prefix() + cmd

    async def run(self, files: dict[str, str], cmd: list[str], limits: ExecLimits,
                  stdin: str | None = None) -> ExecResult:
        async with self._sem():
            workdir = os.path.realpath(tempfile.mkdtemp(prefix="pts-sbx-", dir=self.root))
            try:
                _write_files(Path(workdir), files)
                return await self._run_in(workdir, cmd, limits, stdin)
            finally:
                if not self.keep_workdirs:
                    shutil.rmtree(workdir, ignore_errors=True)

    def _in_userns(self, limits: ExecLimits) -> bool:
        """The command runs in a fresh user namespace (Linux ``unshare`` paths)."""
        return (sys.platform.startswith("linux") and not limits.network
                and "no_network" in self.capabilities)

    async def _run_in(self, workdir: str, cmd: list[str], limits: ExecLimits,
                      stdin: str | None) -> ExecResult:
        if self._in_userns(limits) and "process_limit" in self.capabilities and _PRLIMIT:
            # Since Linux 5.14 RLIMIT_NPROC is counted per user namespace. Set inside the
            # sandbox's own namespace, the cap counts only the sandbox's processes; set
            # outside (the fallback below), it counts every thread the user runs on the
            # node, and vLLM or another job of ours on the same node exhausted it: 1242
            # grading runs failed with "fork: Resource temporarily unavailable" in the
            # M6 diagnostic of 2026-12-14. Checked on the cluster (kernel 5.14): with 35 of our
            # tasks already running, a cap of 6 inside a namespace still ran 3 children.
            nproc = None
            if cmd and cmd[0] == sys.executable:  # only the real path exists in the namespace
                cmd = [os.path.realpath(sys.executable), *cmd[1:]]
            cmd = [_PRLIMIT, f"--nproc={limits.max_procs}:{limits.max_procs}", "--", *cmd]
        else:
            nproc = self._nproc_cap(limits)
        argv = self._wrap(cmd, workdir, limits)
        preexec = None
        if _PRLIMIT:
            argv = _prlimit_prefix(limits, nproc) + argv
        else:
            preexec = _limit_setter(limits, nproc)
        t0 = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=workdir,
                env=clean_env(workdir, limits.network),
                start_new_session=True,  # own process group, so we can kill the tree
                preexec_fn=preexec,
            )
        except (OSError, subprocess.SubprocessError) as e:
            return ExecResult(None, False, "", f"sandbox failed to start: {e}", time.monotonic() - t0)

        pgid = proc.pid
        out_cap, err_cap = _Capture(limits.max_output_bytes), _Capture(limits.max_output_bytes)
        readers = [asyncio.create_task(out_cap.drain(proc.stdout)),
                   asyncio.create_task(err_cap.drain(proc.stderr))]
        if stdin is not None:
            try:
                proc.stdin.write(stdin.encode())
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                proc.stdin.close()

        timed_out = False
        try:
            await asyncio.wait_for(proc.wait(), timeout=limits.wall_s)
        except TimeoutError:
            timed_out = True
        except asyncio.CancelledError:  # caller gave up: never leave the tree running
            _kill_group(pgid)
            for t in readers:
                t.cancel()
            raise
        # Always kill the group: the main process may have exited and left children.
        await asyncio.to_thread(_kill_group, pgid)
        if timed_out:
            await proc.wait()
        wall = time.monotonic() - t0

        # A child that escaped the group (setsid) could hold the pipes open forever;
        # give the readers a short grace period, then give up on them.
        _, pending = await asyncio.wait(readers, timeout=_DRAIN_AFTER_EXIT_S)
        for t in pending:
            t.cancel()
        return ExecResult(
            exit_code=proc.returncode,
            timed_out=timed_out,
            stdout=out_cap.buf.decode(errors="replace"),
            stderr=err_cap.buf.decode(errors="replace"),
            wall_s=wall,
            stdout_truncated=out_cap.truncated or bool(pending),
            stderr_truncated=err_cap.truncated or bool(pending),
        )

    async def close(self) -> None:
        return None
