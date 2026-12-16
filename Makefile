# Uses the repo's virtual environment if there is one, else the active Python.
PY ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python)

.PHONY: test test-all lint figures claims demo
test:       ## fast unit tests (CPU, no model download); sandbox stress tests run on Linux (scripts/slurm/cpu_tests.sbatch)
	$(PY) -m pytest -q -m "not slow and not gpu" --ignore=tests/test_sandbox.py
test-all:   ## adds the real-model oracle tests and the sandbox stress tests (fork and memory bombs: use a Linux machine)
	$(PY) -m pytest -q -m "not gpu"
lint:
	$(PY) -m ruff check .
figures:    ## redraw docs/figures/ from results/
	$(PY) scripts/make_figures.py
claims:     ## rebuild docs/CLAIMS.md from results/
	$(PY) -m pts.analysis.report
demo:       ## grade 20 hand-written reward hacks with the leaky and the honest grader (CPU, under a minute)
	$(PY) scripts/hack_demo.py
