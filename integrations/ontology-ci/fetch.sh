#!/usr/bin/env bash
# The git and GitHub reads both loom-ontology jobs make before they call Loom, each to a
# file, then the flags their resolution lines ask for:
#
#   bash fetch.sh OUT SINCE END
#
# SINCE is the commit whose file is the base, '' for no base; END is where the commits
# end: the default branch in a plan's merge commit (HEAD^1), the pushed commit in an
# apply. With a base it writes OUT/base.yaml and the first-parent commits of SINCE..END,
# oldest first, to OUT/commits.txt; with none it reads the commits the job wrote there.
# Each commit's message and pull requests go to OUT/commits, which `render.py resolutions`
# turns into OUT/flags. The first read that fails ends the script with its code, so the
# job says a git or GitHub call failed and asks Loom for no plan. ONTOLOGY_PATH and RENDER
# come from the workflow's env.

out=$1 since=$2 end=$3
if [ -n "$since" ]; then
  git show "$since:$ONTOLOGY_PATH" >"$out/base.yaml" || exit
  git log --first-parent --reverse --format=%H "$since..$end" >"$out/commits.txt" || exit
fi
mapfile -t commits <"$out/commits.txt"
for i in "${!commits[@]}"; do
  git log -1 --format=%B "${commits[i]}" >"$out/commits/$i.${commits[i]}.message" || exit
done
# Each commit's pull requests, 100 commits to a call: every workflow in the repository
# shares GITHUB_TOKEN's 1,000 requests an hour, and a blocked apply's range grows by one
# commit at each push.
for ((i = 0; i < ${#commits[@]}; i += 100)); do
  query=$(python -P "$RENDER" pulls-query "${commits[@]:i:100}") || exit
  gh api graphql -f query="$query" >"$out/commits/$i.pulls.json" || exit
done
python -P "$RENDER" resolutions "$out"
