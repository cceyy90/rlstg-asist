#!/usr/bin/env bash
# Adapted from cceyy90/indtkp-asist @ 1f97a815b848a2d7f7f9b548239a2805ecb2f665.
# Stage a release, validate it, atomically activate it, and restore the previous
# release if the systemd service does not report Telegram-ready.
set -euo pipefail
unset GH_READ_TOKEN GIT_TRACE GIT_TRACE_PACKET GIT_TRACE_CURL GIT_CURL_VERBOSE GIT_TRACE2 GIT_TRACE2_EVENT GIT_TRACE2_PERF GIT_TRACE_SETUP GIT_TRACE_SHALLOW
APP_DIR=${RLSTG_APP_DIR:-/opt/rlstg-asist}
STATE_DIR=${RLSTG_UPDATE_STATE_DIR:-/var/lib/rlstg/update}
ENV_FILE=${RLSTG_ENV_FILE:-/etc/rlstg.env}
TOKEN_FILE=${RLSTG_GITHUB_SECRET_FILE:-/etc/rlstg.github.env}
SERVICE=${RLSTG_SERVICE:-rlstg-bot.service}
SERVICE_USER=${RLSTG_SERVICE_USER:-rlstg}
RELEASES="$APP_DIR/releases"
CURRENT="$APP_DIR/current"
REQUEST="$STATE_DIR/update-request.json"
PROCESSING="$STATE_DIR/update-request.processing.json"
TRANSACTION_FILE="$STATE_DIR/update-transaction.json"
CHECKPOINT_REQUEST="$STATE_DIR/update-checkpoint-request.json"
CHECKPOINT_RESULT="$STATE_DIR/update-checkpoint-result.json"
CHECKPOINT_WAIT_SECONDS=${RLSTG_CHECKPOINT_WAIT_SECONDS:-300}
CHECKPOINT_LEASE_SECONDS=360
if [[ ! "$CHECKPOINT_WAIT_SECONDS" =~ ^[1-9][0-9]*$ ]]; then
  echo "Invalid checkpoint wait timeout." >&2
  exit 2
fi
(( CHECKPOINT_WAIT_SECONDS <= 300 )) || CHECKPOINT_WAIT_SECONDS=300
# Preflight captures are root-only and live outside every bot-writable path.
# The preferred location is provided by the unit (LogsDirectory, 0700), but an
# already installed unit may predate that setting and keep /var/log read-only.
# In that case the updater falls back to a path the current sandbox can write
# (the Git checkout under /opt/rlstg) instead of failing the update.
DIAGNOSTIC_DIR=${RLSTG_DIAGNOSTIC_DIR:-/var/log/rlstg-update}
FALLBACK_DIAGNOSTIC_DIR="$APP_DIR/.git/rlstg-update-diagnostics"
STATE_WRITER="$APP_DIR/current/updateflow.py"
ASKPASS="$APP_DIR/current/deploy/git-askpass.sh"
MODE=${1:-manual}
if [[ "$MODE" != manual && "$MODE" != --telegram ]]; then
  echo "Usage: bash $APP_DIR/current/deploy/update.sh [--telegram]" >&2
  exit 2
fi
telegram=false
[[ "$MODE" == --telegram ]] && telegram=true

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo "Run with sudo: sudo bash $APP_DIR/current/deploy/update.sh" >&2
  exit 1
fi
if [[ ! -d "$APP_DIR/.git" || ! -s "$ENV_FILE" || ! -x "$ASKPASS" ]]; then
  echo "Update prerequisites missing (Git checkout, Telegram env, or askpass helper)." >&2
  exit 1
fi
if [[ ! -L "$CURRENT" || ! -d "$RELEASES" ]]; then
  echo "Release layout is not installed; run deploy/install.sh from the Git checkout first." >&2
  exit 1
fi
remote=$(git -C "$APP_DIR" remote get-url origin)
if [[ "$remote" != "https://github.com/cceyy90/rlstg-asist.git" && "$remote" != "https://github.com/cceyy90/rlstg-asist" ]]; then
  echo "Refusing update: origin must be the clean HTTPS repository URL (no embedded credentials)." >&2
  exit 1
fi
if [[ -n "$(git -C "$APP_DIR" status --porcelain --untracked-files=no)" ]]; then
  echo "Refusing update: $APP_DIR has local edits. Persistent state belongs under $STATE_DIR." >&2
  exit 1
fi

mkdir -p "$STATE_DIR"
# Release code is public to the service account; normalize only this code parent
# and do not relax the inherited umask for state or temporary files.
(umask 022; mkdir -p "$RELEASES")
chmod 0755 "$RELEASES"
LOCK_FILE=${RLSTG_UPDATE_LOCK_FILE:-/run/lock/rlstg/update.lock}
if [[ -L "$(dirname "$LOCK_FILE")" || -L "$LOCK_FILE" || ! -f "$LOCK_FILE" ]]; then
  echo "Refusing unsafe/missing shared maintenance lock: $LOCK_FILE" >&2
  exit 1
