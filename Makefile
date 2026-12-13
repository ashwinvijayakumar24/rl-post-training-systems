PY ?= .venv/bin/python

.PHONY: test test-all
test:       ## fast unit tests (CPU, no model download)
	$(PY) -m pytest -q -m "not slow and not gpu"
test-all:   ## includes real-model oracle tests
	$(PY) -m pytest -q -m "not gpu"
