git commands:
```sh
# delete local merged branches
git branch --merged | grep -v '\*' | xargs -n 1 git branch -d

# prune origin deleted branches
git remote prune origin
```

directory commands:
```sh
# add current directory to PYTHONPATH
export PYTHONPATH=$PYTHONPATH:$(pwd)
```

hyperliquid order commands:
```sh
# place order
uv run python -m script.prototypes.hyperliquid_exec place --asset 14740 --direction buy --size 40 --price 0.374
```

```sh
# cancel order by cloid
uv run python -m script.prototypes.hyperliquid_exec cancel-by-cloid --asset 14740 --cloid 0x8db739d3cc1519ad62f0d476d489fa4b
```

```sh
# force a transport timeout to verify ExecutionError carries the cloid
uv run python -m script.prototypes.hyperliquid_exec place --asset 14740 --direction buy --size 40 --price 0.374 --cloid 0x8db739d3cc1519ad62f0d476d489fa4b --timeout 0.001
```

```sh
# resubmit the same cloid to check duplicate-cloid rejection
uv run python -m script.prototypes.hyperliquid_exec place --asset 14740 --direction buy --size 40 --price 0.374 --cloid 0x8db739d3cc1519ad62f0d476d489fa4b
```

arb config commands:
```sh
# list upcoming three-way soccer fixtures with tokens, coins and metadata URLs
uv run arb-config discover --list --days 7
```

```sh
# review fixtures interactively and write one match card per accepted fixture
uv run arb-config discover --days 7 --force
```

```sh
# build a complete arb_exec TOML from reviewed cards and validate it
uv run arb-config build script/arb_config/matches/ucl-fen-liv-2026-11-04.json --out script/arb_exec/fen_v_liv.toml
```

```sh
# validate a generated config without starting any connection
uv run python -m script.arb_exec script/arb_exec/fen_v_liv.toml --validate
```
