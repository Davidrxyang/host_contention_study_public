#!/usr/bin/env bash
# Install the tools the harness needs on a fresh CloudLab Ubuntu node and build c2m.
#
#   scripts/setup_node.sh          print what would be done (default, changes nothing)
#   scripts/setup_node.sh --yes    actually install packages and build
#
# Installs: build tools, numactl, fio, perf (linux-tools for the running kernel),
# ethtool, iperf3, sockperf, perftest (RDMA), rsync, tmux, python3 + matplotlib, and on
# x86 msr-tools (prefetch / boost MSRs). Loads kernel modules: msr (x86), amd_uncore
# (AMD memory counters), xgene_pmu if present (ARM m400; Ubuntu 22.04 does not ship it).
# Does NOT change any CPU/memory/NIC settings; use
# `python3 -m hcs knobs` for those.
set -euo pipefail

HERE="$(cd "$(dirname "$0")/.." && pwd)"
PKGS=(build-essential numactl fio ethtool iperf3 sockperf perftest rdma-core rsync tmux
      ibverbs-utils python3 python3-matplotlib linux-tools-common "linux-tools-$(uname -r)")
# MSRs exist only on x86 (prefetch / boost knobs); ARM has no msr-tools package.
[[ "$(uname -m)" == x86_64 ]] && PKGS+=(msr-tools)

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

run sudo apt-get update
run sudo apt-get install -y "${PKGS[@]}"
run make -C "$HERE/c2m"
# Counter and prefetch access: msr for prefetch control, and AMD's uncore PMUs
# (amd_df, amd_l3, amd_umc) are a module that Ubuntu does not load at boot.
if [[ "$(uname -m)" == x86_64 ]]; then
    run sudo modprobe msr
fi
if grep -q AuthenticAMD /proc/cpuinfo; then
    run sudo modprobe amd_uncore
fi
if [[ "$(uname -m)" == aarch64 ]]; then
    # APM X-Gene (CloudLab m400) memory-controller / L3 PMUs, if the kernel builds them as a module
    run sudo modprobe xgene_pmu || true
fi

if [[ "$APPLY" == 0 ]]; then
    echo
    echo "Dry run only. Re-run with --yes to install and build."
fi
