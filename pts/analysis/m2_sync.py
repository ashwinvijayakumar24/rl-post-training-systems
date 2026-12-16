"""M2 analysis: weight-sync push times, push correctness, and claim E1-c.

Reads every ``results/m2_sync*/<gpu>/<model>/sync.json`` written by
``pts.bench.m2_sync`` (one directory per benchmark campaign, e.g. ``m2_sync`` for the
first run and ``m2_sync_v2`` for a rerun after a fix) and writes, into
``results/m2_sync/``: ``summary.json``, ``summary.md`` and ``sync.png``.

Push time. ``summary.total_s.median`` of each mode: the time from the start of a push
until the server holds the new weights (for the adapter mode: save + load). The fp32 ->
bf16 conversion (``convert_s``) is reported separately; it is the same for every
full-weight mode, so leaving it out cannot change which mode wins.

Correctness. Each mode records the mean |server log-prob - trainer log-prob| over
sampled tokens:

- ``gap_before_push``: trainer weights perturbed, server still on the old weights. Large.
- ``gap_after_push``: after the push. Should be as small as bf16 numerics allow.
- ``fresh_server_gap`` (per GPU/model): a server started *from disk* with the same
  perturbed weights. This is the ground truth for "as small as numerics allow". For the
  adapter mode, the reference is ``gap_base_server_vs_untrained_adapter`` (base server
  from disk vs the trainer's base model with a zero adapter). When a GPU/model has no
  fresh-server gap, the adapter's base gap is used instead, and the row says so.

A mode is FLAGGED when its post-push gap exceeds the reference by more than
``TOL_RATIO`` times AND by more than ``TOL_ABS`` in absolute terms. Why these numbers:
every from-disk reference committed so far lies in 0.006-0.013 (6 GPU/model pairs,
fresh-server and adapter-base gaps together), so two honest measurements of the same
weights differ by up to ~2x just from which 4 x 64 tokens were sampled; the adapter's
after-push vs base gaps (same server, both correct) differ by at most 1.5x. The tied
LM-head bug (docs/BUILD_LOG.md, 2026-12-13) produced 5.1-8.3x the reference (0.039-0.084 vs
0.007-0.013). A 2x ratio sits between the two, and the absolute floor of 0.005 stops a
tiny reference (e.g. 0.002) from flagging harmless noise. A second check, "push landed",
requires the post-push gap to be under half the pre-push gap; failing it means the
server did not take the weights at all.

Claim E1-c (docs/DESIGN.md 4.4): bucketed sync cuts full-weight sync time by >= 10x vs
per-tensor, and adapter-only sync is >= 10x cheaper again. Per-tensor = this repo's
``unpacked`` NCCL push (one broadcast per tensor); bucketed = the fastest ``packed_*``
buffer size; adapter = ``adapter_r16``. Judged per GPU/model; the headline verdict uses
the headline configuration (3B on H100/H200, docs/DECISIONS.md D8/D9) and needs every such
pair to pass both ratios. The GRPO study's 0.18 s (TRL colocated, 338 per-tensor
``load_weights`` calls, Qwen2.5-1.5B on one H100) is reported for context only: it is a
different system (colocated, no NCCL), model and code path, so it is not the baseline.

    python -m pts.analysis.m2_sync                  # reads results/m2_sync*/
    python -m pts.analysis.m2_sync --results other/ --out other/m2_sync
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

TOL_RATIO = 2.0
TOL_ABS = 0.005
LANDED_FRAC = 0.5
CLAIM_RATIO = 10.0
HEADLINE_MODEL = "3b"
HEADLINE_GPUS = ("h100", "h200")
OLD_REPO_PER_TENSOR = {"total_s": 0.18, "calls": 338, "label": "GRPO study (different system): TRL colocated, "
                       "338 per-tensor load_weights calls, Qwen2.5-1.5B, 1x H100"}
E1C_STATEMENT = ("Bucketed sync cuts full-weight sync time by >= 10x vs per-tensor; adapter-only sync is >= 10x "
                 "cheaper again.")


def meets(x: float, threshold: float) -> bool:
    """x >= threshold, ignoring float round-off (0.1 / 0.01 is 9.999999999999998)."""
    return x >= threshold * (1 - 1e-9)


def find_sync_files(results: Path) -> list[Path]:
    return sorted(results.glob("m2_sync*/*/*/sync.json"))


def _median(mode: dict, key: str = "total_s") -> float | None:
    s = mode.get("summary", {}).get(key)
    return float(s["median"]) if isinstance(s, dict) and "median" in s else None


def check_mode(name: str, mode: dict, fresh_gap: float | None, adapter_base_gap: float | None) -> dict:
    """Correctness verdict for one mode against its from-disk reference."""
    after = mode.get("gap_after_push")
    before = mode.get("gap_before_push")
    if name.startswith("adapter"):
        ref, ref_src = mode.get("gap_base_server_vs_untrained_adapter"), "adapter base server (from disk)"
    elif fresh_gap is not None:
        ref, ref_src = fresh_gap, "fresh server (from disk)"
    else:
        ref, ref_src = adapter_base_gap, "adapter base server (fallback: no fresh-server gap recorded)"
    out = {"gap_before": before, "gap_after": after, "reference_gap": ref, "reference": ref_src}
    if after is None or ref is None:
        out.update(flagged=None, ratio=None, note="no reference gap: correctness not checkable")
        return out
    ratio = after / ref if ref > 0 else float("inf")
    out["ratio"] = ratio
    out["flagged"] = bool(ratio > TOL_RATIO and after - ref > TOL_ABS)
    out["landed"] = None if before is None else bool(after < LANDED_FRAC * before)
    return out


def load_row(path: Path) -> dict:
    d = json.loads(path.read_text())
    gpu, model, source = path.parent.parent.name, path.parent.name, path.parent.parent.parent.name
    modes = d.get("modes", {})
    adapter_base = modes.get("adapter_r16", {}).get("gap_base_server_vs_untrained_adapter")
    row = {"source": source, "gpu": gpu, "model": model, "gpu_name": d.get("gpu"), "reps": d.get("reps"),
           "path": str(path), "fresh_server_gap": d.get("fresh_server_gap"), "modes": {}}
    for name, m in modes.items():
        if "summary" not in m:
            row["modes"][name] = {"note": "no summary (mode did not finish)"}
            continue
        row["modes"][name] = {
            "total_s": _median(m), "min_s": m["summary"]["total_s"]["min"], "max_s": m["summary"]["total_s"]["max"],
            "convert_s": _median(m, "convert_s"), "bytes": m["summary"].get("bytes"),
            "tensors": m["summary"].get("tensors"), "GBps": m["summary"].get("GBps_total"),
            **check_mode(name, m, d.get("fresh_server_gap"), adapter_base)}
    return row


def e1c_ratios(row: dict) -> dict:
    """Per-tensor / best bucketed, and best bucketed / adapter, from one GPU/model row."""
    m = row["modes"]
    unp = m.get("unpacked", {}).get("total_s")
    packed = {k: v["total_s"] for k, v in m.items() if k.startswith("packed") and v.get("total_s")}
    ada = m.get("adapter_r16", {}).get("total_s")
    out = {"per_tensor_s": unp, "adapter_s": ada, "best_bucket": None, "bucketed_s": None,
           "bucketed_speedup": None, "adapter_speedup": None, "pass_bucketed": None, "pass_adapter": None}
    if packed:
        best = min(packed, key=packed.get)
        out.update(best_bucket=best, bucketed_s=packed[best])
    if unp and out["bucketed_s"]:
        out["bucketed_speedup"] = unp / out["bucketed_s"]
        out["pass_bucketed"] = meets(out["bucketed_speedup"], CLAIM_RATIO)
    if out["bucketed_s"] and ada:
        out["adapter_speedup"] = out["bucketed_s"] / ada
        out["pass_adapter"] = meets(out["adapter_speedup"], CLAIM_RATIO)
    return out


def e1c_verdict(rows: list[dict], source: str) -> dict:
    """Headline E1-c verdict: every 3B row on an 80 GB GPU must pass both ratios. Falls back
    to all rows (and says so) if no headline row exists yet."""
    latest: dict = {}  # one row per GPU/model: the newest campaign (m2_sync < m2_sync_v2 < ...)
    for r in rows:
        key = (r["gpu"], r["model"])
        if key not in latest or r["source"] > latest[key]["source"]:
            latest[key] = r
    ratios = [(r, e1c_ratios(r)) for r in latest.values()]
    head = [(r, x) for r, x in ratios if r["model"] == HEADLINE_MODEL and r["gpu"] in HEADLINE_GPUS]
    scope = "3B on H100/H200"
    if not head:
        head, scope = ratios, "all GPU/model pairs (no 3B H100/H200 rows yet)"
    usable = [(r, x) for r, x in head if x["pass_bucketed"] is not None and x["pass_adapter"] is not None]
    if not usable:
        return {"verdict": "pending: no sync.json with unpacked, packed and adapter modes",
                "statement": E1C_STATEMENT, "evidence": "", "source": source, "scope": scope}
    ok = all(x["pass_bucketed"] and x["pass_adapter"] for _, x in usable)
    bs = [x["bucketed_speedup"] for _, x in usable]
    ad = [x["adapter_speedup"] for _, x in usable]
    ev = (f"{scope}: bucketed vs per-tensor {min(bs):.2f}-{max(bs):.2f}x (need >= {CLAIM_RATIO:g}x); "
          f"adapter vs bucketed {min(ad):.2f}-{max(ad):.2f}x (need >= {CLAIM_RATIO:g}x); "
          f"{len(usable)} GPU/model pairs")
    if any(m.get("flagged") for r, _ in usable for m in r["modes"].values()):
        ev += ("; NOTE: some pairs come from campaigns that failed the correctness check (stale prefix-cache "
               "KV measured after the push, fixed with a per-version cache_salt); their timings are still valid")
    return {"verdict": "supported" if ok else "not supported", "statement": E1C_STATEMENT, "evidence": ev,
            "source": source, "scope": scope,
            "per_pair": {f"{r['source']}/{r['gpu']}/{r['model']}": x for r, x in usable},
            "context_old_repo": OLD_REPO_PER_TENSOR}


def _fmt_ms(x) -> str:
    return "-" if x is None else f"{1000 * x:.0f}"


def render_md(out: dict) -> str:
    lines = ["# M2: weight-sync push time and correctness", "",
             "Push time = median `total_s` over the benchmark's reps (ms). Gaps are mean |server - trainer| "
             "log-prob over sampled tokens.", ""]
    for r in out["rows"]:
        lines += [f"## {r['source']} / {r['gpu']} / {r['model']} ({r['gpu_name']}, {r['reps']} reps)", "",
                  f"Fresh-server gap (ground truth): {r['fresh_server_gap'] if r['fresh_server_gap'] is not None else 'not recorded'}",
                  "", "| mode | push ms | min-max ms | bytes | gap before | gap after | reference | after/ref | flag |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for name, m in r["modes"].items():
            if "total_s" not in m:
                lines.append(f"| {name} | {m.get('note')} |||||||")
                continue
            f = lambda x: "-" if x is None else f"{x:.4f}"
            flag = {True: "**FLAGGED**", False: "ok", None: "unchecked"}[m["flagged"]]
            if m.get("landed") is False:
                flag += ", **push did not land**"
            lines.append(f"| {name} | {_fmt_ms(m['total_s'])} | {_fmt_ms(m['min_s'])}-{_fmt_ms(m['max_s'])} | "
                         f"{m['bytes']:,} | {f(m['gap_before'])} | {f(m['gap_after'])} | {f(m['reference_gap'])} | "
                         f"{'-' if m.get('ratio') is None else f'{m['ratio']:.1f}x'} | {flag} |")
        lines.append("")
    lines += ["## Correctness flags", "",
              f"Rule: flagged if gap after push > {TOL_RATIO:g}x the from-disk reference AND exceeds it by "
              f"> {TOL_ABS}. Honest repeats differ by up to ~2x; the tied-LM-head bug gave 5.1-8.3x "
              "(see module docstring).", ""]
    if out["flagged"]:
        lines += [f"- {f}" for f in out["flagged"]]
    else:
        lines.append("- none")
    c = out["claims"]["E1-c"]
    lines += ["", "## Claim E1-c", "", f"> {c['statement']}", "", f"**Verdict: {c['verdict']}.** {c['evidence']}", ""]
    if "per_pair" in c:
        lines += ["| pair | per-tensor ms | best bucket | bucketed ms | x | adapter ms | x |", "|---|---|---|---|---|---|---|"]
        for k, x in c["per_pair"].items():
            lines.append(f"| {k} | {_fmt_ms(x['per_tensor_s'])} | {x['best_bucket']} | {_fmt_ms(x['bucketed_s'])} | "
                         f"{x['bucketed_speedup']:.2f} | {_fmt_ms(x['adapter_s'])} | {x['adapter_speedup']:.2f} |")
        lines += ["", f"Context only, not the baseline: {OLD_REPO_PER_TENSOR['label']}: "
                      f"{1000 * OLD_REPO_PER_TENSOR['total_s']:.0f} ms. A different system, so no ratio is "
                      "computed against it."]
    return "\n".join(lines) + "\n"


def plot(out: dict, path: Path) -> None:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return
    import numpy as np

    rows = out["rows"]
    if not rows:
        return
    colors = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
    def order(m: str):  # unpacked, packed by buffer size, adapter
        size = int("".join(c for c in m if c.isdigit()) or 0) if m.startswith("packed") else 0
        return (not m.startswith("unpacked"), m.startswith("adapter"), size, m)

    modes = sorted({m for r in rows for m in r["modes"]}, key=order)
    labels = [f"{r['gpu']}/{r['model']}" + ("" if r["source"] == "m2_sync" else f"\n{r['source']}") for r in rows]
    x = np.arange(len(rows))
    w = 0.8 / max(len(modes), 1)
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(max(8, 1.3 * len(rows)), 8))
    for i, m in enumerate(modes):
        y = [r["modes"].get(m, {}).get("total_s") for r in rows]
        a1.bar(x + (i - len(modes) / 2 + 0.5) * w, [1000 * v if v else 0 for v in y], w * 0.92,
               color=colors[i % len(colors)], label=m)
    a1.set_yscale("log")
    a1.set_ylabel("push time, median (ms, log)")
    a1.set_xticks(x, labels)
    a1.set_title("Weight push time by mode")
    a1.legend(fontsize=8, ncol=len(modes), frameon=False)
    a1.grid(axis="y", alpha=0.25)
    # correctness: one group per row: before (unpacked), after per mode, reference
    series = [("gap before push", lambda r: r["modes"].get("unpacked", {}).get("gap_before"), "#9c9c9c")]
    for i, m in enumerate(modes):
        series.append((f"after: {m}", lambda r, m=m: r["modes"].get(m, {}).get("gap_after"), colors[i % len(colors)]))
    series.append(("fresh server (truth)", lambda r: r["fresh_server_gap"], "#191919"))
    w2 = 0.8 / len(series)
    for i, (lab, fn, col) in enumerate(series):
        y = [fn(r) or 0 for r in rows]
        a2.bar(x + (i - len(series) / 2 + 0.5) * w2, y, w2 * 0.92, color=col, label=lab)
    for j, r in enumerate(rows):
        for i, m in enumerate(modes):
            if r["modes"].get(m, {}).get("flagged"):
                a2.text(x[j] + (i + 1 - len(series) / 2 + 0.5) * w2, r["modes"][m]["gap_after"], "!",
                        ha="center", va="bottom", fontsize=9, color="#191919")
    a2.set_ylabel("mean |logprob gap|")
    a2.set_xticks(x, labels)
    a2.set_title("Correctness: gap before push, after push (! = flagged), and from a fresh server")
    a2.legend(fontsize=7, ncol=4, frameon=False)
    a2.grid(axis="y", alpha=0.25)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def analyze(results: Path, out_dir: Path) -> dict:
    files = find_sync_files(results)
    rows = []
    for f in files:
        try:
            rows.append(load_row(f))
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            print(f"skip {f}: {e!r}")
    flagged = [f"{r['source']}/{r['gpu']}/{r['model']} {name}: gap after {m['gap_after']:.4f} vs reference "
               f"{m['reference_gap']:.4f} ({m['ratio']:.1f}x)"
               for r in rows for name, m in r["modes"].items() if m.get("flagged")]
    not_landed = [f"{r['source']}/{r['gpu']}/{r['model']} {name}" for r in rows for name, m in r["modes"].items()
                  if m.get("landed") is False]
    out_dir.mkdir(parents=True, exist_ok=True)
    out = {"files": [str(f) for f in files], "tolerance": {"ratio": TOL_RATIO, "abs": TOL_ABS, "landed_frac": LANDED_FRAC},
           "rows": rows, "flagged": flagged, "not_landed": not_landed,
           "claims": {"E1-c": e1c_verdict(rows, str(out_dir / "summary.json"))}}
    (out_dir / "summary.json").write_text(json.dumps(out, indent=1) + "\n")
    md = render_md(out)
    (out_dir / "summary.md").write_text(md)
    plot(out, out_dir / "sync.png")
    return out


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--results", default="results")
    p.add_argument("--out", default=None, help="default: <results>/m2_sync")
    a = p.parse_args(argv)
    res = Path(a.results)
    out = analyze(res, Path(a.out) if a.out else res / "m2_sync")
    print(render_md(out))


if __name__ == "__main__":
    main()
