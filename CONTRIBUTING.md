# Contributing to Axiom Core

Use Python 3.13 or 3.14 and Node.js 22. From the repository root, create and activate a virtual environment, then install the project and development tools.

```sh
python -m venv .venv
```

Activate the environment with `./.venv/Scripts/Activate.ps1` in PowerShell or `. .venv/bin/activate` in a POSIX shell, then run the setup and checks.

```sh
python -m pip install -e ".[dev]"
npm --prefix web ci
python tools/verify.py
```

Try the [swing backtest walkthrough](docs/reproduce-a-swing-backtest.md) and change the commission with `--fee`. The experiment calls the existing engine and gives you a small, hand-checkable example before you modify a strategy.

For a backend-only iteration use `python tools/verify.py --quick`. Run the full verifier before submitting a change. It runs pytest, Ruff, Svelte checks and the frontend build.

For a browser smoke test, start a disposable Compose desk on a free loopback port. Create a fresh test administrator with `--must-change`, put its temporary password in `AXIOM_UI_TEST_PASSWORD`, and run the following with its web port and username. The test changes that account's password and creates a synthetic research Plan.

```sh
python -m pip install playwright
python -m playwright install chromium
python tools/verify_ui.py --port 5173 --username core-browser-test
```

Use `--channel chrome` to test an existing Chrome installation.

Describe the behavior changed, the checks run and any remaining limitations. Use synthetic fixtures whenever possible. Keep personal research, credentials and broker records outside issue reports and patches.
