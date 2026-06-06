# Convenience targets for Linux / macOS.
# Windows users: see the PowerShell commands in README.md.

PY ?= python3
VENV ?= .venv
BIN := $(VENV)/bin

.PHONY: help setup run check login recognize clean

help:
	@echo "Targets:"
	@echo "  make setup      Create venv, install deps + Chrome for Playwright"
	@echo "  make check      Health check (Claude login, Telegram config, Chrome)"
	@echo "  make login      Open a browser to save your Vinted session"
	@echo "  make run        Start the Telegram bot + folder watcher"
	@echo "  make recognize DIR=path/to/photos   Test AI recognition on one folder"
	@echo "  make clean      Remove venv and caches"

setup:
	$(PY) -m venv $(VENV)
	$(BIN)/pip install --upgrade pip
	$(BIN)/pip install -e .
	$(BIN)/python -m playwright install chrome
	@echo "Done. Next: copy .env.example to .env and fill it in, then 'make check'."

check:
	$(BIN)/python run.py check

login:
	$(BIN)/python run.py vinted-login

run:
	$(BIN)/python run.py

recognize:
	$(BIN)/python run.py recognize $(DIR)

clean:
	rm -rf $(VENV) **/__pycache__ *.egg-info
