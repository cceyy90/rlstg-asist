#!/usr/bin/env bash
# rlstg-asist VDS kurulumu ve mevcut kurulumu doğrulanmış main'e yakınsama.
#
#   Temiz VDS (tek komut):
#     curl -fsSL https://raw.githubusercontent.com/cceyy90/rlstg-asist/main/deploy/bootstrap.sh \
#       | sudo bash
#
#   Eski /home/rlstg/rlstg-asist kurulumu için doğrudan bu script'i
#   çalıştırmayın: deploy/README.md içindeki migrate-vds.py prosedürünü izleyin.
#   Yeni düzende mevcut host yakınsaması: current/deploy/install.sh --converge.
#
# Kurulan HER dosya doğrulanmış origin/main commit'inden `git archive` ile
# üretilir; çalışma ağacı kaynak olarak kullanılmaz. Kalıcı veriler
# (/var/lib/rlstg/data, /etc/rlstg.env) asla ezilmez.
set -euo pipefail
unset GH_READ_TOKEN 2>/dev/null || true

APP_DIR=${RLSTG_APP_DIR:-/opt/rlstg-asist}
STATE_DIR=${RLSTG_UPDATE_STATE_DIR:-/var/lib/rlstg/update}
DATA_DIR=${RLSTG_DATA_DIR:-/var/lib/rlstg/data}
LIB_DIR=${RLSTG_LIB_DIR:-/var/lib/rlstg}
ENV_FILE=${RLSTG_ENV_FILE:-/etc/rlstg.env}
TOKEN_FILE=${RLSTG_GITHUB_SECRET_FILE:-/etc/rlstg.github.env}
SERVICE_USER=${RLSTG_SERVICE_USER:-rlstg}
REPO_URL=${RLSTG_REPO_URL:-https://github.com/cceyy90/rlstg-asist.git}
RELEASES="$APP_DIR/releases"
CURRENT="$APP_DIR/current"
LOCK_DIR=/run/lock/rlstg
DIAGNOSTIC_DIR=${RLSTG_DIAGNOSTIC_DIR:-/var/log/rlstg-update}
HELPER_DIR=${RLSTG_HELPER_DIR:-/usr/local/libexec/rlstg}

MODE=install
if [[ ${1:-} == --converge ]]; then MODE=converge
elif [[ $# -gt 0 ]]; then echo "Kullanım: bash $0 [--converge]" >&2; exit 2; fi

ASKPASS_TMP=""; STAGE_DIR=""
cleanup_installer() {
  local rc=$?
  trap - EXIT
  [[ -z "$ASKPASS_TMP" ]] || rm -f -- "$ASKPASS_TMP"
  if [[ -n "$STAGE_DIR" && -d "$STAGE_DIR" ]]; then
    case "$STAGE_DIR" in "$RELEASES"/.stage-install.*) rm -rf -- "$STAGE_DIR" ;; esac
  fi
  exit "$rc"
}
trap cleanup_installer EXIT

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo "Root olarak çalıştırın: sudo bash $APP_DIR/deploy/install.sh" >&2
  exit 1
fi
if [[ ! -f "$APP_DIR/deploy/install.sh" || ! -f "$APP_DIR/requirements.txt" || ! -d "$APP_DIR/.git" ]]; then
  echo "Beklenen Git checkout yok: $APP_DIR" >&2
  echo "Önce: git clone $REPO_URL $APP_DIR" >&2
  exit 1
fi
origin_url=$(git -C "$APP_DIR" remote get-url origin 2>/dev/null || true)
if [[ "$origin_url" != "$REPO_URL" && "$origin_url" != "${REPO_URL%.git}" ]]; then
  echo "Kurulum reddedildi: origin $REPO_URL olmalı (temiz HTTPS, kimlik bilgisi yok)." >&2
  echo "Düzeltme: git -C $APP_DIR remote set-url origin $REPO_URL" >&2
  exit 1
fi
if [[ -r /etc/os-release ]]; then . /etc/os-release; fi
if [[ ${ID:-} != ubuntu && ${ID:-} != debian ]]; then
  echo "Bu kurulum Ubuntu/Debian VDS görüntüleri içindir (${PRETTY_NAME:-bilinmiyor})." >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends git python3 python3-venv python3-pip ca-certificates sudo openssh-client curl tzdata >/dev/null
if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "Python 3.10 veya üstü gerekli." >&2
  exit 1
fi

# ---- Kullanıcı ve kalıcı yollar -------------------------------------------
if ! getent group "$SERVICE_USER" >/dev/null; then groupadd --system "$SERVICE_USER"; fi
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  useradd --system --gid "$SERVICE_USER" --home-dir "$LIB_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
fi
install -d -m 0755 "$LIB_DIR"
install -d -m 0755 -o "$SERVICE_USER" -g "$SERVICE_USER" "$LIB_DIR/data" "$LIB_DIR/data/pending"
python3 "$(dirname "$0")/state-permissions.py" "$STATE_DIR" "$SERVICE_USER"
# Paylaşılan bakım kilidi: root sahibi, grup rlstg; bot flock edebilir,
# dosyayı/dizini değiştiremez.
if [[ -L "$LOCK_DIR" || ( -e "$LOCK_DIR" && ! -d "$LOCK_DIR" ) ]]; then
  echo "Güvensiz kilit dizini: $LOCK_DIR" >&2; exit 1
fi
install -d -o root -g "$SERVICE_USER" -m 0750 "$LOCK_DIR"
if [[ ! -e /run/lock/rlstg/update.lock ]]; then
  install -o root -g "$SERVICE_USER" -m 0660 /dev/null "$LOCK_DIR/update.lock"
fi
# Root'a özel ön kontrol tanı dizini (bot kullanıcısı giremez).
if [[ -L "$DIAGNOSTIC_DIR" || ( -e "$DIAGNOSTIC_DIR" && ! -d "$DIAGNOSTIC_DIR" ) ]]; then
  echo "Güvensiz tanı dizini: $DIAGNOSTIC_DIR" >&2; exit 1
fi
install -d -o root -g root -m 0700 "$DIAGNOSTIC_DIR"
install -d -o root -g root -m 0755 "$HELPER_DIR"
(umask 022; install -d -m 0755 "$RELEASES")
chmod 0755 "$RELEASES"

# ---- Kaynağı doğrula (GitHub main tek kaynak) ------------------------------
if [[ -e "$TOKEN_FILE" || -L "$TOKEN_FILE" ]] && \
  { [[ -L "$TOKEN_FILE" ]] || [[ $(stat -c '%u:%g:%a' "$TOKEN_FILE" 2>/dev/null || true) != "0:0:600" ]]; }; then
  echo "GitHub token dosyası root:root 0600 normal dosya olmalı: $TOKEN_FILE" >&2
  exit 1
fi
if [[ -s "$TOKEN_FILE" ]]; then
  # shellcheck disable=SC1090
  source "$TOKEN_FILE"
  ASKPASS_TMP=$(mktemp "${TMPDIR:-/var/tmp}/rlstg-askpass.XXXXXX")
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
    echo "Saklanan GitHub token'ı ile origin/main çekilemedi (süre/yetki/ağ)." >&2
    exit 1
  fi
  rm -f -- "$ASKPASS_TMP"; ASKPASS_TMP=""
  unset GH_READ_TOKEN
else
  echo "GitHub main doğrulanıyor; Git salt-okunur PAT sorabilir." >&2
  if ! git -C "$APP_DIR" -c credential.helper= fetch --prune origin main; then
    echo "origin/main çekilemedi; doğrulanmamış checkout'tan kurulum yapılmaz." >&2
    exit 1
  fi
fi
SOURCE_REV=$(git -C "$APP_DIR" rev-parse refs/remotes/origin/main)
if [[ ! "$SOURCE_REV" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Doğrulanan origin/main commit değil; durduruldu." >&2
  exit 1
fi
echo "Doğrulanmış kaynak: origin/main $SOURCE_REV"

# ---- Release ağacı (yalnızca doğrulanmış commit) ---------------------------
RELEASE_DIR="$RELEASES/$SOURCE_REV"
if [[ -d "$RELEASE_DIR" && ! -L "$RELEASE_DIR" && -x "$RELEASE_DIR/.venv/bin/python" \
      && -f "$RELEASE_DIR/updateflow.py" && -f "$RELEASE_DIR/deploy/update.sh" ]]; then
  echo "Doğrulanmış release yeniden kullanılıyor: $RELEASE_DIR"
else
  [[ ! -e "$RELEASE_DIR" && ! -L "$RELEASE_DIR" ]] || rm -rf -- "$RELEASE_DIR"
  echo "Release $SOURCE_REV hazırlanıyor..."
  STAGE_DIR=$(umask 022; mktemp -d "$RELEASES/.stage-install.XXXXXX")
  (
    umask 022
    chmod 0755 "$STAGE_DIR"
    git -C "$APP_DIR" archive "$SOURCE_REV" | tar -x -C "$STAGE_DIR"
    rm -rf -- "$STAGE_DIR/data"
    ln -s "$DATA_DIR" "$STAGE_DIR/data"
    python3 -m venv "$STAGE_DIR/.venv"
    "$STAGE_DIR/.venv/bin/python" -m pip install --disable-pip-version-check --upgrade pip >/dev/null
    "$STAGE_DIR/.venv/bin/python" -m pip install --disable-pip-version-check --no-cache-dir \
      -r "$STAGE_DIR/requirements.txt" >/dev/null
    "$STAGE_DIR/.venv/bin/python" -m pip check >/dev/null
  )
  chown -R root:root "$STAGE_DIR"
  chown "$SERVICE_USER:$SERVICE_USER" "$STAGE_DIR/data" 2>/dev/null || true
  mv -- "$STAGE_DIR" "$RELEASE_DIR"
  STAGE_DIR=""
fi
if ! runuser -u "$SERVICE_USER" -- test -x "$RELEASE_DIR/.venv/bin/python"; then
  echo "Release $SERVICE_USER tarafından çalıştırılamıyor: $RELEASE_DIR" >&2
  exit 1
fi

# ---- Sır dosyası (.env) ----------------------------------------------------
if [[ ! -e "$ENV_FILE" && ! -L "$ENV_FILE" ]]; then
  install -o root -g "$SERVICE_USER" -m 0640 "$RELEASE_DIR/deploy/rlstg.env.example" "$ENV_FILE"
  echo
  echo "DURUM: $ENV_FILE oluşturuldu (örnekten). TELEGRAM_BOT_TOKEN, ALLOWED_CHAT_IDS ve"
  echo "GEMINI_API_KEY alanlarını doldurup bu kurulumu tekrar çalıştırın:"
  echo "  nano $ENV_FILE"
  echo "  sudo bash $APP_DIR/deploy/install.sh"
  exit 0
fi
chown root:"$SERVICE_USER" "$ENV_FILE"
chmod 0640 "$ENV_FILE"
EKSIK=""
for k in TELEGRAM_BOT_TOKEN GEMINI_API_KEY ALLOWED_CHAT_IDS; do
  v=$(grep -E "^${k}=" "$ENV_FILE" | head -n1 | cut -d= -f2- || true)
  [[ -n "${v// /}" ]] || EKSIK="$EKSIK $k"
done
if [[ -n "$EKSIK" ]]; then
  echo
  echo "DURUM: $ENV_FILE içinde boş zorunlu alanlar:$EKSIK"
  echo "Doldurup tekrar çalıştırın: sudo bash $APP_DIR/deploy/install.sh"
  [[ ${RLSTG_INSTALL_PREPARE:-0} != 1 ]] || exit 1
  exit 0
fi

# Geçiş hazırlığı servis/birim/current değiştirmeden tamamlanabilir.
if [[ ${RLSTG_INSTALL_PREPARE:-0} == 1 ]]; then
  echo "HAZIR: $RELEASE_DIR (servis değiştirilmedi)"
  exit 0
fi

# ---- Aktif release ---------------------------------------------------------
# Yeni host ilk release'i burada alır. Kurulu host'ta release DEĞİŞTİRİLMEZ:
# geçişi checkpoint + rollback ile güncelleyici yapar.
pending_release=false
if [[ -L "$CURRENT" ]]; then
  current_target=$(readlink -f "$CURRENT")
  if [[ ! -d "$current_target/.venv" ]]; then
    echo "Mevcut current release eksik: $current_target" >&2
    exit 1
  fi
  [[ "$(basename "$current_target")" == "$SOURCE_REV" ]] || pending_release=true
elif [[ ! -e "$CURRENT" ]]; then
  link_tmp="$APP_DIR/.current.install.$$"
  ln -s "$RELEASE_DIR" "$link_tmp"
  mv -Tf -- "$link_tmp" "$CURRENT"
else
  echo "$CURRENT var ama release symlink değil; üzerine yazılmıyor." >&2
  exit 1
fi

# ---- Kurtarıcı, birimler, token -------------------------------------------
install -o root -g root -m 0644 "$RELEASE_DIR/deploy/surum_kurtarma.py" "$HELPER_DIR/surum_kurtarma.py"
install -o root -g root -m 0644 "$RELEASE_DIR/deploy/rlstg-tmpfiles.conf" /etc/tmpfiles.d/rlstg.conf
systemd-tmpfiles --create /etc/tmpfiles.d/rlstg.conf
install -o root -g root -m 0644 "$RELEASE_DIR/deploy/systemd/rlstg-recovery.service" /etc/systemd/system/rlstg-recovery.service
install -o root -g root -m 0644 "$RELEASE_DIR/deploy/systemd/rlstg-bot.service" /etc/systemd/system/rlstg-bot.service
install -o root -g root -m 0644 "$RELEASE_DIR/deploy/systemd/rlstg-update.service" /etc/systemd/system/rlstg-update.service
install -o root -g root -m 0644 "$RELEASE_DIR/deploy/systemd/rlstg-update.path" /etc/systemd/system/rlstg-update.path
chmod 0755 "$CURRENT/deploy/git-askpass.sh" 2>/dev/null || true
install -o root -g root -m 0440 "$RELEASE_DIR/deploy/rlstg-restart.sudoers" /etc/sudoers.d/rlstg-restart
visudo -cf /etc/sudoers.d/rlstg-restart
systemctl daemon-reload

bash "$RELEASE_DIR/deploy/configure-github-token.sh" || {
  echo "GitHub token'ı olmadan /guncelle çalışmaz. Kurulumu bununla tamamlayın:" >&2
  echo "  sudo bash $CURRENT/deploy/configure-github-token.sh" >&2
}

# ---- Servisi doğrula ve başlat --------------------------------------------
echo "Servis yapılandırması doğrulanıyor..."
systemctl enable rlstg-update.path >/dev/null 2>&1 || true
systemctl start rlstg-update.path || true
systemctl reset-failed rlstg-bot.service >/dev/null 2>&1 || true
if ! systemctl enable --now rlstg-bot.service; then
  echo "rlstg-bot.service başlamadı; journalctl -u rlstg-bot denetleyin." >&2
  exit 1
fi
if ! systemctl is-active --quiet rlstg-bot.service; then
  echo "rlstg-bot.service Telegram-ready olmadı; journalctl -u rlstg-bot denetleyin." >&2
  exit 1
fi

# ---- Mevcut host'u doğrulanmış main'e yakınsama ---------------------------
if [[ "$pending_release" == true ]]; then
  if [[ "$MODE" == converge ]]; then
    echo "Etkin release ($(basename "$(readlink -f "$CURRENT")")) doğrulanmış main'e ($SOURCE_REV) geçiriliyor..."
    bash "$RELEASE_DIR/deploy/update.sh"
  else
    echo
    echo "NOT: etkin release doğrulanmış main değil ($SOURCE_REV)."
    echo "     Birimler ve kurtarıcı $SOURCE_REV'ten kuruldu; ÇALIŞAN kod değişmedi."
    echo "     Geçişi güvenli güncelleyici ile yapın:"
    echo "       sudo bash $RELEASE_DIR/deploy/update.sh"
    echo "     (veya: sudo bash $RELEASE_DIR/deploy/install.sh --converge)"
  fi
fi

echo
echo "KURULUM TAMAM."
echo "Release: $(readlink -f "$CURRENT")"
echo "Durum:   systemctl status rlstg-bot --no-pager"
echo "Loglar:  journalctl -u rlstg-bot -f"
echo "Güncelleme: Telegram /guncelle veya sudo bash $CURRENT/deploy/update.sh (SSH)"
echo "Veri:    $DATA_DIR (kalıcı) — release değişiminden etkilenmez"
