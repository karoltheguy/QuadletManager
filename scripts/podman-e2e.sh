#!/usr/bin/env bash
#
# Local driver for the `podman` test suite.
#
# Deliberately does NOT use compose. A podman-only dev machine has no compose
# provider at all (`podman compose` looks for a docker-compose binary that is
# not there), so every `docker compose -f docker-compose.test.yml` line in the
# docs is unrunnable there. Plain `podman run` works today. The compose profile
# in docker-compose.test.yml is kept for CI, where the app container has to
# reach this host by service name.
#
# Two targets, one test suite. See docs/TESTING.md.
#   A) container (default): localhost:2223, user `editor`. What CI runs.
#   B) loopback (opt-in):   localhost:22, user `quadlet-test`, native podman.
#
# For the browser (`e2e`) suite, use scripts/browser-e2e.sh instead. It
# provisions an app the same way but seeds no podman host.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

IMAGE=quadletmanager-podman-host:local
CONTAINER=qm-podman-host
SSH_PORT=2223
TEST_KEY=.cache/test-ssh/id_ed25519
LOOPBACK_USER=quadlet-test
# Separate from TEST_KEY, which every `up` replaces.
LOOPBACK_KEY=.cache/test-ssh/loopback_ed25519
SUDOERS_FILE=/etc/sudoers.d/quadlet-test
SUDOERS_TEMPLATE="$REPO_ROOT/deploy/quadlet-manager.sudoers"

# Rootful podman for BOTH build and run, via one variable, for two reasons:
#
# 1. Image store. A rootless build puts the image in carol's store; `sudo podman
#    run` then looks in root's store and reports "image not found".
# 2. File capabilities. An unprivileged build cannot write security.capability
#    xattrs, so a rootless build strips cap_setuid from newuidmap. The image
#    still boots; only rootless podman *inside* it breaks. Dockerfile.podman-host
#    asserts this, so a rootless build now fails fast rather than mysteriously.
#
# Rootful is also simply the reliable choice here: it is the equivalent of
# Docker's privileged mode, whereas rootless podman-in-podman with systemd as
# PID 1 is the flakiest configuration available. Do not "simplify" this.
# Consequence worth knowing: the host container is therefore invisible to a
# plain `podman ps` run as your own user. Use `sudo podman ps`, or `$0 status`.
PODMAN="sudo podman"

