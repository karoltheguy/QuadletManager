#!/usr/bin/env bash
#
# Generate a fresh SSH key pair for the test hosts, replacing any previous one.
#
#   scripts/gen-test-ssh-key.sh [path]   default .cache/test-ssh/id_ed25519
#
# The test hosts grant root through sudo, so their key is made per run and never
# committed (see #500). A running host keeps trusting the key it was started
# with: recreate it after running this.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
key="${1:-$REPO_ROOT/.cache/test-ssh/id_ed25519}"

# `podman-e2e.sh up` and `setup-local` run under sudo, but the tests that read
# the key do not. Hand over to the invoking user so the key belongs to them.
if [ "$(id -u)" -eq 0 ] && [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; then
    exec sudo -u "$SUDO_USER" -- bash "${BASH_SOURCE[0]}" "$key"
fi

mkdir -p -m 700 "$(dirname "$key")"
rm -f "$key" "$key.pub"
ssh-keygen -q -t ed25519 -N "" -C quadletmanager-test -f "$key"
# sshd in the container reads the public half as an unprivileged user.
chmod 644 "$key.pub"
echo "Generated $key"
