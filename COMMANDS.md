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

incident runbook:
```sh
# 1. stop the armed process (Ctrl-C or SIGTERM); do not restart it yet
# 2. read the advisory snapshot: no venue connection is opened
uv run python -m script.info.status

# 3. find the last EXEC/EXPOSURE line for the pair. Every leg now prints its
#    oid and cloid; an `unknown` leg is the one to reconcile first.
grep -E "EXEC pair <id>|EXPOSURE pair <id>" logs/arb_exec/*.log | tail -20

# 4. read the venue positions read-only. A non-flat account refuses the next arm.
uv run python -m script.info.balances
uv run python -m script.info.polymarket

# 5. flatten the named instrument at the venue UI, then re-run step 4 until the
#    whole account is flat. `--arm` refuses any nonzero holding, configured or not.
# 6. only then re-arm: uv run python -m script.arb_exec <config.toml> --arm

# Never place a manual hedge from this repository without stating venue, asset,
# direction, size and price first. A transaction must end with `tx made`.
```

secret rotation:
```sh
# rotate the host root password in the provider console, then switch sshd to
# key-only authentication (PasswordAuthentication no,
# PermitRootLogin prohibit-password) before reconnecting with the new key.
# If this workstation was shared, rotate DOSAI_PK and lock down the wallet.
chmod 600 .env

# block the commit if a tracked file still contains a PEM key, a pw: line or a
# 64-hex private key; only paths and rule names are printed
uv run python script/security/scan.py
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

hyperliquid outcome lookup (manual token id review):
```sh
# find the contest triplet for a fixture; the middle id must be sportsContestDraw2
# and the pair must be Participant2(home), draw, Participant2(away). Single-team
# decoys (sportsTournamentParticipant) and fallback/other outcomes show up here too.
curl -s -X POST https://api.hyperliquid.xyz/info \
  -H 'Content-Type: application/json' \
  -d '{"type":"outcomeMeta"}' \
| tr '}' '\n' | grep -E '"outcome":[0-9]+,' | grep -iE 'liverpool|fenerbahce' \
| sed 's/,"sideSpecs.*//'
```

```sh
# confirm the six coins for a triplet (start outcome id 22240) exist and price
# sanely: each YES/NO pair should sum to about 1. A wrong id returns an empty
# book, not an error.
for coin in '#222400' '#222401' '#222410' '#222411' '#222420' '#222421'; do
  printf '%s ' "$coin"
  curl -s -X POST https://api.hyperliquid.xyz/info \
    -H 'Content-Type: application/json' \
    -d "{\"type\":\"l2Book\",\"coin\":\"$coin\"}" \
  | grep -o '"coin":"[^"]*"\|"px":"[^"]*"' | head -2 | tr '\n' ' '
  echo
done
```

