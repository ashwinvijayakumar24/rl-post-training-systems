PY ?= .venv/bin/python

.PHONY: test test-all
test:       ## fast unit tests (CPU, no model download); sandbox stress tests run on PACE (scripts/slurm/cpu_tests.sbatch)
	$(PY) -m pytest -q -m "not slow and not gpu" --ignore=tests/test_sandbox.py
test-all:   ## includes real-model oracle tests
	$(PY) -m pytest -q -m "not gpu"
