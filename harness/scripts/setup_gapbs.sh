#!/usr/bin/env bash
# Build GAPBS PageRank and generate the paper's graph, for the gapbs-pr C2M workload.
#
#   scripts/setup_gapbs.sh          print what would be done (default, changes nothing)
#   scripts/setup_gapbs.sh --yes    clone + build into apps/gapbs, write apps/graphs/u25.sg
#
# The graph is the paper's (Sec. 2.1): uniform random, 2^25 nodes, degree 16 (`-u 25`), ~4.3 GB
# on disk and ~5 GB in memory. Generating it needs ~20 GB of RAM and a few minutes, so run this
# only on the node that runs GAPBS (node0), after scripts/setup_node.sh. apps/ is not pushed by
# `hcs remote` and is gitignored.
set -euo pipefail

HERE="$(cd "$(dirname "$0")/.." && pwd)"
REPO=https://github.com/sbeamer/gapbs.git
COMMIT=941462c7c42e786e4e006a9211b0576ef78d23f7   # master on 2026-11-23
SCALE=25

run() {
    if [[ "${APPLY:-0}" == 1 ]]; then
        echo "+ $*"
        "$@"
    else
        echo "would run: $*"
    fi
}

APPLY=0
[[ "${1:-}" == "--yes" ]] && APPLY=1

if [[ ! -d "$HERE/apps/gapbs/.git" ]]; then
    run mkdir -p "$HERE/apps"
    run git clone -q "$REPO" "$HERE/apps/gapbs"
fi
run git -C "$HERE/apps/gapbs" checkout -q "$COMMIT"
run make -C "$HERE/apps/gapbs" pr converter
run mkdir -p "$HERE/apps/graphs"
if [[ -s "$HERE/apps/graphs/u$SCALE.sg" ]]; then
    echo "apps/graphs/u$SCALE.sg already exists, keeping it"
else
    run "$HERE/apps/gapbs/converter" -u "$SCALE" -b "$HERE/apps/graphs/u$SCALE.sg"
fi
if [[ "$APPLY" == 1 ]]; then
    # Sanity check: load the graph and run 2 PageRank trials on all cores.
    "$HERE/apps/gapbs/pr" -f "$HERE/apps/graphs/u$SCALE.sg" -n 2 | tail -4
fi
