#!/usr/bin/env bash
# Temiz VDS tek komut kurulumu:
#   curl -fsSL https://raw.githubusercontent.com/cceyy90/rlstg-asist/main/deploy/bootstrap.sh | sudo bash
#
# Depoyu temiz HTTPS ile klonlar (zaten varsa yalnızca doğrular) ve tüm kurulumu
# deploy/install.sh'a devreder. GitHub dışında hiçbir dosya elle oluşturulmaz.
set -euo pipefail
APP_DIR=${RLSTG_APP_DIR:-/opt/rlstg-asist}
REPO_URL=${RLSTG_REPO_URL:-https://github.com/cceyy90/rlstg-asist.git}

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo "Root olarak çalıştırın: curl ... | sudo bash" >&2
  exit 1
fi
if [[ ! -e /etc/os-release ]]; then
  echo "/etc/os-release bulunamadı; desteklenmeyen sistem." >&2
  exit 1
fi
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends git ca-certificates curl >/dev/null

if [[ -d "$APP_DIR/.git" ]]; then
  remote=$(git -C "$APP_DIR" remote get-url origin 2>/dev/null || true)
  if [[ "$remote" != "$REPO_URL" && "$remote" != "${REPO_URL%.git}" ]]; then
    echo "Mevcut $APP_DIR deposunun origin'i beklenen adres değil: $remote" >&2
    exit 1
  fi
  git -C "$APP_DIR" fetch --prune origin main
else
  if [[ -e "$APP_DIR" && -n "$(ls -A "$APP_DIR" 2>/dev/null)" ]]; then
    echo "$APP_DIR mevcut ve boş değil; üzerine yazılmadı." >&2
    exit 1
  fi
  install -d -m 0755 "$(dirname "$APP_DIR")"
  git clone --branch main "$REPO_URL" "$APP_DIR"
fi

exec bash "$APP_DIR/deploy/install.sh" "$@"