log()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[33mwarning: %s\033[0m\n' "$*" >&2; }
die()  { printf '\033[31merror: %s\033[0m\n' "$*" >&2; exit 1; }

usage() {
    cat <<'EOF'
Usage: scripts/podman-e2e.sh <command> [args]

Container target (default, matches CI):
  up                    build the image and start the podman host
  status                is the host reachable? (no sudo needed)
  down                  stop and remove the container
  test [pytest args]    run `pytest -m podman`; provisions a seeded scratch
                        app unless QM_APP_URL is already set
  shell                 ssh into the target with the test key
  logs [args]           journalctl from inside the container

Loopback target (opt-in local fast path, needs sudo):
  setup-local           create the throwaway quadlet-test user and its access
  teardown-local        undo setup-local completely

Environment (read identically here and in tests/podman/conftest.py):
  QM_PODMAN_HOST   default localhost:2223   host:port of the target
  QM_PODMAN_USER   default editor           ssh user
  QM_PODMAN_KEY    default .cache/test-ssh/id_ed25519
  QM_PODMAN_NARROW_USER  default narrow     ssh user for the sudo policy test
  QM_APP_URL       unset (auto-provisioned)  base URL of an already-running,
                   already-seeded app; when unset, `test` starts its own
EOF
}

# --------------------------------------------------------------------------
# Container target
# --------------------------------------------------------------------------

cmd_up() {
    # Ask for the password up front. Sudo's credential cache is 5 minutes by
    # default and a cold Fedora build can outrun it, so without this the build
    # succeeds and then `podman run` re-prompts partway through the script --
    # which looks like a hang or a crash rather than a password prompt.
    #
    # `up` and `down` are the only subcommands that need root at all. The
    # iteration loop (test, shell, logs) never does.
    if ! sudo -n true 2>/dev/null; then
        log "Rootful podman is required to build and run the host (see the comment above)"
        sudo -v || die "cannot obtain sudo; try the loopback target instead: sudo $0 setup-local"
    fi

    log "Building $IMAGE (rootful, see comment in this script)"
    $PODMAN build -f Dockerfile.podman-host -t "$IMAGE" .

    if $PODMAN container exists "$CONTAINER" 2>/dev/null; then
        log "Removing the previous $CONTAINER"
        $PODMAN rm -f "$CONTAINER" >/dev/null
    fi

    log "Generating this run's SSH key"
    "$SCRIPT_DIR/gen-test-ssh-key.sh" "$REPO_ROOT/$TEST_KEY"

    log "Starting $CONTAINER on port $SSH_PORT"
    # --privileged + /dev/fuse: required to run podman inside this container.
    #   Accepted, test-only risk (see #159).
    # --cgroupns=private: let the nested systemd own its own cgroup namespace.
    #   Deliberately no /sys/fs/cgroup bind mount. On a cgroup v2 host that
    #   read-only bind prevents nested podman from delegating cgroups.
    $PODMAN run -d -t --name "$CONTAINER" \
        --privileged --cgroupns=private --device /dev/fuse \
        --security-opt seccomp=unconfined --security-opt label=disable \
        --tmpfs /run --tmpfs /tmp \
        -v "$REPO_ROOT/$TEST_KEY.pub:/etc/ssh/quadlet-test.pub:ro" \
        -p "127.0.0.1:${SSH_PORT}:22" \
        "$IMAGE" /usr/sbin/init >/dev/null

    wait_ready
}

# Readiness, in the same order the CI gate uses: systemd up, ssh answering,
# rootless podman actually usable. Each stage failing means something different.
wait_ready() {
    log "Waiting for systemd"
    for _ in $(seq 1 60); do
        state="$($PODMAN exec "$CONTAINER" systemctl is-system-running 2>/dev/null || true)"
        case "$state" in
            running) break ;;
            degraded)
                # The image masks the container-impossible kernel mounts, so
                # degraded now means something genuinely failed.
                $PODMAN exec "$CONTAINER" systemctl --failed --no-pager || true
                die "systemd came up degraded; see the failed units above"
                ;;
        esac
        sleep 2
    done
    [ "${state:-}" = "running" ] || die "systemd did not reach running in 120s"

    log "Waiting for sshd on $SSH_PORT"
    for _ in $(seq 1 30); do
        if ssh_target true 2>/dev/null; then break; fi
        sleep 2
    done
    if ! ssh_target true 2>/dev/null; then
        # Re-run with stderr visible; a silent retry loop hides the one line
        # that says whether this is a refused connection or a rejected key.
        ssh_target true || true
        die "cannot ssh to $(target_user)@localhost:$SSH_PORT"
    fi

    log "Checking rootless podman as editor"
    if ! ssh_target 'podman info >/dev/null 2>&1'; then
        ssh_target 'podman info' || true
        die "rootless podman is not usable (linger? newuidmap filecaps?)"
    fi

    # The build-time preload should have populated both stores. If the load unit
    # failed, fall back to a live pull rather than failing the whole run.
    if ! ssh_target 'podman image exists quay.io/quay/busybox:latest'; then
        warn "preloaded image missing from the rootless store; pulling"
        ssh_target 'podman pull quay.io/quay/busybox:latest'
    fi
    if ! ssh_target 'sudo podman image exists quay.io/quay/busybox:latest'; then
        warn "preloaded image missing from the rootful store; pulling"
        ssh_target 'sudo podman pull quay.io/quay/busybox:latest'
    fi

    log "Ready: $($PODMAN exec "$CONTAINER" cat /etc/podman-version)"

    # Say this out loud. The container runs under ROOTFUL podman, and rootful
    # and rootless have entirely separate container stores, so a plain
    # `podman ps` as your own user shows nothing at all and the host looks like
    # it failed to start.
    cat <<EOF

The host runs under rootful podman, so your own \`podman ps\` will NOT show it.
  see it:     sudo podman ps
  check it:   $0 status
  run tests:  $0 test
EOF
}

cmd_status() {
    # Deliberately does not use sudo. Reachability over SSH is the thing that
    # actually matters to the tests, and checking it needs no password.
    local host port
    host="$(target_host)"; port="$(target_port)"

    if ! (exec 3<>"/dev/tcp/$host/$port") 2>/dev/null; then
        echo "DOWN: nothing listening on $host:$port"
        echo "  start it with: sudo $0 up"
        return 1
    fi
    echo "port $host:$port is open"

    if ! ssh_target true 2>/dev/null; then
        echo "DOWN: port is open but ssh failed"
        ssh_target true || true
        return 1
    fi

    echo "UP: $(ssh_target 'podman --version') as $(ssh_target whoami)"
    echo "rootless podman inside: $(ssh_target 'podman info --format "{{.Host.Security.Rootless}}"' 2>/dev/null)"
    echo
    echo "Note: this container runs under rootful podman. Your own \`podman ps\`"
    echo "will not list it; use \`sudo podman ps\`."
}

cmd_down() {
    log "Removing $CONTAINER"
    $PODMAN rm -f "$CONTAINER" 2>/dev/null || true
}

cmd_logs() {
    # Over SSH rather than `podman exec`, for two reasons: it needs no root on
    # the dev machine, and it works unchanged against the loopback target.
    # Falls back to an unprivileged journalctl because the loopback target's
    # sudoers allowlist deliberately permits only `journalctl -u *`.
    local args="${*:---no-pager -n 200}"
    ssh_target "sudo journalctl $args 2>/dev/null || journalctl $args"
}

# --------------------------------------------------------------------------
# Target-agnostic helpers
# --------------------------------------------------------------------------

target_host() { echo "${QM_PODMAN_HOST:-localhost:2223}" | cut -d: -f1; }
target_port() {
    local hp="${QM_PODMAN_HOST:-localhost:2223}"
    case "$hp" in *:*) echo "${hp##*:}" ;; *) echo 22 ;; esac
}
target_user() { echo "${QM_PODMAN_USER:-editor}"; }
target_key()  { echo "${QM_PODMAN_KEY:-$TEST_KEY}"; }

_KEY_COPY=""
_APP_PID=""
_APP_DIR=""

# One EXIT trap for the whole script. ensure_key_copy used to install its own,
# and a second `trap ... EXIT` anywhere would silently replace it and leak the
# private key copy.
cleanup() {
    [ -n "$_APP_PID" ] && kill "$_APP_PID" 2>/dev/null
    [ -n "$_APP_DIR" ] && rm -rf "$_APP_DIR"
    [ -n "$_KEY_COPY" ] && rm -f "$_KEY_COPY"
    return 0
}
trap cleanup EXIT

# ssh refuses a private key that is readable by group or other, and falls back
# to password auth. QM_PODMAN_KEY may name such a file, so copy it to a private
# temp file rather than chmod-ing a file the developer owns.
#
# MUST be called as a plain statement, never as `$(ensure_key_copy)`. Command
# substitution runs the function in a subshell, so the assignment below would be
# discarded, and, worse, the subshell exiting fires the same shared EXIT trap
# and deletes the key before ssh ever opened it. The symptom is
# "Identity file /tmp/tmp.XXXX not accessible" followed by a permission-denied,
# which reads like a broken key rather than a shell scoping mistake.
ensure_key_copy() {
    if [ -z "$_KEY_COPY" ] || [ ! -f "$_KEY_COPY" ]; then
        _KEY_COPY="$(mktemp)"
        chmod 600 "$_KEY_COPY"
        cat "$(target_key)" > "$_KEY_COPY"
    fi
}

ssh_target() {
    # BatchMode=yes and publickey-only are not optional. Without them, a key
    # that ssh declines to use turns into an interactive password prompt --
    # and because DISPLAY is set, ssh pops a *graphical* one, once per retry
    # in the readiness loop, asking for the container account's password.
    ensure_key_copy
    ssh -i "$_KEY_COPY" -p "$(target_port)" \
        -o BatchMode=yes \
        -o PreferredAuthentications=publickey \
        -o PasswordAuthentication=no \
        -o KbdInteractiveAuthentication=no \
        -o StrictHostKeyChecking=no \
        -o UserKnownHostsFile=/dev/null \
        -o LogLevel=ERROR \
        "$(target_user)@$(target_host)" "$@"
}

cmd_shell() {
    log "ssh $(target_user)@$(target_host):$(target_port)"
    ssh_target
}

free_port() {
    python -c 'import socket; s = socket.socket(); s.bind(("localhost", 0)); print(s.getsockname()[1]); s.close()'
}

wait_for_app() {
    local url="$1"
    for _ in $(seq 1 30); do
        if curl -sS -o /dev/null "$url/" 2>/dev/null; then
            return 0
        fi
        sleep 1
    done
    return 1
}

start_scratch_app() {
    _APP_DIR="$(mktemp -d)"
    export QUADLET_DB_PATH="$_APP_DIR/app.db"
    # The seeder and the app must share this, or the encrypted SSH key cannot
    # be decrypted and the host is unreachable from the UI while staying
    # reachable from the service-level tests.
    export QUADLET_MASTER_KEY="${QUADLET_MASTER_KEY:-$(python -c "print('0'*64)")}"

    PYTHONPATH=. python -c "import asyncio, core.database as d; asyncio.run(d.init_db())"

    QM_SEED_PODMAN=1 QM_PODMAN_HOST="$(target_host):$(target_port)" \
        QM_PODMAN_USER="$(target_user)" QM_PODMAN_KEY="$(target_key)" \
        PYTHONPATH=. python scripts/seed_test_db.py

    local port; port="$(free_port)"
    export QM_APP_URL="http://localhost:$port"

    DEV_AUTO_LOGIN=1 PYTHONPATH=. python -m uvicorn main:app --port "$port" \
        > "$_APP_DIR/uvicorn.log" 2>&1 &
    _APP_PID=$!

    if ! wait_for_app "$QM_APP_URL"; then
        cat "$_APP_DIR/uvicorn.log" >&2
        die "the scratch app did not start; see the uvicorn log above"
    fi
}

cmd_test() {
    if [ -z "${QM_APP_URL:-}" ]; then
        start_scratch_app
    else
        log "QM_APP_URL is already set; using the app at $QM_APP_URL"
    fi
    log "pytest -m podman against $(target_user)@$(target_host):$(target_port)"
    # Not a plain `tests/`: that would be collected on top of a path in "$@".
    PYTHONPATH=. python -m pytest -o testpaths=tests -m podman "$@"
}

# --------------------------------------------------------------------------
# Loopback target
# --------------------------------------------------------------------------

# A dedicated throwaway user, never the developer's own account: the global-scope
# tests write to the real /etc/containers/systemd on this machine.
cmd_setup_local() {
    [ "$(id -u)" -eq 0 ] || die "setup-local must run as root (sudo $0 setup-local)"

    log "Preparing the loopback target"
    local changed=()

    if id "$LOOPBACK_USER" >/dev/null 2>&1; then
        echo "user $LOOPBACK_USER already exists, leaving it alone"
    else
        useradd -m -s /bin/bash "$LOOPBACK_USER"
        changed+=("created user $LOOPBACK_USER")
    fi

    local home; home="$(getent passwd "$LOOPBACK_USER" | cut -d: -f6)"

    # Linger, so /run/user/<uid> exists for a non-interactive SSH session.
    # Without it every rootless command returns nothing at all.
    if [ -e "/var/lib/systemd/linger/$LOOPBACK_USER" ]; then
        echo "linger already enabled"
    else
        loginctl enable-linger "$LOOPBACK_USER"
        changed+=("enabled linger for $LOOPBACK_USER")
    fi

    install -d -m 700 -o "$LOOPBACK_USER" -g "$LOOPBACK_USER" "$home/.ssh"
    local authkeys="$home/.ssh/authorized_keys"
    "$SCRIPT_DIR/gen-test-ssh-key.sh" "$REPO_ROOT/$LOOPBACK_KEY"
    local pubkey; pubkey="$(cat "$REPO_ROOT/$LOOPBACK_KEY.pub")"

    # The key options are load-bearing, not hygiene.
    #
    # This account's sudoers allowlist below is root-equivalent by design: `tee
    # /etc/containers/systemd/*` plus `daemon-reload` plus `systemctl start *`
    # is a unit file and a way to run it. So whoever holds this key has root on
    # this machine, and an unrestricted entry would let them use it from
    # anywhere that can reach port 22.
    #
    # from= is enforced by sshd and the loopback target only ever connects from
    # 127.0.0.1, so it costs the tests nothing. `restrict` drops port, agent and
    # X11 forwarding; `pty` is added back solely so `podman-e2e.sh shell` still
    # works. The app itself needs neither: services/ssh_manager.py is plain
    # asyncssh exec, no sftp and no pty.
    local keyopts='from="127.0.0.1,::1",restrict,pty'
    # Overwrite, never append: this account exists only for the tests, and an
    # earlier setup may have authorized the key that used to be public (#500).
    printf '%s %s\n' "$keyopts" "$pubkey" > "$authkeys"
    changed+=("authorized a new key in $authkeys, restricted to loopback")
    chown "$LOOPBACK_USER:$LOOPBACK_USER" "$authkeys"
    chmod 600 "$authkeys"

    # The published allowlist rather than NOPASSWD:ALL, which is what makes this
    # target able to notice a policy too small to run the app. It is no longer
    # the only such check: Dockerfile.podman-host now carries a `narrow` account
    # installing the same file, so CI can see it too.
    #
    # Substituted from deploy/quadlet-manager.sudoers, the file a real server
    # installs, so this target is guaranteed to be testing the published policy
    # and not a copy of it that has drifted.
    [ -f "$SUDOERS_TEMPLATE" ] || die "missing $SUDOERS_TEMPLATE"
    sed "s/%AGENT%/$LOOPBACK_USER/g" "$SUDOERS_TEMPLATE" > "$SUDOERS_FILE"
    grep -q "^$LOOPBACK_USER ALL=(ALL) NOPASSWD:" "$SUDOERS_FILE" \
        || die "$SUDOERS_FILE has no rules after substitution; did $SUDOERS_TEMPLATE change its placeholder?"
    chmod 440 "$SUDOERS_FILE"
    visudo -cf "$SUDOERS_FILE" >/dev/null || die "generated an invalid $SUDOERS_FILE"
    changed+=("wrote $SUDOERS_FILE from $SUDOERS_TEMPLATE")

    log "Done. Changes made:"
    if [ "${#changed[@]}" -eq 0 ]; then
        echo "  (none, already set up)"
    else
        printf '  - %s\n' "${changed[@]}"
    fi
    cat <<EOF

Undo everything with:
  sudo $0 teardown-local

Run the suite against this target with:
  QM_PODMAN_HOST=localhost:22 QM_PODMAN_USER=$LOOPBACK_USER \\
    QM_PODMAN_KEY=$LOOPBACK_KEY \\
    QM_PODMAN_NARROW_USER=$LOOPBACK_USER \\
    PYTHONPATH=. python -m pytest tests/ -m podman -v

QM_PODMAN_NARROW_USER is what tests/podman/test_sudo_policy.py connects as. On
this target the SSH account already holds exactly the published allowlist, so it
is its own narrow account; on the container target the default (\`narrow\`) is a
separate unprivileged account.
EOF
}

cmd_teardown_local() {
    [ "$(id -u)" -eq 0 ] || die "teardown-local must run as root (sudo $0 teardown-local)"

    log "Undoing the loopback target"
    if id "$LOOPBACK_USER" >/dev/null 2>&1; then
        loginctl disable-linger "$LOOPBACK_USER" 2>/dev/null || true
        # Stop the lingering user manager before removing the account, or
        # userdel refuses on "user is currently used by process".
        loginctl terminate-user "$LOOPBACK_USER" 2>/dev/null || true
        sleep 1
        userdel -r "$LOOPBACK_USER" 2>/dev/null || warn "userdel failed; check $LOOPBACK_USER by hand"
        echo "  - removed user $LOOPBACK_USER and its home"
    else
        echo "  - user $LOOPBACK_USER already absent"
    fi

    if [ -f "$SUDOERS_FILE" ]; then
        rm -f "$SUDOERS_FILE"
        echo "  - removed $SUDOERS_FILE"
    fi
    rm -f "$REPO_ROOT/$LOOPBACK_KEY" "$REPO_ROOT/$LOOPBACK_KEY.pub"

    # The loopback target writes global-scope units to the real machine. If a
    # run crashed mid-way they are still here. Report, never auto-delete.
    local leaked
    leaked="$(ls /etc/containers/systemd/ 2>/dev/null | grep '^e2e-' || true)"
    if [ -n "$leaked" ]; then
        warn "leftover e2e- units in /etc/containers/systemd:"
        echo "$leaked" | sed 's/^/      /'
        warn "remove them by hand, then run: systemctl daemon-reload"
    fi
}

# --------------------------------------------------------------------------

case "${1:-}" in
    up)             shift; cmd_up "$@" ;;
    status)         shift; cmd_status "$@" ;;
    down)           shift; cmd_down "$@" ;;
    test)           shift; cmd_test "$@" ;;
    shell)          shift; cmd_shell "$@" ;;
    logs)           shift; cmd_logs "$@" ;;
    setup-local)    shift; cmd_setup_local "$@" ;;
    teardown-local) shift; cmd_teardown_local "$@" ;;
    -h|--help|help|"") usage ;;
    *)              usage; exit 1 ;;
esac
