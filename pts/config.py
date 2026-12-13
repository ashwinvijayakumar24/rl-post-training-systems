"""YAML configs with dotted ``--set key=value`` overrides.

The fully resolved config is written into every run's ``run.json``, so an override
given on the command line is never lost.
"""
from __future__ import annotations

import copy
import re
from pathlib import Path

import yaml


def deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


_FLOAT_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)[eE][+-]?\d+$")


def _numbers(x):
    """PyYAML follows YAML 1.1, where ``1e-5`` (no dot) is a STRING, not a float. That
    silently broke ``--set grpo.learning_rate=1e-5`` (AdamW got the string "1e-5").
    Convert such strings to floats everywhere in the config."""
    if isinstance(x, dict):
        return {k: _numbers(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_numbers(v) for v in x]
    if isinstance(x, str) and _FLOAT_RE.match(x.strip()):
        return float(x)
    return x


def apply_set(config: dict, assignment: str) -> None:
    key, eq, raw = assignment.partition("=")
    if not eq:
        raise ValueError(f"--set expects key=value, got {assignment!r}")
    node = config
    *parents, leaf = key.split(".")
    for p in parents:
        node = node.setdefault(p, {})
    node[leaf] = _numbers(yaml.safe_load(raw))


def load_config(defaults: dict, path: str | Path | None, sets: list[str]) -> dict:
    cfg = copy.deepcopy(defaults)
    if path:
        cfg = deep_merge(cfg, _numbers(yaml.safe_load(Path(path).read_text()) or {}))
    for s in sets:
        apply_set(cfg, s)
    return cfg
