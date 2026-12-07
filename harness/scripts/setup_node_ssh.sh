#!/usr/bin/env bash
# Let this node ssh to its peer without your laptop's agent, so overnight network
# experiments and queue waits keep working after you disconnect.
#
# Run on node0 while logged in with agent forwarding (ssh -A), as your user, not root:
#   scripts/setup_node_ssh.sh [PEER]          print what would be done (default)
#   scripts/setup_node_ssh.sh [PEER] --yes    do it
#
# It creates a passphrase-less key ~/.ssh/hcs_node_key on this node only (CloudLab
# nodes are wiped at termination), adds an ssh config entry for the experiment
# nodes, installs the public key on PEER using your forwarded agent, and then
# checks that ssh to PEER works with the agent disabled.
set -euo pipefail

PEER=node1
APPLY=0
for a in "$@"; do
    case "$a" in
        --yes) APPLY=1 ;;
        *) PEER="$a" ;;
    esac
done

if [[ $EUID -eq 0 ]]; then
    echo "run this as your own user, not root" >&2
    exit 1
fi

KEY="$HOME/.ssh/hcs_node_key"
CONF="$HOME/.ssh/config"
MARK="# hcs: experiment nodes"

if [[ "$APPLY" == 0 ]]; then
    echo "would create $KEY (ed25519, no passphrase) if missing"
    echo "would add to $CONF: Host node0 node1 10.10.1.* -> IdentityFile $KEY, StrictHostKeyChecking accept-new"
    echo "would append ${KEY}.pub to $PEER:~/.ssh/authorized_keys (via your forwarded agent)"
    echo "would test: ssh -o BatchMode=yes $PEER true, with the agent disabled"
    echo
    echo "Dry run only. Re-run with --yes."
    exit 0
fi

if [[ -z "${SSH_AUTH_SOCK:-}" ]]; then
    echo "no forwarded agent: log in to this node with 'ssh -A' first" >&2
    exit 1
fi

mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
[[ -f "$KEY" ]] || ssh-keygen -q -t ed25519 -N '' -C "hcs-$(hostname -s)" -f "$KEY"

if ! grep -qxF "$MARK" "$CONF" 2>/dev/null; then
    cat >> "$CONF" <<EOF

$MARK
Host node0 node1 10.10.1.*
    IdentityFile $KEY
    StrictHostKeyChecking accept-new
EOF
    chmod 600 "$CONF"
fi

PUB="$(cat "${KEY}.pub")"
ssh -o StrictHostKeyChecking=accept-new "$PEER" \
    "mkdir -p ~/.ssh && chmod 700 ~/.ssh && touch ~/.ssh/authorized_keys && \
     (grep -qxF '$PUB' ~/.ssh/authorized_keys || echo '$PUB' >> ~/.ssh/authorized_keys) && \
     chmod 600 ~/.ssh/authorized_keys"

if SSH_AUTH_SOCK= ssh -o BatchMode=yes "$PEER" true; then
    echo "OK: $(hostname -s) -> $PEER works without your agent"
else
    echo "FAILED: ssh to $PEER without the agent did not work" >&2
    exit 1
fi
