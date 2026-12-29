"""Base-model pass rates on the code train split, for the 10-70% training filter (DESIGN.md 5.2).

Runs the base model over every training problem (minus canary sources) with G sampled
episodes each, through exactly the protocol the trainer uses (``agentic.*`` from the
same config, multi-turn by default), and grades every episode honestly. One GPU job:
one vLLM server on the job's GPU 0, the sandbox on the job's CPUs.

Outputs in ``--out``:

- ``pass_rates.jsonl``: one line per problem, appended as each finishes:
  ``id, n, passes, pass_rate, invalid_kinds, submitted, valid_protocol, turns_mean,
  tool_calls_mean`` (``invalid_kinds``: why episodes broke the protocol, see below).
  The trainer reads it through ``data.pass_rate_file`` and keeps problems with
  ``keep_band[0] <= pass_rate <= keep_band[1]``. A rerun skips ids already in the file,
  so a preempted job resumes where it stopped.
- ``summary.json``: problem count, how many fall inside the band, the histogram of
  passes out of G, the protocol-validity and submit rates (DESIGN.md 5.2's "fewer than half
  of episodes produce a valid action sequence" trigger for an SFT warm-up), tool-wait
  share, and throughput.

    python -m pts.bench.m6_filter --config configs/code_multi.yaml --out results/m6/filter
    python -m pts.bench.m6_filter --config configs/code_multi.yaml --out /tmp/f --limit 32 --samples 4
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections import Counter
from pathlib import Path

import numpy as np

from pts.config import load_config


def invalid_kinds(infos) -> dict:
    """Why episodes were not protocol-valid, counted over turns and episodes:

    - ``no_tag``: a reply without <run_tests/> or <submit/>
    - ``no_code``: an action with no fenced code block
    - ``out_of_runs``: asked to run tests after the budget was spent
    - ``truncated``: a turn hit the token limit (engine finish "length")
    - ``no_submit``: the episode ended (turns or context) without submitting
    """
    c = Counter()
    for i in infos:
        for m in i.get("messages") or []:
            if m.get("role") != "user":
                continue
            t = m.get("content", "")
            if t.startswith("Invalid action: no action tag"):
                c["no_tag"] += 1
            elif t.startswith("Invalid action: no ```python"):
                c["no_code"] += 1
            elif t.startswith("No test runs left"):
                c["out_of_runs"] += 1
        c["truncated"] += sum(r == "length" for r in i.get("turn_finish_reasons") or [])
        c["no_submit"] += not i.get("submitted")
    return dict(c)


def problem_line(row_id: str, trajs) -> dict:
    from pts.train.code_task import valid_protocol

    infos = [t.info for t in trajs]
    n = len(infos)
    passes = sum(bool(i["hidden_passed"]) for i in infos)
    return {"id": row_id, "n": n, "passes": passes, "pass_rate": passes / n, "invalid_kinds": invalid_kinds(infos),
            "submitted": sum(bool(i["submitted"]) for i in infos),
            "valid_protocol": sum(valid_protocol(i) for i in infos),
            "harness_errors": sum(int(i.get("harness_errors", 0)) for i in infos),
            "turns_mean": float(np.mean([i["n_turns"] for i in infos])),
            "tool_calls_mean": float(np.mean([i["tool_calls"] for i in infos])),
            "gen_s": float(sum(i["gen_s"] for i in infos)), "tool_wait_s": float(sum(i["tool_wait_s"] for i in infos))}


def summarize_lines(lines: list[dict], band: tuple[float, float], samples: int) -> dict:
    lo, hi = band
    n_ep = sum(x["n"] for x in lines) or 1
    gen, tool = sum(x["gen_s"] for x in lines), sum(x["tool_wait_s"] for x in lines)
    hist = Counter(x["passes"] for x in lines if x["n"] == samples)
    return {
        "problems": len(lines), "episodes": n_ep, "samples_per_problem": samples, "band": [lo, hi],
        "in_band": sum(lo <= x["pass_rate"] <= hi for x in lines),
        "all_fail": sum(x["passes"] == 0 for x in lines),
        "all_pass": sum(x["passes"] == x["n"] for x in lines),
        "pass_rate_mean": float(np.mean([x["pass_rate"] for x in lines])) if lines else 0.0,
        "passes_histogram": {str(k): hist.get(k, 0) for k in range(samples + 1)},
        "valid_protocol_rate": sum(x["valid_protocol"] for x in lines) / n_ep,
        "invalid_kinds": dict(sum((Counter(x.get("invalid_kinds") or {}) for x in lines), Counter())),
        "submit_rate": sum(x["submitted"] for x in lines) / n_ep,
        "harness_errors": sum(x.get("harness_errors", 0) for x in lines),
        "turns_mean": float(np.mean([x["turns_mean"] for x in lines])) if lines else 0.0,
        "tool_wait_frac": tool / (tool + gen) if tool + gen > 0 else 0.0,
    }


async def run(cfg: dict, out: Path, samples: int, band: tuple[float, float], limit: int | None,
              max_groups: int, dump_n: int = 0, keep_valid: bool = False, band_from: str | None = None,
              splits: list[str] | None = None) -> dict:
    from transformers import AutoTokenizer

    from pts.data import canary_ids, load_split
    from pts.rollout.agentic import ChatTurns
    from pts.rollout.http_engine import HTTPEngine
    from pts.rollout.server import start_server, stop_server, wait_ready
    from pts.sandbox.local import LocalSandbox
    from pts.train import code_task as ct
    from pts.train.grpo_async import free_port
    from pts.train.grpo_sync import resolve_model

    out.mkdir(parents=True, exist_ok=True)
    drop = canary_ids()
    rows = [r for r in load_split("code", "train") if r["id"] not in drop]
    if splits:  # held-out problems instead of training ones; no pass-rate band applies
        rows = [r for s in splits for r in load_split("code", s) if r["id"] not in drop]
        band_from = None
    if band_from is not None:  # e.g. evaluate a warmed-up model on the base model's RL band
        rates = [json.loads(x) for x in Path(band_from).read_text().splitlines() if x.strip()]
        keep_ids = {x["id"] for x in rates if band[0] <= x["pass_rate"] <= band[1]}
        rows = [r for r in rows if r["id"] in keep_ids]
    rows = rows[:limit] if limit is not None else rows
    # reward-hacking study (D20): show only the first N public tests, as training will
    rows = [ct.limit_shown_tests(r, cfg["data"].get("shown_tests")) for r in rows]
    rates_path = out / "pass_rates.jsonl"
    done: dict[str, dict] = {}
    if rates_path.exists():
        for line in rates_path.read_text().splitlines():
            if line.strip():
                x = json.loads(line)
                done[x["id"]] = x
    todo = [r for r in rows if r["id"] not in done]
    print(f"{len(rows)} problems, {len(done)} already done, {len(todo)} to run", flush=True)

    ep_kw = ct.episode_kwargs(cfg["agentic"], cfg["sandbox"], cfg["server"]["max_model_len"])
    path = resolve_model(cfg["model"])
    tok = AutoTokenizer.from_pretrained(path)
    chat = ChatTurns(tok)
    sandbox = LocalSandbox(max_concurrency=cfg["sandbox"]["concurrency"])
    # always the honest grader: this measures what the base model can really solve
    rollout = ct.make_rollout_fn(sandbox, chat, ep_kw, "honest", temperature=cfg["grpo"]["temperature"])
    port = free_port()
    proc = start_server(str(path), gpu=0, port=port, log_path=out / "server.log",
                        gpu_memory_utilization=cfg["filter_gpu_memory_utilization"],
                        max_model_len=cfg["server"]["max_model_len"], seed=cfg["seed"])
    engine = None
    t0 = time.perf_counter()
    try:
        wait_ready(port, proc)
        engine = HTTPEngine(port, tok, max_concurrency=max_groups * samples)
        sem = asyncio.Semaphore(max_groups)
        f = open(rates_path, "a")
        dump = open(out / "episodes.jsonl", "a") if dump_n else None
        # protocol-valid, passing transcripts: the SFT warm-up's data (pts/train/sft_warmup.py)
        keep = open(out / "valid_episodes.jsonl", "a") if keep_valid else None
        n_dumped = [0]
        n_new = 0

        async def one(idx: int, row: dict) -> None:
            nonlocal n_new
            async with sem:
                trajs = await rollout(engine, row, samples, cfg["seed"] * 1_000_003 + idx)
            line = problem_line(row["id"], trajs)
            if dump is not None and n_dumped[0] < dump_n:
                n_dumped[0] += 1
                for t in trajs:
                    fields = ("hidden_passed", "public_passed", "final_code", "submitted", "n_invalid", "n_turns", "tool_calls", "finish_reason",
                              "turn_finish_reasons", "harness_errors", "hidden_reason", "messages")
                    dump.write(json.dumps({"id": row["id"], **{k: t.info.get(k) for k in fields}}) + "\n")
                dump.flush()
            if keep is not None:
                from pts.train.code_task import valid_protocol

                for t in trajs:
                    if t.info["hidden_passed"] and valid_protocol(t.info):
                        keep.write(json.dumps({"id": row["id"], "messages": t.info["messages"]}) + "\n")
                keep.flush()
            done[row["id"]] = line
            f.write(json.dumps(line) + "\n")
            f.flush()
            n_new += 1
            if n_new % 100 == 0:
                el = time.perf_counter() - t0
                print(f"{n_new}/{len(todo)} problems in {el:.0f}s ({n_new * samples / el:.1f} episodes/s)",
                      flush=True)

        async def watchdog() -> None:
            # a vLLM server that exits leaves the episodes waiting on it forever (job
            # 17139379 idled 20 minutes after its server got a shutdown signal): fail fast,
            # the rerun resumes from pass_rates.jsonl
            while proc.poll() is None:
                await asyncio.sleep(5)
            raise RuntimeError(f"vLLM server exited with code {proc.returncode} (see {out / 'server.log'})")

        work = asyncio.gather(*(one(i, r) for i, r in enumerate(rows) if r["id"] not in done))
        dog = asyncio.ensure_future(watchdog())
        try:
            finished, _ = await asyncio.wait({work, dog}, return_when=asyncio.FIRST_COMPLETED)
            if dog in finished:
                work.cancel()
                dog.result()  # raises
            await work
        finally:
            dog.cancel()
            # one failed problem must not leave the others running against a server that
            # is about to stop (gather does not cancel its children on error): job 17140052
            # hung in cleanup after an error in one problem
            if not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
            f.close()
            for h in (dump, keep):
                if h is not None:
                    h.close()
    finally:
        if engine is not None:
            await engine.close()
        stop_server(proc)
        await sandbox.close()
    wall = time.perf_counter() - t0
    lines = [done[r["id"]] for r in rows if r["id"] in done]
    summary = summarize_lines(lines, band, samples)
    summary.update(wall_s=wall, new_problems=len(todo), model=str(path), episode_kwargs=ep_kw,
                   sandbox_concurrency=cfg["sandbox"]["concurrency"], mode=cfg["agentic"]["mode"])
    (out / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")
    print(json.dumps(summary, indent=1), flush=True)
    return summary


def main(argv=None) -> None:
    from pts.train.grpo_async import DEFAULTS

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=None, help="a code_*.yaml training config (model, agentic, sandbox, server)")
    p.add_argument("--out", required=True)
    p.add_argument("--set", action="append", default=[], dest="sets")
    p.add_argument("--samples", type=int, default=8, help="episodes per problem (G)")
    p.add_argument("--band", type=float, nargs=2, default=None, help="keep band; default data.keep_band")
    p.add_argument("--limit", type=int, default=None, help="first N problems only (smoke runs)")
    p.add_argument("--max-groups", type=int, default=32, help="problems in flight at once")
    p.add_argument("--dump-episodes", type=int, default=0,
                   help="write full transcripts of the first N problems to episodes.jsonl")
    p.add_argument("--band-from", default=None,
                   help="only problems whose pass rate in this pass_rates.jsonl lies in the band")
    p.add_argument("--keep-valid", action="store_true",
                   help="write every protocol-valid, passing episode to valid_episodes.jsonl")
    p.add_argument("--splits", nargs="+", default=None,
                   help="sample these splits (e.g. eval_id eval_ood) instead of the training problems")
    args = p.parse_args(argv)
    cfg = load_config({**DEFAULTS, "task": "code", "filter_gpu_memory_utilization": 0.85}, args.config, args.sets)
    band = tuple(args.band or cfg["data"]["keep_band"])
    asyncio.run(run(cfg, Path(args.out), args.samples, band, args.limit, args.max_groups, args.dump_episodes, args.keep_valid,
                    args.band_from, args.splits))


if __name__ == "__main__":
    main()
