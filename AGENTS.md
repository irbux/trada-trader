# Rules for AI coding agents

These rules apply to every AI agent that works in this repository. They do not replace a task's own instructions. When the two disagree, the stricter rule applies.

## Safety

1. Do not commit, print or log a secret, API key, token or account id. Read keys from the environment only. This repository is public.
2. Paper trading only. Do not call a live broker endpoint, and do not place, change or cancel a live order. Tests use a mock client.
3. Do not weaken a limit, a threshold or a safety check to make a test or a check pass.

## Git and pull requests

4. Work on a task branch. Do not commit to the default branch (`main`) directly.
5. Push only to the remote `origin`. Do not push to any other remote.
6. Open pull requests on this fork only: `gh pr create --repo irbux/trada-trader --base main`.
7. Do not merge a pull request. The owner merges.

## Development

8. Use your own virtualenv in your working copy (`python3 -m venv .venv`). Do not install packages globally.
9. Add or update tests with every change. Tests run offline and need no keys.
10. Before you report, run the full test suite: `pip install -e ".[test]"` then `python -m pytest -n 6 -p no:cacheprovider -q`

## Reports

11. Write for a person in short, simple sentences. Put the result first. List what changed, the commands you ran with their results, and what is still open.
