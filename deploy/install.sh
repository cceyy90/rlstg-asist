#!/usr/bin/env bash
# Adapted from cceyy90/indtkp-asist @ 1f97a815b848a2d7f7f9b548239a2805ecb2f665.
# First-time Ubuntu VPS setup for rlstg, and repair/convergence for an already
# installed host. Every file this installer writes comes from the verified
# origin/main commit (`git archive`); the checkout's working tree is never used
# as a source, so a stale checkout cannot install old units or helpers.
set -euo pipefail

APP_DIR=${RLSTG_APP_DIR:-/opt/rlstg-asist}
STATE_DIR=${RLSTG_UPDATE_STATE_DIR:-/var/lib/rlstg/update}
ENV_FILE=${RLSTG_ENV_FILE:-/etc/rlstg.env}
TOKEN_FILE=${RLSTG_GITHUB_SECRET_FILE:-/etc/rlstg.github.env}
SERVICE_USER=${RLSTG_SERVICE_USER:-rlstg}
REPO_URL=https://github.com/cceyy90/rlstg-asist.git
DATA_DIR=${RLSTG_DATA_DIR:-/var/lib/rlstg/data}
RELEASES="$APP_DIR/releases"
CURRENT="$APP_DIR/current"
BACKUP_DIR=/var/backups/rlstg
BACKUP_RECIPIENT=/etc/rlstg-backup-recipient.pem
DIAGNOSTIC_DIR=/var/log/rlstg-update
# The unit that is still running during an upgrade may predate LogsDirectory and
# keep /var/log read-only. Its first update then falls back to this equivalent
# root:root 0700 directory inside the release tree, which that unit can write
# and the bot user cannot. Create it here so the first update never fails.
FALLBACK_DIAGNOSTIC_DIR="$APP_DIR/.git/rlstg-update-diagnostics"

MODE=install
if [[ ${1:-} == --converge ]]; then
  MODE=converge
