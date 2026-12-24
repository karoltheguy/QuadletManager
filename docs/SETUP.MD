# Setup Guide

To successfully run QuadletManager, your target servers need to allow the agent (SSH User) to run `systemctl` commands and read/write files in `/etc/containers/systemd/` without a password prompt.

> [!IMPORTANT]
> **Managing the Local Host (Loopback Connection):**
> If you are running QuadletManager inside a container (using Podman/Docker) and want to manage the host machine it is running on:
> - Do not use `localhost` or `127.0.0.1` as the server IP, as that refers to the container itself.
> - For **Podman**, use **`host.containers.internal`** as the IP/hostname in the settings panel.
> - For **Docker**, use **`host.docker.internal`** (you may need to add `extra_hosts: ["host.docker.internal:host-gateway"]` to your `docker-compose.yml` or container configuration flags on Linux).
> - Make sure the host's SSH service is running, and your public SSH key is added to the host's `authorized_keys` file.

## 1. Create a Dedicated User (Recommended)
On your target server:
```bash
sudo useradd -m -s /bin/bash quadlet-agent
```
Add your QuadletManager's public SSH key to `/home/quadlet-agent/.ssh/authorized_keys`.

## 2. Rootless Quadlets (No Sudo)
For user-level quadlets, no special permissions are required. The agent will read/write dynamically to:
`~/.config/containers/systemd/`

## 3. Global Quadlets (Sudoers Setup)
To manage system-wide Quadlets, you must grant the agent (`quadlet-agent`) passwordless sudo access strictly for `systemd` and `tee` interactions.

These rules ship as [`deploy/quadlet-manager.sudoers`](../deploy/quadlet-manager.sudoers), with `%AGENT%` where the account name goes. Install it rather than retyping it:

```bash
sed 's/%AGENT%/quadlet-agent/' deploy/quadlet-manager.sudoers \
  | sudo tee /etc/sudoers.d/quadlet-manager >/dev/null
sudo chmod 440 /etc/sudoers.d/quadlet-manager
sudo visudo -cf /etc/sudoers.d/quadlet-manager
```

For reference, that grants the following. This is the only place the rules are
written out a second time, and `tests/test_sudo_allowlist_sync.py` fails if this
copy drifts from the file above:

```bash
# Reload units after a write, and drive the units themselves.
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/systemctl daemon-reload
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/systemctl start *
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/systemctl stop *
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/systemctl restart *
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/systemctl status *
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/systemctl show *
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/journalctl -u *

# Write quadlet files, and nothing outside the quadlet directory.
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/tee /etc/containers/systemd/*
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/rm -f /etc/containers/systemd/*

# List and read what's already on disk.
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/find /etc/containers/systemd -type f -maxdepth 1
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/cat /etc/containers/systemd/*

# Two literal stat shapes rather than one -c * rule, so the format string
# can't be anything a caller likes: a single path, and a batch form.
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/stat -c %Y /etc/containers/systemd/*
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/stat -c %n\ %Y /etc/containers/systemd/*

# The only shape this call site ever emits, so no wildcard is needed.
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/mkdir -p /etc/containers/systemd

# Read resource usage for global-scope containers.
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/podman stats *

# List running containers. Also the only shape this call site emits.
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/podman ps --format json

# Check for and apply image updates in the global scope (#519). Exact shapes,
# so no other option can be added.
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/podman auto-update --dry-run --format json
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/podman auto-update --format json

# Pull the latest image of a global-scope container before restarting it (#518).
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/podman pull -- *

# Drive global-scope pods.
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/podman pod start *
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/podman pod stop *
quadlet-agent ALL=(ALL) NOPASSWD: /usr/bin/podman pod restart *
```

## 4. Installation
Before running the application, you need to set up a Python virtual environment and install the required dependencies:

```bash
python3 -m venv venv
source venv/bin/activate
pip install --only-binary :all: --require-hashes -r requirements.txt
```

## 5. Setting the Master Key
On your host machine, you **must** export the Master Key or set it in your `config.yaml` before booting the FastAPI app to decrypt DB SSH keys correctly.

```bash
export QUADLET_MASTER_KEY="a_secure_256_bit_hex_string_here"
uvicorn main:app --host 0.0.0.0 --port 8000
```

If `QUADLET_MASTER_KEY` is not set, the app falls back to an auto-generated dev key persisted to a `master.key` file (mode 0600) next to `quadlets.db`, so the same key survives restarts. This is convenient for local development but is **not recommended for production**. Both `quadlets.db` and `master.key` are sensitive files and must be protected and backed up together — anyone who obtains `master.key` can decrypt the SSH private keys stored in the database.

## 6. Application Login
Upon first startup, the database is seeded with two default users:
- **Username:** `admin` | **Password:** `admin` (Role: Editor)
- **Username:** `viewer` | **Password:** `viewer` (Role: Viewer)

You will be prompted via HTTP Basic Authentication when loading the dashboard. Please change these passwords if deploying in production.

### Behind a reverse proxy

Failed logins are throttled per client address (see `login_max_failures` in
docs/ARCHITECTURE.md). uvicorn takes that address from `X-Forwarded-For` only
when the request comes from a trusted proxy, listed in `FORWARDED_ALLOW_IPS`
(default `127.0.0.1,::1`):

- A proxy on the same host, talking to the app over loopback, needs nothing.
- A proxy on another address, such as another container or host: set
  `FORWARDED_ALLOW_IPS` to that proxy's exact IP or CIDR. Otherwise every user
  appears to come from the proxy, and one attacker's failures get everyone
  refused.
- Never set it to `*` when clients can reach the app directly: anyone could
  then send their own `X-Forwarded-For` and dodge the per-client limit.
