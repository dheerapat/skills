#!/usr/bin/env bash
set -euo pipefail
umask 077

# This installer must be reviewed and run manually by the machine owner.
# It installs a copy of the broker into root-owned locations; the service never
# executes code from this checkout after installation.

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Run this as root from a trusted terminal after reviewing the installer." >&2
  exit 1
fi

if [[ -z "${AGENT_USER:-}" ]]; then
  echo "Set AGENT_USER to the unprivileged OS account that will run the agent." >&2
  exit 1
fi
if [[ "$AGENT_USER" == "root" ]]; then
  echo "AGENT_USER must not be root." >&2
  exit 1
fi

if ! command -v systemctl >/dev/null 2>&1; then
  echo "This installer requires systemd." >&2
  exit 1
fi

if ! id "$AGENT_USER" >/dev/null 2>&1; then
  echo "Could not find AGENT_USER account: $AGENT_USER" >&2
  exit 1
fi
AGENT_HOME="$(getent passwd "$AGENT_USER" | cut -d: -f6)"
if [[ -n "$AGENT_HOME" && ( -e "$AGENT_HOME/.pgpass" || -L "$AGENT_HOME/.pgpass" ) ]]; then
  echo "Remove or securely move $AGENT_HOME/.pgpass before installing; the agent account must not retain DB credentials." >&2
  exit 1
fi

AGENT_GROUPS=" $(id -nG "$AGENT_USER") "
for privileged_group in docker podman lxd incus-admin disk libvirt kvm; do
  if [[ "$AGENT_GROUPS" == *" $privileged_group "* ]]; then
    echo "AGENT_USER belongs to '$privileged_group', which may grant root-equivalent access." >&2
    echo "Use an agent account with no sudo, Docker, or other administrative access." >&2
    exit 1
  fi
