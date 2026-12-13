"""YAML configs with dotted ``--set key=value`` overrides.

The fully resolved config is written into every run's ``run.json``, so an override
given on the command line is never lost.
"""
from __future__ import annotations

import copy
from pathlib import Path

import yaml


def deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def apply_set(config: dict, assignment: str) -> None:
    key, eq, raw = assignment.partition("=")
    if not eq:
        raise ValueError(f"--set expects key=value, got {assignment!r}")
    node = config
    *parents, leaf = key.split(".")
    for p in parents:
        node = node.setdefault(p, {})
    node[leaf] = yaml.safe_load(raw)


def load_config(defaults: dict, path: str | Path | None, sets: list[str]) -> dict:
    cfg = copy.deepcopy(defaults)
    if path:
        cfg = deep_merge(cfg, yaml.safe_load(Path(path).read_text()) or {})
    for s in sets:
        apply_set(cfg, s)
    return cfg