elif [[ $# -gt 0 ]]; then
  echo "Usage: bash $0 [--converge]" >&2
  exit 2
fi

ASKPASS_TMP=""
STAGE_DIR=""
cleanup_installer() {
  local rc=$?
  trap - EXIT
  [[ -z "$ASKPASS_TMP" ]] || rm -f -- "$ASKPASS_TMP"
  if [[ -n "$STAGE_DIR" && -d "$STAGE_DIR" ]]; then
    case "$STAGE_DIR" in
      "$RELEASES"/.stage-install.*) rm -rf -- "$STAGE_DIR" ;;
    esac
  fi
  exit "$rc"
}
trap cleanup_installer EXIT

validate_release_access() {
  local release=$1 bad_path
  local path
  for path in "$APP_DIR" "$RELEASES" "$release" "$release/.venv" "$release/.venv/bin"; do
    if ! runuser -u "$SERVICE_USER" -- test -x "$path"; then
      echo "Release directory is not traversable by $SERVICE_USER: $path" >&2
      return 1
    fi
  done
  if ! runuser -u "$SERVICE_USER" -- test -x "$release/.venv/bin/python"; then
    echo "Release Python executable is not executable by $SERVICE_USER: $release/.venv/bin/python" >&2
    return 1
  fi
  if ! bad_path=$(runuser -u "$SERVICE_USER" -- find "$release" -type d \( ! -readable -o ! -executable \) -print -quit); then
    echo "Release tree cannot be traversed by $SERVICE_USER: $release" >&2
    return 1
  fi
  if [[ -n "$bad_path" ]]; then
    echo "Release directory is not traversable by $SERVICE_USER: $bad_path" >&2
    return 1
  fi
  if ! bad_path=$(runuser -u "$SERVICE_USER" -- find "$release" -type f ! -readable -print -quit); then
    echo "Release tree cannot be read by $SERVICE_USER: $release" >&2
    return 1
  fi
  if [[ -n "$bad_path" ]]; then
    echo "Release file is not readable by $SERVICE_USER: $bad_path" >&2
    return 1
  fi
}

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo "Run as root: sudo bash $APP_DIR/deploy/install.sh" >&2
  exit 1
fi
if [[ ! -f "$APP_DIR/telegram/vds_bot.py" || ! -f "$APP_DIR/requirements.txt" || ! -d "$APP_DIR/.git" ]]; then
  echo "Expected a Git checkout at $APP_DIR (bot.py/.git not found)." >&2
  echo "Clone first with read access: git clone $REPO_URL $APP_DIR" >&2
  exit 1
fi
# Same standard as the updater: origin must be the clean HTTPS repository URL.
# This runs before any package/service change and before the verification fetch,
# so a wrong, credential-bearing or unexpected remote installs nothing at all.
origin_url=$(git -C "$APP_DIR" remote get-url origin 2>/dev/null || true)
if [[ "$origin_url" != "https://github.com/cceyy90/rlstg-asist.git" &&
      "$origin_url" != "https://github.com/cceyy90/rlstg-asist" ]]; then
  echo "Refusing install: origin must be $REPO_URL (clean HTTPS, no credentials)." >&2
  echo "Fix it with: git -C $APP_DIR remote set-url origin $REPO_URL" >&2
  exit 1
fi
if [[ -r /etc/os-release ]]; then . /etc/os-release; fi
if [[ ${ID:-} != ubuntu ]]; then
  echo "This installer is for Ubuntu VPS images; detected ${PRETTY_NAME:-unknown}." >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends git python3 python3-venv python3-pip ca-certificates sudo openssl

if ! getent group "$SERVICE_USER" >/dev/null; then groupadd --system "$SERVICE_USER"; fi
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --gid "$SERVICE_USER" --home-dir /nonexistent --shell /usr/sbin/nologin "$SERVICE_USER"
fi

mkdir -p "$STATE_DIR"
# Release code must be traversable by the service account even when the caller
# (e.g. converge) has a restrictive umask. Keep state directories outside this
# scoped block so their existing explicit security modes remain unchanged.
(umask 022; mkdir -p "$RELEASES")
chmod 0755 "$RELEASES"
chmod 0750 "$STATE_DIR"
# Preflight diagnostics belong to root only; the bot user must not be able to
# enter this directory, so it cannot remove or replace root-owned captures.
# `install -d` keeps an existing owner/mode, so normalize unconditionally.
if [[ -L "$DIAGNOSTIC_DIR" || ( -e "$DIAGNOSTIC_DIR" && ! -d "$DIAGNOSTIC_DIR" ) ]]; then
  echo "Refusing insecure diagnostics path (symlink or non-directory): $DIAGNOSTIC_DIR" >&2
  exit 1
fi
install -d -o root -g root -m 0700 "$DIAGNOSTIC_DIR"
chown root:root "$DIAGNOSTIC_DIR"
chmod 0700 "$DIAGNOSTIC_DIR"
if [[ $(stat -c '%U:%G %a' "$DIAGNOSTIC_DIR") != "root:root 700" ]]; then
  echo "Refusing insecure diagnostics directory: $DIAGNOSTIC_DIR" >&2
  exit 1
fi
if [[ -L "$FALLBACK_DIAGNOSTIC_DIR" || ( -e "$FALLBACK_DIAGNOSTIC_DIR" && ! -d "$FALLBACK_DIAGNOSTIC_DIR" ) ]]; then
  echo "Refusing insecure fallback diagnostics path: $FALLBACK_DIAGNOSTIC_DIR" >&2
  exit 1
fi
install -d -o root -g root -m 0700 "$FALLBACK_DIAGNOSTIC_DIR"
chown root:root "$FALLBACK_DIAGNOSTIC_DIR"
chmod 0700 "$FALLBACK_DIAGNOSTIC_DIR"
if [[ $(stat -c '%U:%G %a' "$FALLBACK_DIAGNOSTIC_DIR") != "root:root 700" ]]; then
  echo "Refusing insecure fallback diagnostics directory: $FALLBACK_DIAGNOSTIC_DIR" >&2
  exit 1
fi
# Encrypted persistent-data backups (Phase 2). `openssl cms -encrypt` only
# supports AES-256-GCM recipients (CMS AuthEnvelopedData) from OpenSSL 3.0;
# 1.1.1 and older refuse AEAD ciphers, so updates would fail closed there.
openssl_release=$(openssl version 2>/dev/null || true)
openssl_major=${openssl_release#OpenSSL }
openssl_major=${openssl_major%%.*}
if [[ $openssl_release != "OpenSSL "* || ! $openssl_major =~ ^[0-9]+$ || $openssl_major -lt 3 ]]; then
  echo "OpenSSL 3.0 or newer is required for encrypted backups (found: ${openssl_release:-none})." >&2
  echo "Without it the updater cannot create a verified backup and refuses to switch releases." >&2
  exit 1
fi
echo "OpenSSL: $openssl_release"
# Only the PUBLIC recipient certificate may ever exist on this host; the private
# key stays off-VPS (see deploy/README.md). The directory is root-only so the
# bot user can neither read the ciphertext nor plant files the updater would trust.
if [[ -L "$BACKUP_DIR" || ( -e "$BACKUP_DIR" && ! -d "$BACKUP_DIR" ) ]]; then
  echo "Refusing insecure backup path (symlink or non-directory): $BACKUP_DIR" >&2
  exit 1
fi
install -d -o root -g root -m 0700 "$BACKUP_DIR"
chown root:root "$BACKUP_DIR"
chmod 0700 "$BACKUP_DIR"
if [[ $(stat -c '%U:%G %a' "$BACKUP_DIR") != "root:root 700" ]]; then
  echo "Refusing insecure backup directory: $BACKUP_DIR" >&2
  exit 1
fi
if [[ -L "$BACKUP_RECIPIENT" || ( -e "$BACKUP_RECIPIENT" && ! -f "$BACKUP_RECIPIENT" ) ]]; then
  echo "Refusing insecure backup recipient path: $BACKUP_RECIPIENT" >&2
  exit 1
fi
if [[ -f "$BACKUP_RECIPIENT" ]]; then
  # Public material, but it must still be root-owned and not group/world-writable:
  # a writable recipient file would let another user redirect the backups.
  chown root:root "$BACKUP_RECIPIENT"
  chmod 0644 "$BACKUP_RECIPIENT"
  if [[ $(stat -c '%U:%G %a' "$BACKUP_RECIPIENT") != "root:root 644" ]]; then
    echo "Refusing insecure backup recipient certificate: $BACKUP_RECIPIENT" >&2
    exit 1
  fi
  if ! openssl x509 -in "$BACKUP_RECIPIENT" -noout -checkend 0 >/dev/null 2>&1; then
    echo "Backup recipient certificate is not a valid, unexpired X.509 certificate: $BACKUP_RECIPIENT" >&2
    echo "Install the PUBLIC certificate only; never copy the private key to this host." >&2
    exit 1
  fi
  echo "Backup recipient certificate:"
  openssl x509 -in "$BACKUP_RECIPIENT" -noout -subject -serial -fingerprint -sha256 2>/dev/null | sed 's/^/  /'
else
  echo "WARNING: no backup recipient certificate at $BACKUP_RECIPIENT." >&2
  echo "         /guncelle and SSH updates will refuse to switch releases until the" >&2
  echo "         PUBLIC certificate is installed (the private key stays off-VPS)." >&2
  echo "         Follow the 'Şifreli kalıcı veri yedeği' section in deploy/README.md." >&2
fi

# ---- Source verification ---------------------------------------------------
# GitHub `main` is the single source of truth. Nothing below reads the checkout's
# working tree: units, helpers, the config seed and the release itself are all
# extracted from this verified commit. A stale checkout therefore cannot install
# old files, and a diverged checkout can never be installed silently.
if [[ -e "$TOKEN_FILE" || -L "$TOKEN_FILE" ]] && \
  { [[ -L "$TOKEN_FILE" ]] || [[ $(stat -c '%u:%g:%a' "$TOKEN_FILE" 2>/dev/null || true) != "0:0:600" ]]; }; then
  echo "GitHub token file must be a root:root 0600 regular file: $TOKEN_FILE" >&2
  echo "Repair it with sudo bash $APP_DIR/current/deploy/configure-github-token.sh --replace." >&2
  exit 1
fi
if [[ -s "$TOKEN_FILE" ]]; then
  # shellcheck disable=SC1090
  source "$TOKEN_FILE"
  if [[ -z "${GH_READ_TOKEN:-}" ]]; then
    echo "GitHub read token file is empty: $TOKEN_FILE" >&2
    exit 1
  fi
  # The PAT reaches Git only through this short-lived askpass helper; it is never
  # placed in the remote URL, on a command line, or in Git output. It is created
  # under /root (root-only, executable filesystem) and kept 0700: /run is a
  # noexec mount on the target VPS, so Git cannot execute an askpass helper
  # placed there even with the right mode. The installer's EXIT trap removes it
  # on every exit, success or failure.
  ASKPASS_TMP=$(mktemp /root/rlstg-install-askpass.XXXXXX)
  cat >"$ASKPASS_TMP" <<'ASKPASS'
#!/bin/sh
case "${1:-}" in
  *Username*) printf '%s\n' 'x-access-token' ;;
  *Password*) printf '%s\n' "${GH_READ_TOKEN:?}" ;;
  *) exit 1 ;;