done
AGENT_UID="$(id -u "$AGENT_USER")"
AGENT_GIDS=" $(id -G "$AGENT_USER") "
for privileged_socket in /run/docker.sock /var/run/docker.sock /run/podman/podman.sock; do
  if [[ -S "$privileged_socket" ]]; then
    socket_uid="$(stat -c %u "$privileged_socket")"
    socket_gid="$(stat -c %g "$privileged_socket")"
    socket_mode="$(stat -c %a "$privileged_socket")"
    socket_mode_value=$((8#$socket_mode))
    if { [[ "$socket_uid" == "$AGENT_UID" ]] && (( socket_mode_value & 0200 )); } || { [[ "$AGENT_GIDS" == *" $socket_gid "* ]] && (( socket_mode_value & 0020 )); } || (( socket_mode_value & 0002 )); then
      echo "AGENT_USER can write to $privileged_socket, which may provide root-equivalent host access." >&2
      echo "Use an agent account without access to a privileged container-engine socket." >&2
      exit 1
    fi
  fi
done
if command -v sudo >/dev/null 2>&1; then
  SUDO_RULES="$(LC_ALL=C sudo -l -U "$AGENT_USER" 2>/dev/null || true)"
  if grep -Eq 'may run the following commands|NOPASSWD:' <<<"$SUDO_RULES"; then
    echo "AGENT_USER has sudo rules; credential isolation requires an account without sudo access." >&2
    exit 1
  fi
fi

UV_BIN="${UV_BIN:-$(command -v uv || true)}"
if [[ -z "$UV_BIN" || ! -x "$UV_BIN" ]]; then
  echo "uv is required. Run with UV_BIN=\"\$(command -v uv)\"." >&2
  exit 1
fi

SOURCE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
LIB_DIR=/usr/local/libexec/postgres-query
CONFIG_DIR=/etc/postgres-query
STATE_DIR=/var/lib/postgres-query
UNIT_FILE=/etc/systemd/system/postgres-query-broker.service

for required in scripts/query.py scripts/query_core.py scripts/query_server.py scripts/configure.py requirements.txt requirements.lock postgres-query-broker.service; do
  if [[ ! -f "$SOURCE_DIR/$required" ]]; then
    echo "Missing installer input: $SOURCE_DIR/$required" >&2
    exit 1
  fi
done

if ! getent group postgres-query-client >/dev/null; then
  groupadd --system postgres-query-client
fi
if ! getent group pgqueryd >/dev/null; then
  groupadd --system pgqueryd
fi
if ! id pgqueryd >/dev/null 2>&1; then
  useradd --system --gid pgqueryd --home-dir "$STATE_DIR" --create-home --shell /usr/sbin/nologin pgqueryd
else
  PGQUERYD_ENTRY="$(getent passwd pgqueryd)"
  PGQUERYD_HOME="$(cut -d: -f6 <<<"$PGQUERYD_ENTRY")"
  PGQUERYD_SHELL="$(cut -d: -f7 <<<"$PGQUERYD_ENTRY")"
  PGQUERYD_PRIMARY_GROUP="$(id -gn pgqueryd)"
  PGQUERYD_UID="$(id -u pgqueryd)"
  PGQUERYD_GROUPS=" $(id -nG pgqueryd) "
  if [[ "$PGQUERYD_HOME" != "$STATE_DIR" || "$PGQUERYD_SHELL" != "/usr/sbin/nologin" || "$PGQUERYD_PRIMARY_GROUP" != "pgqueryd" || "$PGQUERYD_UID" -ge 1000 ]]; then
    echo "Existing pgqueryd account does not match the expected locked system account; refusing to use it." >&2
    exit 1
  fi
  for group in $PGQUERYD_GROUPS; do
    if [[ "$group" != "pgqueryd" && "$group" != "postgres-query-client" ]]; then
      echo "Existing pgqueryd account has unexpected group '$group'; refusing to use it." >&2
      exit 1
    fi
  done
fi
usermod -a -G postgres-query-client pgqueryd
usermod -a -G postgres-query-client "$AGENT_USER"

install -d -o root -g root -m 0755 "$LIB_DIR"
install -d -o root -g pgqueryd -m 0750 "$CONFIG_DIR"
install -d -o pgqueryd -g pgqueryd -m 0700 "$STATE_DIR"

systemctl stop postgres-query-broker.service >/dev/null 2>&1 || true

install -o root -g root -m 0644 "$SOURCE_DIR/scripts/query.py" "$LIB_DIR/query.py"
install -o root -g root -m 0644 "$SOURCE_DIR/scripts/query_server.py" "$LIB_DIR/query_server.py"
install -o root -g root -m 0644 "$SOURCE_DIR/scripts/query_core.py" "$LIB_DIR/query_core.py"
install -o root -g root -m 0644 "$SOURCE_DIR/scripts/configure.py" "$LIB_DIR/configure.py"
install -o root -g root -m 0644 "$SOURCE_DIR/requirements.txt" "$LIB_DIR/requirements.txt"
install -o root -g root -m 0644 "$SOURCE_DIR/requirements.lock" "$LIB_DIR/requirements.lock"

if [[ -d "$LIB_DIR/venv" ]] && ! "$LIB_DIR/venv/bin/python" -c 'import sys; raise SystemExit(sys.version_info < (3, 10))' >/dev/null 2>&1; then
  rm -rf "$LIB_DIR/venv"
fi
if [[ ! -x "$LIB_DIR/venv/bin/python" ]]; then
  "$UV_BIN" venv --python '>=3.10' "$LIB_DIR/venv"
fi
"$UV_BIN" pip install --require-hashes --python "$LIB_DIR/venv/bin/python" -r "$LIB_DIR/requirements.lock"
chown -R root:root "$LIB_DIR"
chmod -R go-w "$LIB_DIR"

install -o root -g root -m 0644 "$SOURCE_DIR/postgres-query-broker.service" "$UNIT_FILE"
systemctl daemon-reload

printf '\nThe broker files are installed in root-owned locations.\n'
printf 'Next, enter the read-only PostgreSQL connection details at the hidden password prompt.\n'
if ! "$LIB_DIR/venv/bin/python" "$LIB_DIR/configure.py"; then
  echo "Configuration was not completed. Later run: sudo /usr/bin/python3 $LIB_DIR/configure.py" >&2
  echo "Then start the service with: sudo systemctl enable --now postgres-query-broker.service" >&2
  exit 1
fi

systemctl enable --now postgres-query-broker.service

if [[ -n "$AGENT_HOME" && -f "$AGENT_HOME/.pgpass" ]]; then
  cat >&2 <<EOF

SECURITY WARNING: $AGENT_HOME/.pgpass still exists and is readable by the agent account.
Move any needed entry into the broker's private pgpass file, then remove or secure
$AGENT_HOME/.pgpass before using the skill. Also remove PG* credential exports from
the agent's shell/session configuration and restart the agent with them unset.
EOF
fi

cat <<EOF

PostgreSQL query broker installed and started.
The account '$AGENT_USER' was added to group 'postgres-query-client'.
Log out/in or restart the agent so the new group membership takes effect.
The agent must not retain PG* credential variables or a readable ~/.pgpass.
EOF
