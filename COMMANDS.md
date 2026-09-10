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
