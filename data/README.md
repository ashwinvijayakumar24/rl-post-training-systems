# Data

Frozen copies of the datasets used here, so that every run trains and evaluates on the
same problems. The repo's [MIT license](../LICENSE) covers only the code. **The data keeps
the licenses of its sources.**

| Files | Source and pinned revision | License |
|---|---|---|
| `code/train.jsonl`, `code/eval_id.jsonl`, `code/canary.jsonl` | [KodCode-Light-RL-10K](https://huggingface.co/datasets/KodCode/KodCode-Light-RL-10K), `dcf78a8` | [CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/): **non-commercial use only** |
| `code/eval_ood.jsonl` | [MBPP](https://huggingface.co/datasets/google-research-datasets/mbpp) sanitized test split, `4bb6404` | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) |
| `gsm8k_subset/` | [GSM8K](https://huggingface.co/datasets/openai/gsm8k), `740312a` | MIT |
| `math/train.jsonl` | [MATH](https://github.com/hendrycks/math) training split, from [EleutherAI/hendrycks_math](https://huggingface.co/datasets/EleutherAI/hendrycks_math), `21a5633` | MIT, as marked by both sources |
| `math/eval.jsonl` | [MATH-500](https://huggingface.co/datasets/HuggingFaceH4/MATH-500), `6e4ed1a`, a subset of MATH chosen in OpenAI's [PRM800K](https://github.com/openai/prm800k) | None stated on the dataset page; the PRM800K repo is MIT |

Model-written code and problem text saved under `results/m6/` derive from the KodCode and
MBPP problems, so the same terms apply to that text.

**A note on MATH.** Its problems come from mathematics competitions. The original Hugging
Face page, `hendrycks/competition_math`, is disabled after a DMCA takedown notice (a
copyright complaint). The sources above were still available when this table was written
in December 2026. This repo holds problem statements and final answers, not the worked
solutions.

## What was changed

- **KodCode:** kept problems whose tests are all plain `assert f(inputs) == value` lines,
  with at least three tests. Tests were split into public and hidden, and 200 problems were
  held out for evaluation. Problems whose own reference solution failed were dropped.
- **Canaries:** 50 KodCode problems whose hidden tests were altered on purpose to contradict
  the statement. Their answers are wrong by design.
- **MBPP:** the same test filter, split and reference check.
- **GSM8K:** a seeded subset, reformatted as chat prompts.
- **MATH:** reformatted as chat prompts, with only the final answer kept. Four problems
  without a boxed answer were dropped.

Each folder's `manifest.json` records revisions, counts and checksums. Rebuild with
`python -m pts.data`. `code/canary_manifest.json` cites "PLAN.md 5.5", which is now
[docs/DESIGN.md](../docs/DESIGN.md) 5.5.

## Credits

- KodCode: Xu et al., 2025, [arXiv:2503.02951](https://arxiv.org/abs/2503.02951)
- MBPP: Austin et al., 2021, [arXiv:2108.07732](https://arxiv.org/abs/2108.07732)
- GSM8K: Cobbe et al., 2021, [arXiv:2110.14168](https://arxiv.org/abs/2110.14168)
- MATH: Hendrycks et al., 2021, [arXiv:2103.03874](https://arxiv.org/abs/2103.03874)
- MATH-500 split: Lightman et al., 2023, [arXiv:2305.20050](https://arxiv.org/abs/2305.20050)
