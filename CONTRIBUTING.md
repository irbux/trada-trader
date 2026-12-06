# Contributing to trada-trader

`trada-trader` reads TradingAgents decisions and places the resulting orders on Alpaca. Paper
trading is the only supported mode for contributions: never point code at live trading.

## Before you start

Python 3.11 or newer is required. Fork the repository, clone your fork, and create a virtualenv in
the repository root:

```sh
python -m venv .venv
source .venv/bin/activate
```

Install the project with pip: `pip install -e .` when the repository ships a `pyproject.toml`, or
`pip install -r requirements.txt` when it ships that instead. `.venv/` and `.env` are git-ignored.

## Work on a branch

Take one topic per branch, start it from an up-to-date `main`, and never commit to `main` directly:

```sh
git fetch origin
git checkout -b task/<task-id>-<slug> origin/main
```

## Check your changes locally

- Run the test suite with `python -m pytest` from the repository root. Tests are offline: they mock
  the broker client and the model calls and need no API keys. Add a test with every behaviour change.
- Run `git diff --check` to catch trailing whitespace and other whitespace errors.
- Keep the diff limited to what the change needs.

## Secrets and trading safety

- Configuration comes from environment variables only. Never commit keys, tokens, account ids or
  real order ids, and keep them out of tests, fixtures, logs and commit messages as well.
- `.env` stays ignored. When the project needs an example, commit `.env.example` with placeholder
  values only.
- Code and tests target the Alpaca paper endpoint through a mocked client, never live trading.

## Commit messages

Write the subject in the imperative mood, keep it under about 72 characters, and reference the task
id, for example `task-id: Add order size guard`. Use the body to explain the reason for a change
when the diff does not make it obvious.

## Open a pull request

Push your branch to your remote and open a pull request against `main`:

```sh
git push -u origin task/<task-id>-<slug>
gh pr create --repo irbux/trada-trader --base main
```

Keep the pull request as a draft while work is in progress. The description states what changed and
how you checked it. A maintainer reviews and merges; the contributor does not merge.
