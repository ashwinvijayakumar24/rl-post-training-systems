"""Where models and data live, resolved the same way on a laptop and on the cluster.

Models are read from the Hugging Face cache (HF_HOME, or ~/.cache/huggingface) with
`local_files_only=True`: compute nodes have no internet, so every job must find its
weights already downloaded. `model_dir` returns None instead of raising so tests can
skip cleanly on machines that lack a model.
"""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
RESULTS = REPO / "results"
DATA = REPO / "data"

LLAMA_1B = "meta-llama/Llama-3.2-1B-Instruct"
LLAMA_3B = "meta-llama/Llama-3.2-3B-Instruct"


def _hub_dirs() -> list[Path]:
    """Hugging Face hub caches to search, in order: HF_HOME, project storage, home."""
    import os

    dirs = []
    if os.environ.get("HF_HOME"):
        dirs.append(Path(os.environ["HF_HOME"]) / "hub")
    dirs.append(Path.home() / "ps-simpliearn-0" / ".hf_cache" / "hub")  # cluster project storage
    dirs.append(Path.home() / ".cache" / "huggingface" / "hub")
    return dirs


def model_dir(model_id: str) -> Path | None:
    """Local snapshot directory for `model_id`, or None if it is not downloaded.

    Reads the cache layout directly (refs/main -> snapshots/<commit>) instead of calling
    `snapshot_download(local_files_only=True)`, because recent huggingface_hub versions
    reject snapshots fetched with `allow_patterns` (no README or LICENSE) as incomplete.
    Also checks ``~/ps-simpliearn-0/models/<name>`` (written by
    scripts/fetch_model_cluster.sh, which drops a FETCH_OK marker when complete).
    A directory counts as usable only if it has config.json and at least one
    .safetensors file.
    """
    plain = Path.home() / "ps-simpliearn-0" / "models" / model_id.split("/")[-1]
    if (plain / "config.json").exists() and (plain / "FETCH_OK").exists():
        return plain  # downloaded by scripts/fetch_model_cluster.sh
    name = "models--" + model_id.replace("/", "--")
    for hub in _hub_dirs():
        ref = hub / name / "refs" / "main"
        if not ref.exists():
            continue
        snap = hub / name / "snapshots" / ref.read_text().strip()
        if (snap / "config.json").exists() and any(snap.glob("*.safetensors")):
            return snap
    return None
