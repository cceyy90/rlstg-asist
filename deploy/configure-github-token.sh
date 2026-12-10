#!/usr/bin/env bash
# Repo kapsamlı GitHub salt-okunur token'ını güvenle saklar ve doğrular.
# Token asla ekrana basılmaz, origin URL'sine veya komut argümanına yazılmaz.
set -euo pipefail
unset GH_READ_TOKEN GIT_TRACE GIT_TRACE_PACKET GIT_TRACE_CURL GIT_CURL_VERBOSE 2>/dev/null || true
APP_DIR=${RLSTG_APP_DIR:-/opt/rlstg-asist}
SECRET_FILE=${RLSTG_GITHUB_SECRET_FILE:-/etc/rlstg.github.env}
LOCK_FILE=${RLSTG_UPDATE_LOCK_FILE:-/run/lock/rlstg/update.lock}
SERVICE_USER=${RLSTG_SERVICE_USER:-rlstg}
REPO_URL=${RLSTG_REPO_URL:-https://github.com/cceyy90/rlstg-asist.git}
REQUEST_FILE=${RLSTG_UPDATE_STATE_DIR:-/var/lib/rlstg/update}/bot/request.json
ASKPASS="$APP_DIR/current/deploy/git-askpass.sh"
replace=false
if [[ ${1:-} == --replace ]]; then replace=true; elif [[ $# -gt 0 ]]; then
  echo "Kullanım: bash $0 [--replace]" >&2
  exit 2
fi
if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo "Root olarak çalıştırın: sudo bash $APP_DIR/current/deploy/configure-github-token.sh [--replace]" >&2
  exit 1
fi
if [[ ! -f "$LOCK_FILE" ]]; then
  echo "Ortak bakım kilidi kurulu değil; önce deploy/install.sh çalıştırın." >&2
  exit 1
fi
if [[ $(stat -c '%u:%g:%a' "$LOCK_FILE") != "0:$(getent group "$SERVICE_USER" | cut -d: -f3):660" ]]; then
  echo "Ortak bakım kilidi root:$SERVICE_USER 0660 olmalı." >&2
  exit 1
fi
exec 9>>"$LOCK_FILE"
if ! flock -n 9; then
  echo "Güncelleme veya yeniden başlatma sürüyor; token değiştirilmedi." >&2
  exit 1
fi
if [[ -e "$REQUEST_FILE" ]]; then
  echo "Bekleyen bir güncelleme isteği var; token değiştirilmedi." >&2
  exit 1
fi
if [[ ! -x "$ASKPASS" || ! -d "$APP_DIR/.git" ]]; then
  echo "Git checkout veya Git askpass yardımcısı eksik: $APP_DIR" >&2
  exit 1
fi
if [[ -L "$SECRET_FILE" || ( -e "$SECRET_FILE" && ! -f "$SECRET_FILE" ) ]]; then
  echo "GitHub token yolu güvenli değil (normal dosya olmalı)." >&2
  exit 1
fi
if [[ -e "$SECRET_FILE" ]]; then
  owner=$(stat -c '%u' "$SECRET_FILE")
  mode=$(stat -c '%a' "$SECRET_FILE")
  if [[ "$owner" != 0 || "$mode" != 600 ]]; then
    echo "GitHub token dosyası root:root 0600 olmalı." >&2
    exit 1
  fi
fi
remote=$(git -C "$APP_DIR" remote get-url origin)
case "$remote" in
  "$REPO_URL"|"${REPO_URL%.git}") ;;
  *) echo "origin beklenmeyen adres; önce temiz HTTPS adresine ayarlayın." >&2; exit 1 ;;
esac

validate_token() {
  local candidate=$1
  [[ -n "$candidate" ]] || return 1
  GH_READ_TOKEN="$candidate" GIT_ASKPASS="$ASKPASS" GIT_TERMINAL_PROMPT=0 \
    git -C "$APP_DIR" -c credential.helper= ls-remote --exit-code origin refs/heads/main >/dev/null 2>&1
}

if [[ -s "$SECRET_FILE" && "$replace" != true ]]; then
  # shellcheck disable=SC1090
  source "$SECRET_FILE"
  if validate_token "${GH_READ_TOKEN:-}"; then
    echo "Mevcut GitHub token'ı origin/main için geçerli; korundu."
    unset GH_READ_TOKEN
    exit 0
  fi
  unset GH_READ_TOKEN
  echo "Saklanan GitHub token'ı reddedildi/süresi doldu. --replace ile yenileyin." >&2
  exit 1
fi

read -r -s -p "Fine-grained GitHub token (salt okunur, repo kapsamlı): " token
printf '\n'
if [[ ! "$token" =~ ^(github_pat_[A-Za-z0-9_]{29,245}|ghp_[A-Za-z0-9]{36})$ ]]; then
  unset token
  echo "Token biçimi reddedildi; mevcut token değiştirilmedi." >&2
  exit 1
fi
if ! validate_token "$token"; then
  unset token
  echo "GitHub erişim denemesi başarısız; repo yetkisi, süre ve ağ kontrol edin. Token değiştirilmedi." >&2
  exit 1
fi
umask 077
tmp_file=$(mktemp /etc/.rlstg.github.env.XXXXXX)
trap 'rm -f "$tmp_file"; unset token GH_READ_TOKEN' EXIT
printf 'GH_READ_TOKEN=%s\n' "$token" > "$tmp_file"
chown root:root "$tmp_file"
chmod 0600 "$tmp_file"
mv -f "$tmp_file" "$SECRET_FILE"
trap - EXIT
unset token GH_READ_TOKEN
echo "GitHub token'ı doğrulandı ve root:root 0600 olarak saklandı: $SECRET_FILE"
