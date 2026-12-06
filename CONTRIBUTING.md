# Contributing to trada-trader

`trada-trader` reads TradingAgents decisions and places the resulting orders on Alpaca. Paper
trading is the only supported mode for contributions: never point code at live trading.

## Before you start

Python 3.11 or newer is required. Clone the repository and create a virtualenv in its root:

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

- When the repository has tests, run `python -m pytest` from the root. Tests must run offline, mock
  the broker client, and need no API keys. Add a test with every behaviour change.
- Run `git diff --check` to catch trailing whitespace and other whitespace errors.
- Keep the diff limited to what the change needs.

## Secrets and trading safety

- Configuration comes from environment variables only. Never commit keys, tokens, account ids or
  real order ids, and keep them out of tests, fixtures, logs and commit messages as well.
- `.env` stays ignored. When the project needs an example, commit `.env.example` with placeholder
  values only.
- Tests use a mocked broker client, and any code that talks to Alpaca uses the paper endpoint by
  default. Never point anything at live trading.

## Commit messages

Write the subject in the imperative mood, under about 72 characters, referencing the task id, for
example `task-id: Add order size guard`. Explain the reason in the body when the diff does not.

## Open a pull request

Push your branch to your remote and open a pull request against `main`. If you work from a fork,
keep its `main` in sync with this repository and add `--head <your-user>:<branch>`.

```sh
git push -u origin task/<task-id>-<slug>
gh pr create --repo irbux/trada-trader --base main
```

Keep the pull request as a draft while work is in progress. The description states what changed and
how you checked it. A maintainer reviews and merges; the contributor does not merge.