fi
if [[ $(stat -c '%u:%g:%a' "$LOCK_FILE") != "0:$(getent group "${RLSTG_SERVICE_GROUP:-$SERVICE_USER}" | cut -d: -f3):660" ]]; then
  echo "Refusing maintenance lock with unexpected owner or mode." >&2
  exit 1
fi
exec 9>>"$LOCK_FILE"
if ! flock -w 1800 9; then
  echo "Another deployment is still running; update lock timed out." >&2
  exit 1
fi
# The shared lock makes any leftover staging directories stale (e.g. power loss).
find "$RELEASES" -mindepth 1 -maxdepth 1 -type d -name '.stage-*' -exec rm -rf -- {} +

request_id=""
checkpoint_id=""
ACTIVE_REQUEST=""
old_rev=$(git -C "$APP_DIR" rev-parse HEAD)
new_rev=""
old_target=$(readlink -f "$CURRENT")
if [[ "$old_target" == "$RELEASES"/* ]]; then
  old_rev=$(basename "$old_target")
fi
new_target=""
stage=""
switched=0
service_stopped=0
candidate_created=0
backup_plaintext=""
backup_work_temp=""

remove_active_request() {
  if [[ -n "$ACTIVE_REQUEST" ]]; then
    rm -f -- "$ACTIVE_REQUEST"
  fi
}

remove_checkpoint_request() {
  rm -f -- "$CHECKPOINT_REQUEST" "$CHECKPOINT_RESULT"
}

# The plaintext archive only exists for the duration of one backup. backup.py
# removes it on success, error and SIGINT/SIGTERM; these paths cover an abort
# or interrupt that happens between those points.
remove_plaintext_backup() {
  if [[ -n "${backup_plaintext:-}" && -e "$backup_plaintext" ]]; then
    rm -f -- "$backup_plaintext"
  fi
  # A temporary work directory is removed entirely; the sandbox's own
  # /run/rlstg-update is managed by systemd and left in place.
  if [[ -n "${backup_work_temp:-}" ]]; then
    rm -rf -- "$backup_work_temp"
    backup_work_temp=""
  fi
}

# Prepare a directory this updater alone can use: real directory, root:root,
# mode 0700, and actually writable by this sandbox. A unit installed before
# Phase 2 grants write access only to the release tree, so the caller can fall
# back to another root-owned path instead of failing the whole update.
prepare_root_only_dir() {
  local dir=$1 probe created=0
  [[ -n "$dir" && ! -L "$dir" ]] || return 1
  if [[ ! -d "$dir" ]]; then
    mkdir -p -- "$dir" 2>/dev/null || return 1
    created=1
  fi
  [[ -d "$dir" && ! -L "$dir" ]] || return 1
  # Only a directory this run created is normalized. An existing one must
  # already match the policy: blindly chowning/chmodding an operator-supplied
  # path (e.g. a typo pointing at /etc) would be destructive.
  if (( created )); then
    chown 0:0 -- "$dir" 2>/dev/null || return 1
    chmod 0700 -- "$dir" 2>/dev/null || return 1
  fi
  [[ $(stat -c '%u:%g:%a' -- "$dir" 2>/dev/null || true) == 0:0:700 ]] || return 1
  probe=$(mktemp -- "$dir/.probe.XXXXXX" 2>/dev/null) || return 1
  rm -f -- "$probe"
  return 0
}

write_checkpoint_request() {
  local deadline
  deadline=$(python3 -c 'import time; print(time.time() + int(__import__("sys").argv[1]))' "$CHECKPOINT_LEASE_SECONDS")
  rm -f -- "$CHECKPOINT_RESULT"
  python3 - "$CHECKPOINT_REQUEST" "$checkpoint_id" "$deadline" <<'PY'
import json, os, sys, tempfile
from pathlib import Path
path = Path(sys.argv[1])
path.parent.mkdir(parents=True, exist_ok=True)
fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"request_id": sys.argv[2], "expires_at": float(sys.argv[3])}, handle)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(name, 0o640)
    import grp
    os.chown(name, 0, grp.getgrnam(os.environ.get("RLSTG_SERVICE_GROUP", "rlstg")).gr_gid)
    os.replace(name, path)
    dfd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)
finally:
    try:
        os.unlink(name)
    except FileNotFoundError:
        pass
PY
}

if [[ "$telegram" == true ]]; then
  if [[ -s "$REQUEST" && ! -e "$PROCESSING" ]]; then
    ACTIVE_REQUEST="$REQUEST"
  elif [[ ! -e "$REQUEST" && -s "$PROCESSING" ]]; then
    # Recover a request left by an older updater version after reboot.
    ACTIVE_REQUEST="$PROCESSING"
  else
    echo "No unique queued Telegram request exists; refusing ambiguous recovery." >&2
    exit 1
  fi
  readarray -t request_fields < <(python3 - "$ACTIVE_REQUEST" <<'PY'
import json, re, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
    rid = str(data.get("request_id", ""))
    chat = str(int(data.get("chat_id", 0)))
    if not re.fullmatch(r"[0-9a-f]{32}", rid) or chat == "0":
        raise ValueError
    print(rid)
    print(chat)
except Exception:
    raise SystemExit(1)
PY
  )
  if (( ${#request_fields[@]} != 2 )); then
    echo "Queued Telegram update request is invalid." >&2
    exit 1
  fi
  request_id=${request_fields[0]}
  if python3 - "$STATE_DIR/update-status.json" "$request_id" <<'PY'
import json, sys
try:
    status = json.load(open(sys.argv[1], encoding="utf-8"))
    raise SystemExit(0 if status.get("request_id") == sys.argv[2] and status.get("status") in {"succeeded", "failed"} else 1)
except (OSError, ValueError, TypeError):
    raise SystemExit(1)
PY
  then
    if [[ ! -e "$TRANSACTION_FILE" ]]; then
      remove_active_request
      echo "Completed Telegram request cleanup recovered."
      exit 0
    fi
  fi
  python3 "$STATE_WRITER" running --request-id "$request_id" --old-rev "$old_rev" \
    --message "Güncelleme başladı; etkin sürüm korunuyor." || true
fi
if [[ "$telegram" == true ]]; then
  checkpoint_id=$request_id
else
  checkpoint_id=$(python3 -c 'import uuid; print(uuid.uuid4().hex)')
fi

set_result() {
  local outcome=$1 message=$2
  if [[ "$telegram" == true && -n "$request_id" ]]; then
    python3 "$STATE_WRITER" "$outcome" --request-id "$request_id" \
      --old-rev "$old_rev" --new-rev "$new_rev" --message "$message" || true
  fi
}

cleanup_stage() {
  if [[ -n "$stage" && -d "$stage" && "$stage" == "$RELEASES"/.stage-* ]]; then
    rm -rf -- "$stage"
  fi
}

validate_release_access() {
  local release=$1 bad_path path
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

rollback_and_fail() {
  local message=$1
  local rollback_ok=true
  remove_plaintext_backup
  if (( switched )); then
    echo "Candidate failed Telegram readiness; restoring previous release $old_rev." >&2
    local restore_link="$APP_DIR/.current.rollback.$$"
    ln -s "$old_target" "$restore_link"
    mv -Tf -- "$restore_link" "$CURRENT"
    systemctl reset-failed "$SERVICE" >/dev/null 2>&1 || true
    if ! systemctl restart "$SERVICE"; then
      rollback_ok=false
      message="$message Previous release was selected, but its service did not report ready; inspect journalctl."
    else
      service_stopped=0
    fi
    switched=0
  elif (( service_stopped )); then
    systemctl reset-failed "$SERVICE" >/dev/null 2>&1 || true
    if ! systemctl start "$SERVICE"; then
      rollback_ok=false
      message="$message The previous release stayed selected, but its service could not be started; inspect journalctl."
    else
      service_stopped=0
    fi
  fi
  remove_checkpoint_request
  rm -f -- "$TRANSACTION_FILE"
  # Write the terminal status before deleting the staged/candidate writer.
  set_result failed "$message"
  cleanup_stage
  if (( candidate_created )) && [[ -n "$new_target" && "$new_target" == "$RELEASES"/* && "$new_target" != "$old_target" ]]; then
    rm -rf -- "$new_target"
    candidate_created=0
  fi
  remove_active_request
  echo "$message" >&2
  if [[ "$rollback_ok" != true ]]; then
    systemctl --no-pager --full status "$SERVICE" || true
  fi
  trap - EXIT
  exit 1
}

restore_service_if_interrupted() {
  local exit_code=$? recovery_error="" recovery_restored=0
  trap - EXIT
  remove_plaintext_backup
  if (( service_stopped )); then
    if (( switched )); then
      local restore_link="$APP_DIR/.current.exit-recovery.$$"
      if ln -s "$old_target" "$restore_link" && mv -Tf -- "$restore_link" "$CURRENT"; then
        # The candidate may already be active. Changing the symlink does not
        # replace its running process, so restart even when systemd says active.
        systemctl reset-failed "$SERVICE" >/dev/null 2>&1 || true
        if ! systemctl restart "$SERVICE"; then
          recovery_error="Eski release seçildi, ancak servis yeniden başlatılamadı; journalctl kontrol edin."
        else
          recovery_restored=1
        fi
      else
        recovery_error="Kesinti sonrası eski release seçilemedi; current ve journalctl kontrol edin."
      fi
    elif ! systemctl is-active --quiet "$SERVICE"; then
      systemctl reset-failed "$SERVICE" >/dev/null 2>&1 || true
      if ! systemctl start "$SERVICE"; then
        recovery_error="Eski release servisi yeniden başlatılamadı; journalctl kontrol edin."
      else
        recovery_restored=1
      fi
    fi
  fi
  if [[ -n "$recovery_error" ]]; then
    echo "$recovery_error" >&2
    set_result failed "$recovery_error"
    (( exit_code != 0 )) || exit_code=1
  elif (( recovery_restored )) && [[ "$telegram" != true ]]; then
    # A manual/SSH run has no request to report to. The old release is running
    # again, so drop the journal instead of alarming the next run.
    rm -f -- "$TRANSACTION_FILE" || echo "Kesintiye uğrayan güncelleme transaction kaydı temizlenemedi." >&2
    (( exit_code != 0 )) || exit_code=1
  elif (( recovery_restored )) && [[ "$telegram" == true && -n "$request_id" ]]; then
    # Publish the terminal result before clearing the request and transaction.
    # If the status write fails, leave both for the existing recovery path.
    if python3 "$STATE_WRITER" failed --request-id "$request_id" \
      --old-rev "$old_rev" --new-rev "$new_rev" \
      --message "Güncelleme kesintiye uğradı; eski release geri seçildi ve servis yeniden başlatıldı."; then
      if rm -f -- "$TRANSACTION_FILE"; then
        remove_active_request
      else
        echo "Kesintiye uğrayan güncelleme transaction kaydı temizlenemedi." >&2
      fi
    else
      echo "Kesintiye uğrayan güncellemenin sonucu yazılamadı; istek ve transaction korunuyor." >&2
    fi
    (( exit_code != 0 )) || exit_code=1
  fi
  remove_checkpoint_request
  exit "$exit_code"
}
trap restore_service_if_interrupted EXIT

recover_interrupted_switch() {
  [[ -s "$TRANSACTION_FILE" ]] || return 0
  mapfile -t txn_fields < <(python3 - "$TRANSACTION_FILE" <<'PY'
import json, os, re, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
    fields = [str(data.get(key, "")) for key in ("request_id", "old_target", "new_target", "new_rev")]
    rid, old, new, rev = fields
    if (not re.fullmatch(r"[0-9a-f]{32}", rid) or
        not re.fullmatch(r"[0-9a-f]{40}", rev) or
        new != os.environ.get("RLSTG_APP_DIR", "/opt/rlstg-asist") + "/releases/" + rev or
        not old.startswith(os.environ.get("RLSTG_APP_DIR", "/opt/rlstg-asist") + "/releases/") or
        not re.fullmatch(r"[0-9a-f]{40}", old.rsplit("/", 1)[-1])):
        raise ValueError
    print("\n".join(fields))
except Exception:
    raise SystemExit(1)
PY
  )
  # A Telegram run must match its queued request. A manual/SSH journal (for
  # example the one-time --converge transition) carries no request id and is
  # accepted on its own structural validation, so an interrupted switch is never
  # mistaken for "nothing to recover".
  if (( ${#txn_fields[@]} != 4 )) || \
    { [[ "$telegram" == true ]] && [[ "${txn_fields[0]}" != "$request_id" ]]; }; then
    set_result failed "Önceki güncelleme işleminin journal'ı okunamadı; otomatik release değişikliği yapılmadı. SSH ile kurtarma kontrolü gerekli."
    remove_active_request
    echo "Invalid update transaction journal; active release left untouched." >&2
    exit 1
  fi
  local txn_old=${txn_fields[1]} txn_new=${txn_fields[2]} txn_rev=${txn_fields[3]}
  local active
  active=$(readlink -f "$CURRENT")
  if [[ "$active" == "$txn_new" ]]; then
    if ! systemctl is-active --quiet "$SERVICE"; then
      systemctl reset-failed "$SERVICE" >/dev/null 2>&1 || true
      if ! systemctl restart "$SERVICE"; then
        local restore_link="$APP_DIR/.current.recover.$$"
        ln -s "$txn_old" "$restore_link"
        mv -Tf -- "$restore_link" "$CURRENT"
        systemctl reset-failed "$SERVICE" >/dev/null 2>&1 || true
        local msg="Kesinti sonrası yeni sürüm Telegram-ready olmadı; eski release geri seçildi."
        if ! systemctl restart "$SERVICE"; then
          msg="$msg Eski release seçildi ancak servis hazır değil; journalctl -u rlstg kontrol edin."
        fi
        rm -rf -- "$txn_new"
        rm -f -- "$TRANSACTION_FILE"
        new_rev=$txn_rev
        set_result failed "$msg"
        remove_active_request
        echo "$msg" >&2
        exit 1
      fi
    fi
    new_rev=$txn_rev
    rm -f -- "$TRANSACTION_FILE"
    set_result succeeded "Kesinti sonrası etkin release yeniden doğrulandı; Telegram bağlantısı ve systemd readiness hazır."
    remove_active_request
    echo "Recovered successful update to $new_rev."
    exit 0
  fi
  if [[ "$active" == "$txn_old" ]]; then
    local msg="VPS kesintisi release geçişini yarıda bıraktı; önceki sürüm etkin bırakıldı. Güncellemeyi yeniden çalıştırın (/guncelle ya da SSH)."
    if ! systemctl is-active --quiet "$SERVICE"; then
      systemctl reset-failed "$SERVICE" >/dev/null 2>&1 || true
      if ! systemctl restart "$SERVICE"; then
        msg="$msg Önceki sürüm seçildi ancak Telegram-ready değil; journalctl -u rlstg kontrol edin."
      fi
    fi
    [[ "$txn_new" != "$txn_old" ]] && rm -rf -- "$txn_new"
    new_rev=$txn_rev
    rm -f -- "$TRANSACTION_FILE"
    set_result failed "$msg"
    remove_active_request
    echo "$msg" >&2
    exit 1
  fi
  set_result failed "Güncelleme journal'ı ile etkin release uyuşmuyor; otomatik değişiklik yapılmadı. SSH ile kontrol gerekli."
  remove_active_request
  echo "Current release does not match update journal; no automatic switch was attempted." >&2
  exit 1
}

recover_interrupted_switch
if [[ ! -s "$TOKEN_FILE" || -L "$TOKEN_FILE" || $(stat -c '%u:%g:%a' "$TOKEN_FILE" 2>/dev/null || true) != "0:0:600" ]]; then
  set_result failed "GitHub token dosyası eksik veya güvenli izinlerde değil; etkin release değişmedi. SSH ya da Telegram /tokenyenile ile düzeltin."
  remove_active_request
  echo "GitHub token file is missing or has unsafe ownership/permissions." >&2
  exit 1
fi
# The PAT is only exposed to this Git process through an askpass helper. It is
# neither put in origin nor passed as a command-line argument; suppress Git's
# raw transport error so no server-supplied text can leak into Telegram/logs.
# shellcheck disable=SC1090
source "$TOKEN_FILE"
if [[ -z "${GH_READ_TOKEN:-}" ]]; then
  set_result failed "GitHub erişim token'ı boş; root token dosyasını yenileyin."
  remove_active_request
  echo "GitHub read token is empty." >&2
  exit 1
fi
if ! GH_READ_TOKEN="$GH_READ_TOKEN" GIT_ASKPASS="$ASKPASS" GIT_TERMINAL_PROMPT=0 \
  git -C "$APP_DIR" -c credential.helper= fetch --prune origin main >/dev/null 2>/dev/null; then
  unset GH_READ_TOKEN
  set_result failed "GitHub erişimi başarısız (token süresi, repo salt-okunur yetkisi veya ağ kontrol edilmeli). Etkin sürüm değişmedi."
  remove_active_request
  echo "GitHub fetch failed; active release was not changed." >&2
  exit 1
fi
unset GH_READ_TOKEN
new_rev=$(git -C "$APP_DIR" rev-parse refs/remotes/origin/main)
old_target=$(readlink -f "$CURRENT")
old_release_rev=$(basename "$old_target")
if [[ "$old_release_rev" == "$new_rev" ]]; then
  new_rev=$old_release_rev
  set_result succeeded "Zaten main'in güncel sürümünde; değişiklik uygulanmadı."
  remove_active_request
  echo "Already up to date ($new_rev)."
  exit 0
fi
if [[ ! "$new_rev" =~ ^[0-9a-f]{40}$ || "$old_target" != "$RELEASES"/* ]]; then
  rollback_and_fail "Güncelleme commit'i veya etkin release yolu geçersiz; mevcut sürüm korunuyor."
fi

stage="$RELEASES/.stage-$new_rev-$$"
new_target="$RELEASES/$new_rev"
reuse_candidate=false
if [[ -e "$new_target" ]]; then
  if [[ -d "$new_target" && ! -L "$new_target" \
        && -f "$new_target/.stage-hazir" \
        && -x "$new_target/.venv/bin/python" \
        && -f "$new_target/telegram/vds_bot.py" \
        && -f "$new_target/updateflow.py" \
        && -f "$new_target/backup.py" \
        && -f "$new_target/deploy/update.sh" ]]; then
    # Power loss after stage promotion but before the journal: reuse this inactive,
    # root-owned release and rerun the checks before any symlink switch.
    stage="$new_target"
    reuse_candidate=true
    candidate_created=1
  else
    rm -rf -- "$new_target"
  fi
fi
if [[ "$reuse_candidate" != true ]]; then
  # Keep 022 limited to code extraction and environment construction. The
  # updater's request/backup/diagnostic files retain their explicit modes.
  if ! (
    umask 022
    mkdir -m 0755 "$stage"
    if ! git -C "$APP_DIR" archive "$new_rev" | tar -x -C "$stage"; then
      exit 1
    fi
    python3 -m venv "$stage/.venv" || exit 1
    pip_komut=("$stage/.venv/bin/python" -m pip)
    if [[ -n "${RLSTG_PIP_CMD:-}" ]]; then read -r -a pip_komut <<<"$RLSTG_PIP_CMD"; fi
    "${pip_komut[@]}" install --disable-pip-version-check --no-cache-dir -r "$stage/requirements.txt" >/dev/null || exit 1
    "${pip_komut[@]}" check >/dev/null || exit 1
    : >"$stage/.stage-hazir" || exit 1
  ); then
    rollback_and_fail "Yeni kod release veya Python ortamı oluşturulamadı; etkin sürüm korunuyor."
  fi
fi
# rlstg video files stay outside releases (reference config-file symlinks).
if [[ ! -L "$stage/data" ]]; then
  rm -rf -- "$stage/data"
  ln -s "${RLSTG_DATA_DIR:-/var/lib/rlstg/data}" "$stage/data"
fi
if ! validate_release_access "$stage"; then
  rollback_and_fail "Yeni release ağacı rlstg kullanıcısı tarafından okunamıyor veya çalıştırılamıyor; etkin sürüm korunuyor."
fi
# Preflight captures live in a separate root-controlled directory, never under
# the bot-writable state path, so the service user cannot delete or replace them.
# Ownership and mode are not enough: an already installed updater unit may keep
# /var/log read-only, so the directory must also prove this process can write.
STATE_WRITER="$stage/updateflow.py"
if ! "$stage/.venv/bin/python" - "$stage" "$DIAGNOSTIC_DIR" <<'PY'
import importlib.util
import os
import sys

target = sys.argv[1]
path = os.path.join(target, "updateflow.py")
spec = importlib.util.spec_from_file_location("updateflow_candidate", path)
if spec is None or spec.loader is None:
    raise SystemExit(f"updateflow.py could not be loaded from {path}")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod.ensure_writable_preflight_diagnostic_dir(sys.argv[2])
PY
then
  # An older installed unit only grants the release tree, so use the same
  # root:root 0700 layout there for this run. The next update loads the unit
  # shipped in the new release and then uses the preferred path again. Neither
  # location is reachable by the bot user.
  if ! "$stage/.venv/bin/python" - "$stage" "$FALLBACK_DIAGNOSTIC_DIR" <<'PY'
import importlib.util
import os
import sys

target = sys.argv[1]
path = os.path.join(target, "updateflow.py")
spec = importlib.util.spec_from_file_location("updateflow_candidate", path)
if spec is None or spec.loader is None:
    raise SystemExit(f"updateflow.py could not be loaded from {path}")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod.ensure_writable_preflight_diagnostic_dir(sys.argv[2])
PY
  then
    rollback_and_fail "Root-only tanı dizini ($DIAGNOSTIC_DIR veya $FALLBACK_DIAGNOSTIC_DIR) güvenli şekilde hazırlanamadı; etkin sürüm korunuyor."
  fi
  DIAGNOSTIC_DIR=$FALLBACK_DIAGNOSTIC_DIR
fi
# Retain failed captures for 14 days; cleanup runs on the next updater invocation.
find "$DIAGNOSTIC_DIR" -maxdepth 1 -type f -uid 0 -perm 600 \
  \( -name 'update-preflight-failure-*.log' -mtime +14 -o -name '.update-preflight.*' -mtime +14 \) -delete
preflight_log=$(mktemp "$DIAGNOSTIC_DIR/.update-preflight.XXXXXX")
chmod 0600 "$preflight_log"
if systemd-run 9>&- --quiet --wait --pipe --collect \
  --property=Type=oneshot \
  --property=User="$SERVICE_USER" \
  --property=Group="${RLSTG_SERVICE_GROUP:-$SERVICE_USER}" \
  --property=WorkingDirectory="$stage" \
  --property=EnvironmentFile="$ENV_FILE" \
  --property=Environment=RLSTG_UPDATE_STATE_DIR="$STATE_DIR" \
  --property=Environment=RLSTG_ENV_FILE="$ENV_FILE" \
  --property=Environment=RLSTG_DATA_DIR="${RLSTG_DATA_DIR:-/var/lib/rlstg/data}" \
  --property=Environment=PYTHONDONTWRITEBYTECODE=1 \
  "$stage/.venv/bin/python" -m telegram.saglik --check >"$preflight_log" 2>&1; then
  rm -f -- "$preflight_log"
else
  preflight_exit=$?
  diagnostic_log=$preflight_log
  if retained_log=$("$stage/.venv/bin/python" - "$preflight_log" "$DIAGNOSTIC_DIR" "$new_rev" "$stage" 2>/dev/null <<'PY'
import importlib.util
import os
import sys

target = sys.argv[4]
path = os.path.join(target, "updateflow.py")
spec = importlib.util.spec_from_file_location("updateflow_candidate", path)
if spec is None or spec.loader is None:
    raise SystemExit(f"updateflow.py could not be loaded from {path}")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
print(mod.retain_preflight_log(sys.argv[1], sys.argv[2], sys.argv[3]))
PY
  ); then
    diagnostic_log=$retained_log
  else
    # mktemp already created this in the root-only diagnostics directory;
    # keep it in place if the release's helper cannot rename it safely.
    chmod 0600 "$preflight_log" || true
  fi
  preflight_details=$("$stage/.venv/bin/python" - "$diagnostic_log" "$stage" "$preflight_exit" <<'PY' 2>/dev/null
import importlib.util
import os
import sys
from pathlib import Path

target = sys.argv[2]
path = os.path.join(target, "updateflow.py")
spec = importlib.util.spec_from_file_location("updateflow_candidate", path)
if spec is None or spec.loader is None:
    raise SystemExit(f"updateflow.py could not be loaded from {path}")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
try:
    output = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
except OSError:
    output = ""
print(mod.preflight_failure_details(output, diagnostic_path=sys.argv[1], exit_code=int(sys.argv[3])))
PY
  ) || preflight_details="Ön kontrol beklenmeyen bir hatayla başarısız oldu; traceback Telegram'a aktarılmadı. Güvenli tanı kaydı: $diagnostic_log"
  rollback_and_fail $'Yeni sürüm ön kontrolü başarısız oldu; etkin sürüm korunuyor.\n'"$preflight_details"
fi

if [[ "$reuse_candidate" != true ]]; then
  mv -- "$stage" "$new_target"
fi
stage=""
candidate_created=1
STATE_WRITER="$new_target/updateflow.py"
# The journal is written for manual/SSH runs as well. A power loss right after
# the atomic switch leaves no process to run the EXIT handler, so the next
# updater invocation must be able to verify the switched release or roll it
# back instead of reporting "already up to date". Telegram runs keep their own
# request id; manual runs use the generated checkpoint id.
if ! python3 - "$TRANSACTION_FILE" "$checkpoint_id" "$old_target" "$new_target" "$new_rev" "$new_target" <<'PY'
import importlib.util
import os
import sys
from pathlib import Path

target = sys.argv[6]
path = os.path.join(target, "updateflow.py")
spec = importlib.util.spec_from_file_location("updateflow_candidate", path)
if spec is None or spec.loader is None:
    raise SystemExit(f"updateflow.py could not be loaded from {path}")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod._atomic_json(Path(sys.argv[1]), {
    "request_id": sys.argv[2],
    "old_target": sys.argv[3],
    "new_target": sys.argv[4],
    "new_rev": sys.argv[5],
})
PY
then
  rollback_and_fail "Güncelleme recovery journal'ı güvenli yazılamadı; etkin sürüm korunuyor."
fi
if ! systemctl is-active --quiet "$SERVICE"; then
  rollback_and_fail "Eski servis aktif değil; checkpoint doğrulanmadan release geçişi yapılmadı."
fi
if ! write_checkpoint_request; then
  rollback_and_fail "Worker checkpoint isteği güvenli yazılamadı; eski release çalışır durumda bırakıldı."
fi
checkpoint_status=$(python3 - "$new_target" "$CHECKPOINT_RESULT" "$checkpoint_id" "$CHECKPOINT_WAIT_SECONDS" <<'PYWAIT'
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import updateflow
updateflow.CHECKPOINT_RESULT_FILE = Path(sys.argv[2])
print(updateflow.wait_checkpoint_result(sys.argv[3], int(sys.argv[4])))
PYWAIT
)
if [[ "$checkpoint_status" == failed ]]; then
  rollback_and_fail "Eski servis worker checkpoint'ini reddetti (video işi/kuyruk güvenli biçimde boşalmadı); release geçişi iptal edildi."
elif [[ "$checkpoint_status" != succeeded ]]; then
  rollback_and_fail "Eşleşen worker checkpoint yanıtı ${CHECKPOINT_WAIT_SECONDS} sn içinde alınamadı; çalışan servis durdurulmadı."
fi

# The bot stays alive but pauses source intake after acknowledging the checkpoint.
# Stop it while the old release is still selected; only a clean stop permits a switch.
if (( ! service_stopped )); then
  service_stopped=1
  if ! systemctl stop "$SERVICE" || systemctl is-active --quiet "$SERVICE"; then
    rollback_and_fail "Worker checkpoint alındı ancak eski servis kontrollü biçimde durmadı; eski release korunuyor."
  fi
fi
remove_checkpoint_request

# ---- Phase 2: encrypted persistent-data backup -----------------------------
# The worker checkpoint is verified and the old service is stopped, but the
# symlink still selects the old release. Back up the four persistent files now;
# any failure aborts here, so the old release stays selected and the EXIT/rollback
# paths restart the old service. Only a verified backup permits the switch.
BACKUP_DIR=${RLSTG_BACKUP_DIR:-/var/backups/rlstg}
BACKUP_RECIPIENT=${RLSTG_BACKUP_RECIPIENT:-/etc/rlstg-backup-recipient.pem}
BACKUP_WORK_DIR=${RLSTG_BACKUP_WORK_DIR:-/run/rlstg-update}
if ! prepare_root_only_dir "$BACKUP_DIR"; then
  # A unit installed before Phase 2 grants write access only to the release
  # tree. Git's metadata directory is root-owned, invisible to `git status`, and
  # never writable by the bot user, so it is an acceptable fallback for this run;
  # the next update loads the unit from the new release and uses the preferred
  # path again.
  BACKUP_DIR="$APP_DIR/.git/rlstg-backups"
  if ! prepare_root_only_dir "$BACKUP_DIR"; then
    rollback_and_fail "Şifreli yedek dizini root'a özel olarak hazırlanamadı; release değiştirilmedi. Sebep: $BACKUP_DIR yazılamıyor veya güvenli izinlerde değil."
  fi
fi
if ! prepare_root_only_dir "$BACKUP_WORK_DIR"; then
  backup_work_temp=$(mktemp -d "${TMPDIR:-/tmp}/rlstg-backup.XXXXXX" 2>/dev/null || true)
  BACKUP_WORK_DIR=$backup_work_temp
  if [[ -z "$BACKUP_WORK_DIR" ]] || ! prepare_root_only_dir "$BACKUP_WORK_DIR"; then
    rollback_and_fail "Geçici şifreleme dizini güvenli biçimde hazırlanamadı; release değiştirilmedi."
  fi
fi
backup_plaintext="$BACKUP_WORK_DIR/backup-plaintext.tar"
backup_output=""
if ! backup_output=$(python3 "$new_target/backup.py" \
  --plaintext "$backup_plaintext" \
  --backup-dir "$BACKUP_DIR" \
  --recipient "$BACKUP_RECIPIENT" 2>&1); then
  # backup.py only reports paths, exit codes and exception types; file contents,
  # tokens and key material never reach this message or the update status file.
  backup_reason=$(printf '%s' "$backup_output" | tr -d '\r' | tr '\n' ' ')
  backup_reason=${backup_reason:0:240}
  [[ -n "$backup_reason" ]] || backup_reason="neden bildirilmedi"
  rollback_and_fail "Şifreli kalıcı veri yedeği oluşturulamadı veya doğrulanamadı; release değiştirilmedi. Sebep: $backup_reason"
fi
remove_plaintext_backup
echo "Encrypted persistent-data backup verified: ${backup_output%%$'\n'*}"

next_link="$APP_DIR/.current.next.$$"
ln -s "$new_target" "$next_link"
# Arm recovery before the atomic rename: a signal immediately after mv must not
# leave the EXIT handler believing the old release is still selected.
switched=1
mv -Tf -- "$next_link" "$CURRENT"
if ! systemctl start "$SERVICE" || ! systemctl is-active --quiet "$SERVICE"; then
  rollback_and_fail "Yeni sürüm Telegram-ready durumuna ulaşamadı; eski sürüme dönülüyor."
fi
switched=0
service_stopped=0
rm -f -- "$TRANSACTION_FILE"
cleanup_status_written=true
if [[ "$telegram" == true && -n "$request_id" ]]; then
  if ! python3 "$STATE_WRITER" succeeded --request-id "$request_id" \
    --old-rev "$old_rev" --new-rev "$new_rev" \
    --message "Güncelleme tamamlandı; Telegram bağlantısı ve servis readiness doğrulandı."; then
    cleanup_status_written=false
    echo "Başarılı güncelleme Telegram durum bildirimi yazılamadı; eski release temizliği atlandı." >&2
  fi
fi
remove_active_request
echo "Updated rlstg: $old_release_rev -> $new_rev (systemd READY=1)."
# Pruning is intentionally after READY=1, transaction closure, and the terminal
# Telegram status write. Recovery/rollback paths exit earlier and never prune.
if [[ "$cleanup_status_written" == true ]]; then
  python3 "$new_target/deploy/prune-releases.py" \
    "$RELEASES" "$CURRENT" "$old_target" "$TRANSACTION_FILE" || \
    echo "Release cleanup helper failed; update remains successful." >&2
else
  echo "Release cleanup skipped because the success status was not recorded." >&2
fi
systemctl --no-pager --full status "$SERVICE"
