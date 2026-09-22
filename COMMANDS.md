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
uv run python -m script.exec place --asset 14740 --direction buy --size 40 --price 0.374
```

```sh
# cancel order by cloid
uv run python -m script.exec cancel-by-cloid --asset 14740 --cloid 0x8db739d3cc1519ad62f0d476d489fa4b
```
