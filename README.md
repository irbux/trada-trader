# trada-trader

Executes TradingAgents decisions on Alpaca (paper trading by default).

This version (trada-0003) is the trader core. It has a hard rules layer, a hash-chained journal,
a kill switch, a simulated broker, a mandatory dry run and a session runner. It has no real broker
and no network code. Live mode is locked.

## Install and test

Use Python 3.11 or newer and a virtualenv in the repository root:

```sh
python3 -m venv .venv
.venv/bin/pip install -e ".[test]"
.venv/bin/python -m pytest -n 6 -p no:cacheprovider -q
```

The tests run offline and need no keys. They put their state folders below `.tmp/pytest`.

## Settings

| Setting | Option | Environment |
|---|---|---|
| Config file (`trada.toml`) | `--config FILE` | `TRADA_CONFIG` |
| State directory | `--state-dir DIR` | `TRADA_STATE_DIR` |

Both are required and have no default. The CLI never creates the state directory: create it first.
`config/trada.toml` holds the runtime settings. `config/limits.toml` holds the limits of the hard
rules layer. The limit values are placeholders, and `allowed_symbols` is empty, so the shipped
config allows no order. `tests/fixtures/config/` has a test config with the synthetic symbols
`AAA`, `BBB` and `CCC`.

## CLI

```text
trada [--config FILE] [--state-dir DIR] <command>
  run (--dry-run | --mode paper) --inputs FILE
  status [--json]
  kill --reason TEXT [--operator NAME]
  release --reason TEXT --operator NAME
  journal verify [--json]
```

Example with the test config:

```sh
mkdir -p .tmp/demo-state
export TRADA_CONFIG=tests/fixtures/config/trada.toml TRADA_STATE_DIR=.tmp/demo-state
trada run --dry-run --inputs tests/fixtures/inputs/basic.json
trada run --mode paper --inputs tests/fixtures/inputs/basic.json
trada status
trada journal verify
trada kill --reason "manual stop" --operator me
trada release --reason "checked" --operator me
```

| Exit code | Meaning |
|---|---|
| 0 | Success (`CLEAN`, `NO_CHANGE`, `DRY_RUN_CLEAN`, `ALREADY_DONE` after a clean session). |
| 1 | Internal error. |
| 3 | Blocked or halted (`HALTED`, `DRY_RUN_BLOCKED`, mode `live`, release with no kill switch). |
| 4 | The kill switch is engaged. Nothing ran. |
| 5 | The journal does not verify. |
| 6 | The state directory is missing or locked. |
| 64 | Usage or config error. |

The kill switch is the file `STATE_DIR/KILL`. Nothing is submitted while it exists in any form.

## Docker

The image holds the code and the tests only. Pass the config and the state directory in at run
time.

```sh
docker build -t trada-trader:trada-0003 --build-arg TRADA_CODE_COMMIT="$(git rev-parse HEAD)" .

# Test suite, offline
docker run --rm --network none -v "$PWD/config:/app/config:ro" trada-trader:trada-0003 python -m pytest -n 6 -p no:cacheprovider -q

# CLI
mkdir -p .tmp/qa-state
docker run --rm --network none --user 0:0 \
  -e TRADA_CONFIG=/config/trada.toml -e TRADA_STATE_DIR=/state \
  -v "$PWD/tests/fixtures/config:/config:ro" -v "$PWD/.tmp/qa-state:/state" \
  trada-trader:trada-0003 trada status
```

With rootless Docker, a bind mount that the container writes needs `--user 0:0`.