esac
ASKPASS
  chmod 0700 "$ASKPASS_TMP"
  if ! GH_READ_TOKEN="$GH_READ_TOKEN" GIT_ASKPASS="$ASKPASS_TMP" GIT_TERMINAL_PROMPT=0 \
    git -C "$APP_DIR" -c credential.helper= fetch --prune origin main >/dev/null 2>/dev/null; then
    unset GH_READ_TOKEN
    echo "Could not fetch origin/main with the stored GitHub token." >&2
    echo "Check token expiry and Contents: Read-only access, or reinstall it with" >&2
    echo "  sudo bash $APP_DIR/current/deploy/configure-github-token.sh --replace" >&2
    exit 1
  fi
  rm -f -- "$ASKPASS_TMP"
  ASKPASS_TMP=""
  unset GH_READ_TOKEN
else
  # First install: no stored token yet. Git asks for the PAT on this terminal
  # (hidden input); no credential helper is configured, so nothing is cached.
  echo "Verifying GitHub main; Git may ask for the fine-grained PAT again." >&2
  if ! git -C "$APP_DIR" -c credential.helper= fetch --prune origin main; then
    echo "Could not fetch origin/main; refusing to install from an unverified checkout." >&2
    exit 1
  fi
fi
SOURCE_REV=$(git -C "$APP_DIR" rev-parse refs/remotes/origin/main)
if [[ ! "$SOURCE_REV" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Verified origin/main revision is not a commit SHA; refusing to continue." >&2
  exit 1
fi
checkout_rev=$(git -C "$APP_DIR" rev-parse HEAD)
echo "Verified source: origin/main $SOURCE_REV"
if [[ "$checkout_rev" != "$SOURCE_REV" ]]; then
  echo "NOTE: the checkout's HEAD is $checkout_rev; installing verified origin/main $SOURCE_REV."
  echo "      Everything installed below comes from $SOURCE_REV, not from the working tree."
fi

# ---- Release tree from the verified commit ---------------------------------
RELEASE_DIR="$RELEASES/$SOURCE_REV"
if [[ -d "$RELEASE_DIR" && ! -L "$RELEASE_DIR" \
      && -x "$RELEASE_DIR/.venv/bin/python" \
      && -f "$RELEASE_DIR/telegram/vds_bot.py" \
      && -f "$RELEASE_DIR/updateflow.py" \
      && -f "$RELEASE_DIR/backup.py" \
      && -f "$RELEASE_DIR/deploy/update.sh" \
      && -f "$RELEASE_DIR/deploy/install.sh" ]]; then
  echo "Reusing verified release tree: $RELEASE_DIR"
elif [[ -e "$RELEASE_DIR" || -L "$RELEASE_DIR" ]]; then
  # Never install files out of a half-built or unexpected tree.
  echo "Removing incomplete release tree: $RELEASE_DIR" >&2
  rm -rf -- "$RELEASE_DIR"
fi
if [[ ! -d "$RELEASE_DIR" ]]; then
  echo "Extracting release $SOURCE_REV..."
  STAGE_DIR=$(umask 022; mktemp -d "$RELEASES/.stage-install.XXXXXX")
  # The complete release build has a deliberately narrow umask scope. Do not
  # change the installer's umask globally: secret and diagnostic temp files
  # below retain their explicit 0600/0700 policies.
  (
    umask 022
    # mktemp starts at 0700; release code must be traversable by rlstg.
    chmod 0755 "$STAGE_DIR"
    if ! git -C "$APP_DIR" archive "$SOURCE_REV" | tar -x -C "$STAGE_DIR"; then
      echo "Could not extract the verified release." >&2
      exit 1
    fi
    python3 -m venv "$STAGE_DIR/.venv"
    "$STAGE_DIR/.venv/bin/python" -m pip install --disable-pip-version-check --upgrade pip
    "$STAGE_DIR/.venv/bin/python" -m pip install --disable-pip-version-check -r "$STAGE_DIR/requirements.txt"
    : >"$STAGE_DIR/.stage-hazir"
  )
  chown -R root:root "$STAGE_DIR"
  mv -- "$STAGE_DIR" "$RELEASE_DIR"
  STAGE_DIR=""
fi
validate_release_access "$RELEASE_DIR"

# Shared lock/config paths shipped by the verified release.
install -o root -g root -m 0644 "$RELEASE_DIR/deploy/rlstg-tmpfiles.conf" /etc/tmpfiles.d/rlstg.conf
systemd-tmpfiles --create /etc/tmpfiles.d/rlstg.conf

# rlstg adaptation of the reference's persistent config-file mapping.
install -d -o "$SERVICE_USER" -g "$SERVICE_USER" -m 0755 "$DATA_DIR" "$DATA_DIR/pending"
chown "$SERVICE_USER:$SERVICE_USER" "$STATE_DIR"
rm -rf -- "$RELEASE_DIR/data"
ln -s "$DATA_DIR" "$RELEASE_DIR/data"
# Same preparation-only gate used by the one-time /home migration adapter.
if [[ ${RLSTG_INSTALL_PREPARE:-0} == 1 ]]; then
  [[ -s "$ENV_FILE" ]] || { echo "Missing $ENV_FILE" >&2; exit 1; }
  exit 0
fi
# Runtime lock lives outside the bot-writable state directory. tmpfiles recreates
# its root-owned parent/file on every boot; the bot can flock but not replace them.
if [[ ! -e "$STATE_DIR/update-notify.lock" ]]; then
  install -o root -g "$SERVICE_USER" -m 0660 /dev/null "$STATE_DIR/update-notify.lock"
fi

# ---- Activation ------------------------------------------------------------
# A brand-new host gets its first release here. An already installed host keeps
# its active release: switching releases is the updater's job (checkpoint,
# encrypted backup, atomic switch, rollback), so the installer never swaps code
# on a running service.
pending_release=false
if [[ -L "$CURRENT" ]]; then
  current_target=$(readlink -f "$CURRENT")
  if [[ ! -d "$current_target/.venv" || ! -f "$current_target/telegram/vds_bot.py" ]]; then
    echo "Existing current release is incomplete: $current_target" >&2
    exit 1
  fi
  if [[ "$(basename "$current_target")" != "$SOURCE_REV" ]]; then
    pending_release=true
  fi
elif [[ ! -e "$CURRENT" ]]; then
  link_tmp="$APP_DIR/.current.install.$$"
  ln -s "$RELEASE_DIR" "$link_tmp"
  mv -Tf -- "$link_tmp" "$CURRENT"
else
  echo "$CURRENT exists but is not a release symlink; refusing to overwrite it." >&2
  exit 1
fi

# ---- Secrets, helpers and units (all from the verified release) ------------
if [[ ! -s "$ENV_FILE" ]]; then
  install -o root -g "$SERVICE_USER" -m 0640 "$RELEASE_DIR/deploy/rlstg.env.example" "$ENV_FILE"
  echo "Fill $ENV_FILE and rerun the installer before starting the bot." >&2
  exit 1
fi
chown root:"$SERVICE_USER" "$ENV_FILE"
chmod 0640 "$ENV_FILE"
# Kept separate from the Telegram service environment: root updater only; token is
# read-only, never stored in the remote URL, and never passed to the bot process.
bash "$RELEASE_DIR/deploy/configure-github-token.sh"

install -o root -g root -m 0644 "$RELEASE_DIR/deploy/systemd/rlstg-bot.service" /etc/systemd/system/rlstg-bot.service
install -o root -g root -m 0644 "$RELEASE_DIR/deploy/systemd/rlstg-update.service" /etc/systemd/system/rlstg-update.service
install -o root -g root -m 0644 "$RELEASE_DIR/deploy/systemd/rlstg-update.path" /etc/systemd/system/rlstg-update.path
systemctl daemon-reload

# Validate secrets/config before starting the Telegram listener.
echo "Checking VPS configuration..."
if ! systemd-run --quiet --wait --pipe --collect \
  --property=Type=oneshot \
  --property=User="$SERVICE_USER" \
  --property=Group="$SERVICE_USER" \
  --property=WorkingDirectory="$CURRENT" \
  --property=EnvironmentFile="$ENV_FILE" \
  --property=Environment=RLSTG_UPDATE_STATE_DIR="$STATE_DIR" \
  --property=Environment=RLSTG_ENV_FILE="$ENV_FILE" \
  --property=Environment=RLSTG_DATA_DIR="$DATA_DIR" \
  --property=Environment=PYTHONDONTWRITEBYTECODE=1 \
  "$CURRENT/.venv/bin/python" -m telegram.saglik --check; then
  echo "Configuration needs attention. Correct /etc/rlstg.env or rotate secrets," >&2
  echo "then rerun: bash $CURRENT/deploy/install.sh" >&2
  exit 1
fi

systemctl enable --now rlstg-update.path
systemctl enable --now rlstg-bot.service
systemctl is-active --quiet rlstg-bot.service || {
  echo "rlstg did not become Telegram-ready; inspect journalctl -u rlstg." >&2
  exit 1
}

# ---- Convergence on an already installed host ------------------------------
# The running release may still be older than verified main. That one transition
# must not run the old release's updater: the verified release's updater (with the
# rollback arming fix) performs it, using the same checkpoint/backup/atomic switch.
if [[ "$pending_release" == true ]]; then
  if [[ "$MODE" == converge ]]; then
    echo "Converging active release ($(basename "$(readlink -f "$CURRENT")")) to verified main ($SOURCE_REV)..."
    bash "$RELEASE_DIR/deploy/update.sh"
  else
    echo
    echo "NOTICE: the active release is not verified main ($SOURCE_REV)."
    echo "        Units and helpers above are from $SOURCE_REV; running code is unchanged."
    echo "        Converge with the verified updater (checkpoint + encrypted backup +"
    echo "        atomic switch + rollback) instead of the running release's updater:"
    echo "          sudo bash $RELEASE_DIR/deploy/update.sh"
    echo "        Re-running this installer with --converge does the same thing."
  fi
fi

echo
echo "rlstg is installed and Telegram-ready."
echo "Release: $(readlink -f "$CURRENT")"
echo "Status:  systemctl status rlstg --no-pager"
echo "Logs:    journalctl -u rlstg -f"
echo "Update:  sudo bash $CURRENT/deploy/update.sh (SSH) or /guncelle (authorized Telegram admin)"
echo "Install: sudo bash $CURRENT/deploy/install.sh (refresh units/helpers from verified main)"
echo "GH key:  $TOKEN_FILE (root:root 0600; rotate with $CURRENT/deploy/configure-github-token.sh --replace)"
echo "Backup:  $BACKUP_DIR (root:root 0700; encrypted to $BACKUP_RECIPIENT)"
