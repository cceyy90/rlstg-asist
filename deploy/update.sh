#!/usr/bin/env bash
# rlstg-asist kök güncelleyici (systemd oneshot; .path birimi ile tetiklenir).
#
# Telegram /guncelle akışı:
#   bot doğrulanmış istek dosyası yazar -> rlstg-update.path -> bu betik (root)
#   1. Ortak bakım kilidi (güncelleme/yeniden başlatma aynı anda çalışmaz).
#   2. Yarım kalmış önceki işlem varsa açılış kurtarıcısı ile toparlanır.
#   3. origin/main (yalnızca güvenilir HTTPS GitHub remote + main dalı) çekilir.
#   4. Yeni sürüm AYRI release dizininde hazırlanır; bağımlılıklar kendi venv'ine
#      kurulur; derleme + import + Telegram getMe ön kontrolü yapılır.
#   5. Root açılış kurtarıcısı yeni release'ten yenilenir (atomik kopya).
#   6. current symlink atomik olarak yeni release'e çevrilir; servis başlatılır.
#   7. Servis systemd READY=1 bildirene kadar beklenir; olmazsa OTOMATİK ROLLBACK.
#   8. Sonuç status.json'a yazılır; bot Telegram'a bildirir.
#
# Kalıcı veriler (data/, .env, iş kuyruğu) release ağacının DIŞINDADIR:
#   /var/lib/rlstg/data  (data/ + data/pending)
#   /etc/rlstg.env       (.env)
# Hiçbir adım bu yolları yazmaz, taşımaz veya silmez.
#
# Kullanım:  bash deploy/update.sh [--telegram]
#   --telegram : istek dosyasındaki request_id ile sonuç bildirimi yazılır.
set -euo pipefail
unset GH_READ_TOKEN GIT_TRACE GIT_TRACE_PACKET GIT_TRACE_CURL GIT_CURL_VERBOSE \
      GIT_TRACE2 GIT_TRACE2_EVENT GIT_TRACE2_PERF GIT_TRACE_SETUP GIT_TRACE_SHALLOW 2>/dev/null || true

APP_DIR=${RLSTG_APP_DIR:-/opt/rlstg-asist}
STATE_DIR=${RLSTG_UPDATE_STATE_DIR:-/var/lib/rlstg/update}
DATA_DIR=${RLSTG_DATA_DIR:-/var/lib/rlstg/data}
ENV_FILE=${RLSTG_ENV_FILE:-/etc/rlstg.env}
TOKEN_FILE=${RLSTG_GITHUB_SECRET_FILE:-/etc/rlstg.github.env}
SERVICE=${RLSTG_SERVICE:-rlstg-bot.service}
SERVICE_USER=${RLSTG_SERVICE_USER:-rlstg}
SERVICE_GROUP=${RLSTG_SERVICE_GROUP:-$SERVICE_USER}
REPO_URL=${RLSTG_REPO_URL:-https://github.com/cceyy90/rlstg-asist.git}
RELEASES="$APP_DIR/releases"
CURRENT="$APP_DIR/current"
REQUEST="$STATE_DIR/bot/request.json"
PROCESSING="$STATE_DIR/request.processing.json"
TRANSACTION_FILE="$STATE_DIR/transaction.json"
CHECKPOINT_REQUEST="$STATE_DIR/checkpoint-request.json"
CHECKPOINT_RESULT="$STATE_DIR/bot/checkpoint-result.json"
STATUS_FILE="$STATE_DIR/bot/status.json"
LOCK_FILE=${RLSTG_UPDATE_LOCK_FILE:-/run/lock/rlstg/update.lock}
HELPER=${RLSTG_KURTARICI:-/usr/local/libexec/rlstg/surum_kurtarma.py}
DIAGNOSTIC_DIR=${RLSTG_DIAGNOSTIC_DIR:-/var/log/rlstg-update}
CHECKPOINT_WAIT_SECONDS=${RLSTG_CHECKPOINT_WAIT_SECONDS:-300}
[[ "$CHECKPOINT_WAIT_SECONDS" =~ ^[0-9]+$ ]] || exit 1
(( CHECKPOINT_WAIT_SECONDS <= 300 )) || CHECKPOINT_WAIT_SECONDS=300
# Drain isteğinin geçerlilik süresi: bağımlılık kurulumu + ön kontrol bu
# bütçeyi aşarsa istek bayatlar ve güncelleme güvenli biçimde iptal edilir.
CHECKPOINT_LEASE_SECONDS=${RLSTG_CHECKPOINT_LEASE_SECONDS:-3600}

MODE=${1:-manual}
if [[ "$MODE" != manual && "$MODE" != --telegram ]]; then
  echo "Kullanım: bash $APP_DIR/current/deploy/update.sh [--telegram]" >&2
  exit 2
fi
telegram=false
[[ "$MODE" == --telegram ]] && telegram=true

if [[ ! -d "$APP_DIR/.git" || ! -s "$ENV_FILE" ]]; then
  echo "Güncelleme önkoşulları eksik (Git checkout veya $ENV_FILE)." >&2
  exit 1
fi
if [[ ! -L "$CURRENT" || ! -d "$RELEASES" ]]; then
  echo "Release düzeni kurulu değil; önce deploy/install.sh çalıştırın." >&2
  exit 1
fi

# ---- Ortam ve yardımcılar --------------------------------------------------
export PYTHONDONTWRITEBYTECODE=1
# Root olamayan test koşumlarında python3/venv sarmalanabilir; üretimde
# /usr/bin/python3 kullanılır (systemd-run kullanıcı değiştirirken root gerekir).
PYTHON3=${RLSTG_PYTHON:-/usr/bin/python3}
request_id=""
ACTIVE_REQUEST=""
old_rev=""
new_rev=""
new_target=""
stage=""
switched=0
service_stopped=0
candidate_created=0

remove_active_request() {
  [[ -z "$ACTIVE_REQUEST" ]] || rm -f -- "$ACTIVE_REQUEST"
}

remove_checkpoint_files() {
  rm -f -- "$CHECKPOINT_REQUEST" "$CHECKPOINT_RESULT"
}

write_status() {
  local status=$1 message=$2 old=$3 new=$4
  # Durum yazıcısı bakım kilidini DEVRALMAZ.
  "$PYTHON3" "$WRITER" "$status" --request-id "$request_id" \
    --old-rev "$old" --new-rev "$new" --message "$message" 9>&-
}

# ---- Yarım kalmış işlemi toparla -------------------------------------------
# Root açılış kurtarıcısı Git ağacından bağımsızdır; değişmiş sürümüyle
# güncellenmesi bilinçli olarak kurulum (install.sh) işidir.
# Açılış kurtarması kilitten ÖNCE çalışır; kendi bakım kilidini bekleyerek alır.
if [[ -f "$HELPER" ]]; then
  # Kilit FD'si (9) bu süreçte henüz açılmadı; yine de çocuğa sızmasın.
  if ! "$PYTHON3" "$HELPER" 9>&-; then
    echo "Yarım kalmış güncelleme güvenli biçimde toparlanamadı; yeni işlem başlatılmadı." >&2
    if [[ "$telegram" == true && -s "$REQUEST" ]]; then
      request_id=$("$PYTHON3" - "$REQUEST" <<'PY' 2>/dev/null || true
import json, os, re, stat, sys
try:
    fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            raise ValueError
        data = json.loads(handle.read(65537))
    rid = str(data.get("request_id", ""))
    print(rid if re.fullmatch(r"[0-9a-f]{32}", rid) else "")
except Exception:
    print("")
PY
)
    fi
    exit 1
  fi
else
  echo "UYARI: $HELPER kurulu değil; açılış kurtarması olmadan devam ediliyor." >&2
fi

# ---- İstek (yalnızca --telegram) -------------------------------------------
if [[ "$telegram" == true ]]; then
  if [[ -s "$REQUEST" && ! -e "$PROCESSING" ]]; then
    ACTIVE_REQUEST="$REQUEST"
  elif [[ ! -e "$REQUEST" && -s "$PROCESSING" ]]; then
    # Yeniden başlatma sonrası yarım kalan Telegram isteğini kurtar.
    ACTIVE_REQUEST="$PROCESSING"
  else
    echo "Benzersiz bir Telegram isteği yok; belirsiz kurtarma reddedildi." >&2
    exit 1
  fi
  readarray -t request_fields < <("$PYTHON3" - "$ACTIVE_REQUEST" <<'PY'
import json, os, re, stat, sys
try:
    fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            raise ValueError
        data = json.loads(handle.read(65537))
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
    echo "Kuyruktaki Telegram güncelleme isteği geçersiz." >&2
    exit 1
  fi
  request_id=${request_fields[0]}
  if "$PYTHON3" - "$STATUS_FILE" "$request_id" <<'PY'
import json, sys
try:
    status = json.load(open(sys.argv[1], encoding="utf-8"))
    raise SystemExit(0 if status.get("request_id") == sys.argv[2]
                     and status.get("status") in {"succeeded", "failed"} else 1)
except (OSError, ValueError, TypeError):
    raise SystemExit(1)
PY
  then
    if [[ ! -e "$TRANSACTION_FILE" ]]; then
      remove_active_request
      echo "Tamamlanmış Telegram isteğinin temizliği yapıldı."
      exit 0
    fi
  fi
fi

# ---- Kilit -----------------------------------------------------------------
mkdir -p "$STATE_DIR" 2>/dev/null || true
if [[ ! -f "$LOCK_FILE" ]]; then
  echo "Ortak bakım kilidi yok: $LOCK_FILE (install.sh kurulumu gerekli)." >&2
  if [[ -n "$ACTIVE_REQUEST" ]]; then
    # Durum yazıcısı kilit almaz (açılış kurtarıcısı zaten yukarıda başarısız oldu).
    WRITER="$APP_DIR/current/updateflow.py"
    write_status failed "Bakım kilidi kurulu değil; güncelleme yapılmadı." "" "" || true
    remove_active_request
  fi
  exit 1
fi
# Kilit FD'si (9) NORMALDE alt süreçlere miras KALMAZ (9>&-): aksi halde
# systemd-run, Python veya Git çocukları kilidi tutar. DİKKAT: bu betik birden
# çok kez (root + sudo/env katmanı) çalıştırılabilir; anahtar OPEN-FILE-
# DESCRIPTION'dır. Miras alınmışsa aynı OFD kullanılır (yeniden flock
# çağrılmaz: aynı OFD'de flock yeniden kilit kurmaz, fakat çakışmaz da).
inherited_lock="${RLSTG_ISLEM_KILIT_FD:-}"
if [[ "$inherited_lock" =~ ^[3-9][0-9]*$ ]] && [[ -e "/proc/$$/fd/$inherited_lock" ]]; then
  # Devredilen kilit: aynı OFD'yi FD 9'a taşı (yeniden flock YOK).
  [[ "$inherited_lock" == 9 ]] || exec 9>&"$inherited_lock"
else
  exec 9>>"$LOCK_FILE"
  if ! flock -w 1800 9; then
    echo "Başka bir dağıtım sürüyor; kilit zaman aşımına uğradı." >&2
    if [[ -n "$ACTIVE_REQUEST" ]]; then
      WRITER="$APP_DIR/current/updateflow.py"
      write_status failed "Başka bir bakım işlemi kilidi tutuyor; güncelleme yapılmadı." "" "" || true
      remove_active_request
    fi
    exit 1
  fi
fi
# İsteği işleme al (kilit altında): atomik yeniden adlandırma, çift işleme yok.
if [[ -n "$ACTIVE_REQUEST" ]]; then
  mv -f -- "$ACTIVE_REQUEST" "$PROCESSING"
  ACTIVE_REQUEST="$PROCESSING"
  WRITER="$APP_DIR/current/updateflow.py"
  write_status running "Güncelleme başladı; etkin sürüm korunuyor." "" "" || true
fi
# Kilit alındı: önceki çalışmadan kalan staging dizinleri bayattır.
find "$RELEASES" -mindepth 1 -maxdepth 1 -type d -name '.stage-*' -exec rm -rf -- {} + 2>/dev/null || true

# ---- Git deposu doğrulaması ------------------------------------------------
remote=$(git -C "$APP_DIR" remote get-url origin 2>/dev/null || true)
if [[ "$remote" != "$REPO_URL" && "$remote" != "${REPO_URL%.git}" ]]; then
  echo "Güncelleme reddedildi: origin güvenilir HTTPS depo adresi değil." >&2
  [[ -z "$request_id" ]] || { WRITER="$APP_DIR/current/updateflow.py"; write_status failed "origin güvenilir GitHub HTTPS adresi değil; etkin sürüm değişmedi." "" "" || true; remove_active_request; }
  exit 1
fi
# Yalnızca İZLENEN dosyalar denetlenir: release ağacı/current symlink/state
# gibi runtime çıktıları (ve yeni dosyalar) güncellemeyi engellemez.
if [[ -n "$(git -C "$APP_DIR" status --porcelain --untracked-files=no)" ]]; then
  echo "Güncelleme reddedildi: $APP_DIR içinde yerel değişiklikler var." >&2
  [[ -z "$request_id" ]] || { WRITER="$APP_DIR/current/updateflow.py"; write_status failed "Sunucuda yerel kod değişikliği var; temiz olmayan ağaç güncellenmedi." "" "" || true; remove_active_request; }
  exit 1
fi

old_target=$(readlink -f "$CURRENT")
old_rev=$(basename "$old_target")
if [[ ! "$old_rev" =~ ^[0-9a-f]{40}$ || "$old_target" != "$RELEASES"/* ]]; then
  echo "Etkin release yolu beklenen düzende değil." >&2
  [[ -z "$request_id" ]] || { WRITER="$APP_DIR/current/updateflow.py"; write_status failed "Etkin release düzeni tanınmadı; güncelleme yapılmadı." "" "" || true; remove_active_request; }
  exit 1
fi

# ---- Rollback / kesinti yolları --------------------------------------------
rollback_and_fail() {
  local message=$1
  local rollback_ok=true
  remove_checkpoint_files
  if (( switched )); then
    echo "Aday sürüm hazır olamadı; önceki release ($old_rev) geri seçiliyor." >&2
    local restore_link="$APP_DIR/.current.rollback.$$"
    ln -s "$old_target" "$restore_link"
    mv -Tf -- "$restore_link" "$CURRENT"
    systemctl reset-failed "$SERVICE" >/dev/null 2>&1 || true
    if ! systemctl restart "$SERVICE"; then
      rollback_ok=false
      message="$message Önceki release seçildi ancak servisi başlatılamadı; journalctl -u $SERVICE denetleyin."
    else
      service_stopped=0
    fi
    switched=0
  elif (( service_stopped )); then
    systemctl reset-failed "$SERVICE" >/dev/null 2>&1 || true
    if ! systemctl start "$SERVICE"; then
      rollback_ok=false
      message="$message Önceki release seçili kaldı ancak servis başlatılamadı; journalctl -u $SERVICE denetleyin."
    else
      service_stopped=0
    fi
  fi
  if [[ -n "$request_id" ]]; then
    WRITER="${new_target:-$old_target}/updateflow.py"
    [[ -f "$WRITER" ]] || WRITER="$old_target/updateflow.py"
    write_status failed "$message" "$old_rev" "${new_rev}" || true
  fi
  # Açılış kurtarıcısı (etkin sürümün kopyası) devredilen kilit FD'siyle
  # çalışır: aynı kilit yeniden alınmaz, kendini kilitleme olmaz.
  if [[ -f "$HELPER" ]]; then
    if ! RLSTG_ISLEM_KILIT_FD=9 RLSTG_KURTARMA_LEASE=0 "$PYTHON3" "$HELPER" 9>&9; then
      echo "UYARI: rollback sonrası açılış kurtarıcısı journal'ı kapatamadı." >&2
    fi
  else
    rm -f -- "$TRANSACTION_FILE"
  fi
  if (( candidate_created )) && [[ -n "$new_target" && "$new_target" == "$RELEASES"/* && "$new_target" != "$old_target" ]]; then
    rm -rf -- "$new_target"
    candidate_created=0
  fi
  remove_active_request
  echo "$message" >&2
  [[ "$rollback_ok" == true ]] || systemctl --no-pager --full status "$SERVICE" || true
  trap - EXIT
  exit 1
}

restore_service_if_interrupted() {
  local exit_code=$? recovery_error="" recovery_restored=0
  trap - EXIT
  # Journal KORUNUR: güncelleme bu süreç içinde toparlanamazsa açılış kurtarıcısı
  # (surum_kurtarma.py, current hedefine göre) ya da bir sonraki güncelleme
  # birleşik kilit altında toparlar. Yarım kalan iş sessizce silinmez.
  remove_checkpoint_files
  txn_old=""
  if [[ -s "$TRANSACTION_FILE" ]]; then
    txn_old=$("$PYTHON3" - "$TRANSACTION_FILE" <<'PY' 2>/dev/null || true
import json, sys
try:
    print(json.load(open(sys.argv[1], encoding="utf-8")).get("old_target", ""))
except Exception:
    print("")
PY
)
  fi
  if (( service_stopped )); then
    if (( switched )) && [[ -n "$txn_old" ]]; then
      local restore_link="$APP_DIR/.current.exit-recovery.$$"
      if ln -s "$txn_old" "$restore_link" && mv -Tf -- "$restore_link" "$CURRENT"; then
        systemctl reset-failed "$SERVICE" >/dev/null 2>&1 || true
        if ! systemctl restart "$SERVICE"; then
          recovery_error="Eski release seçildi, ancak servis yeniden başlatılamadı; journalctl denetleyin."
        else
          recovery_restored=1
        fi
      else
        recovery_error="Kesinti sonrası eski release seçilemedi; current ve journalctl denetleyin."
      fi
    elif ! systemctl is-active --quiet "$SERVICE"; then
      systemctl reset-failed "$SERVICE" >/dev/null 2>&1 || true
      if ! systemctl start "$SERVICE"; then
        recovery_error="Önceki release servisi yeniden başlatılamadı; journalctl denetleyin."
      else
        recovery_restored=1
      fi
    fi
  fi
  if (( recovery_restored )) && [[ -n "$request_id" ]]; then
    WRITER="${new_target:-$old_target}/updateflow.py"
    [[ -f "$WRITER" ]] || WRITER="$old_target/updateflow.py"
    write_status failed "Güncelleme kesintiye uğradı; önceki release geri seçildi ve servis yeniden başlatıldı." "$old_rev" "$new_rev" || true
  elif [[ -n "$recovery_error" ]]; then
    echo "$recovery_error" >&2
    if [[ -n "$request_id" ]]; then
      WRITER="${new_target:-$old_target}/updateflow.py"
      [[ -f "$WRITER" ]] || WRITER="$old_target/updateflow.py"
      write_status failed "$recovery_error" "$old_rev" "$new_rev" || true
    fi
    (( exit_code != 0 )) || exit_code=1
  fi
  (( exit_code != 0 )) || exit_code=1
  exit "$exit_code"
}
trap restore_service_if_interrupted EXIT

# ---- GitHub erişimi (yalnızca HTTPS + main) --------------------------------
if [[ ! -s "$TOKEN_FILE" || -L "$TOKEN_FILE" || $(stat -c '%u:%g:%a' "$TOKEN_FILE" 2>/dev/null || true) != "0:0:600" ]]; then
  rollback_and_fail "GitHub token dosyası eksik veya güvensiz izinlerde; etkin sürüm değişmedi."
fi
# shellcheck disable=SC1090
source "$TOKEN_FILE"
if [[ -z "${GH_READ_TOKEN:-}" ]]; then
  rollback_and_fail "GitHub erişim token'ı boş; root token dosyasını yenileyin."
fi
if ! GH_READ_TOKEN="$GH_READ_TOKEN" GIT_ASKPASS="$APP_DIR/current/deploy/git-askpass.sh" \
  GIT_TERMINAL_PROMPT=0 git -C "$APP_DIR" -c credential.helper= fetch --prune origin main \
  9>&- >/dev/null 2>/dev/null; then
  unset GH_READ_TOKEN
  rollback_and_fail "GitHub erişimi başarısız (token süresi, salt-okunur repo yetkisi veya ağ). Etkin sürüm değişmedi."
fi
unset GH_READ_TOKEN
new_rev=$(git -C "$APP_DIR" rev-parse refs/remotes/origin/main)
if [[ ! "$new_rev" =~ ^[0-9a-f]{40}$ ]]; then
  rollback_and_fail "origin/main commit'i doğrulanamadı; etkin sürüm korunuyor."
fi
if [[ "$new_rev" == "$old_rev" ]]; then
  if [[ -n "$request_id" ]]; then
    write_status succeeded "Zaten GitHub main'in güncel sürümünde; değişiklik uygulanmadı." "$old_rev" "$old_rev" || true
    remove_active_request
  fi
  echo "Zaten güncel ($new_rev)."
  trap - EXIT
  exit 0
fi

# ---- Aday release hazırlama ------------------------------------------------
new_target="$RELEASES/$new_rev"
stage="$RELEASES/.stage-$new_rev-$$"
reuse_candidate=false
if [[ -e "$new_target" ]]; then
  # Yeniden kullanım YALNIZCA hazırlama tamamlandıysa (.stage-hazir damgası).
  # Yarım kalmış staging (ör. bağımlılık kurulumu kesildi) asla kullanılmaz;
  # aksi hâlde eksik ortam sağlık kontrolünden geçmiş gibi görünebilir.
  if [[ -d "$new_target" && ! -L "$new_target" \
        && -f "$new_target/.stage-hazir" \
        && -x "$new_target/.venv/bin/python" \
        && -f "$new_target/telegram/vds_bot.py" \
        && -f "$new_target/deploy/update.sh" \
        && -f "$new_target/updateflow.py" ]]; then
    stage="$new_target"
    reuse_candidate=true
    candidate_created=1
  else
    rm -rf -- "$new_target"
  fi
fi
if [[ "$reuse_candidate" != true ]]; then
  # NOT: Bu blok `if ! ( ... )` içinde çalıştığı için bash errexit'i burada
  # devre dışıdır; her adımın hatası AÇIKÇA denetlenir.
  if ! ( exec 9>&-
    umask 022
    mkdir -m 0755 "$stage" || exit 1
    git -C "$APP_DIR" archive "$new_rev" | tar -x -C "$stage" || exit 1
    "$PYTHON3" -m venv "$stage/.venv" || exit 1
    # Bağımlılıklar YENİ sürümün KENDİ ortamına kurulur. RLSTG_PIP_CMD yalnız
    # testlerde pip'i ağa çıkmayan bir sarmalayıcıya yönlendirmek içindir.
    pip_komut=("$stage/.venv/bin/python" -m pip)
    if [[ -n "${RLSTG_PIP_CMD:-}" ]]; then read -r -a pip_komut <<<"$RLSTG_PIP_CMD"; fi
    "${pip_komut[@]}" install --disable-pip-version-check --upgrade pip >/dev/null || exit 1
    "${pip_komut[@]}" install --disable-pip-version-check --no-cache-dir \
      -r "$stage/requirements.txt" >/dev/null || exit 1
    "${pip_komut[@]}" check >/dev/null || exit 1
    # Damga yalnız bağımlılıklar tam kurulduysa yazılır (kesinti güvenliği).
    : >"$stage/.stage-hazir" || exit 1
  ); then
    rollback_and_fail "Yeni kod release veya Python ortamı oluşturulamadı (bağımlılık kurulumu dahil); etkin sürüm korunuyor."
  fi
fi
# KALICI VERİ AYRIMI: release ağacındaki data/ dizini hiç kullanılmaz; kalıcı
# veri (/var/lib/rlstg/data: indirilen videolar, kuyruk, pipeline sonuçları)
# release dışında yaşar. Symlink atomik hazırlanır ve ezilmez.
if ! ( # Alt kabukta errexit devre dışı: her adım açıkça denetlenir.
  umask 022
  install -d -m 0755 -o "$SERVICE_USER" -g "$SERVICE_GROUP" \
    "$DATA_DIR" "$DATA_DIR/pending" || exit 1
  if [[ -L "$stage/data" ]]; then
    [[ "$(readlink "$stage/data")" == "$DATA_DIR" ]] || exit 1
  else
    rm -rf -- "$stage/data" || exit 1
    ln -s "$DATA_DIR" "$stage/data" || exit 1
  fi
); then
  rollback_and_fail "Kalıcı veri dizini hazırlanamadı; etkin sürüm korunuyor."
fi
if ! chown -R root:root "$stage"; then
  rollback_and_fail "Aday release sahipliği ayarlanamadı; etkin sürüm korunuyor."
fi
# Servis kullanıcısı ağacı okuyup çalıştırabilmeli (gerçek kullanıcı ile kanıt).
if ! runuser -u "$SERVICE_USER" -- test -x "$stage/.venv/bin/python" \
  || ! runuser -u "$SERVICE_USER" -- test -r "$stage/telegram/vds_bot.py"; then
  rollback_and_fail "Aday release $SERVICE_USER tarafından okunamıyor/çalıştırılamıyor; etkin sürüm korunuyor."
fi

# ---- Ön kontrol (derleme + import + Telegram getMe) ------------------------
# Tanı kuyruğu yalnızca root'a aittir; bot kullanıcısı okuyamaz.
if [[ -L "$DIAGNOSTIC_DIR" || ( -e "$DIAGNOSTIC_DIR" && ! -d "$DIAGNOSTIC_DIR" ) ]]; then
  rollback_and_fail "Tanı dizini güvenli değil ($DIAGNOSTIC_DIR); etkin sürüm korunuyor."
fi
if ! "$stage/.venv/bin/python" - "$stage" "$DIAGNOSTIC_DIR" <<'PY'
import importlib.util
import os
import sys
target, directory = sys.argv[1], sys.argv[2]
spec = importlib.util.spec_from_file_location(
    "updateflow_candidate", os.path.join(target, "updateflow.py"))
if spec is None or spec.loader is None:
    raise SystemExit("updateflow.py yüklenemedi")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
module.ensure_writable_preflight_diagnostic_dir(directory)
PY
then
  rollback_and_fail "Root tanı dizini güvenli biçimde hazırlanamadı; etkin sürüm korunuyor."
fi
find "$DIAGNOSTIC_DIR" -maxdepth 1 -type f -uid 0 -perm 600 \
  \( -name 'update-preflight-failure-*.log' -mtime +14 -o -name '.update-preflight.*' -mtime +14 \) -delete 2>/dev/null || true

preflight_log=$(mktemp "$DIAGNOSTIC_DIR/.update-preflight.XXXXXX")
chmod 0600 "$preflight_log"
preflight_failed=0
# systemd-run ile servis kullanıcısı olarak: gerçek izinler, tek kullanımlık kapsam.
if systemd-run --quiet --wait --pipe --collect 9>&- \
  --property=Type=oneshot \
  --property=User="$SERVICE_USER" \
  --property=Group="$SERVICE_GROUP" \
  --property=WorkingDirectory="$stage" \
  --property=EnvironmentFile="$ENV_FILE" \
  --property=Environment=PYTHONDONTWRITEBYTECODE=1 \
  --property=Environment=RLSTG_DATA_DIR="$DATA_DIR" \
  --property=Environment=RLSTG_UPDATE_STATE_DIR="$STATE_DIR" \
  --property=Environment=RLSTG_ENV_FILE="$ENV_FILE" \
  "$stage/.venv/bin/python" -m compileall -q core telegram >/dev/null 2>&1 \
  && systemd-run --quiet --wait --pipe --collect 9>&- \
  --property=Type=oneshot \
  --property=User="$SERVICE_USER" \
  --property=Group="$SERVICE_GROUP" \
  --property=WorkingDirectory="$stage" \
  --property=EnvironmentFile="$ENV_FILE" \
  --property=Environment=PYTHONDONTWRITEBYTECODE=1 \
  --property=Environment=RLSTG_DATA_DIR="$DATA_DIR" \
  --property=Environment=RLSTG_UPDATE_STATE_DIR="$STATE_DIR" \
  --property=Environment=RLSTG_ENV_FILE="$ENV_FILE" \
  "$stage/.venv/bin/python" -m telegram.saglik --check >"$preflight_log" 2>&1; then
  rm -f -- "$preflight_log"
else
  preflight_exit=$?
  preflight_failed=1
fi
if (( preflight_failed )); then
  diagnostic_log=$preflight_log
  if retained=$("$stage/.venv/bin/python" - "$preflight_log" "$DIAGNOSTIC_DIR" "$new_rev" "$stage" 2>/dev/null <<'PY'
import importlib.util
import os
import sys
target = sys.argv[4]
spec = importlib.util.spec_from_file_location(
    "updateflow_candidate", os.path.join(target, "updateflow.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print(module.retain_preflight_log(sys.argv[1], sys.argv[2], sys.argv[3]))
PY
  ); then
    diagnostic_log=$retained
  fi
  preflight_details=$("$stage/.venv/bin/python" - "$diagnostic_log" "$stage" "${preflight_exit:-1}" <<'PY' 2>/dev/null
import importlib.util
import os
import sys
from pathlib import Path
target = sys.argv[2]
spec = importlib.util.spec_from_file_location(
    "updateflow_candidate", os.path.join(target, "updateflow.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
try:
    output = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
except OSError:
    output = ""
print(module.preflight_failure_details(output, diagnostic_path=sys.argv[1],
                                       exit_code=int(sys.argv[3])))
PY
  ) || preflight_details="Ön kontrol beklenmeyen hatayla durdu; ayrıntı: $diagnostic_log"
  rollback_and_fail $'Yeni sürüm ön kontrolü başarısız oldu; etkin sürüm korunuyor.\n'"$preflight_details"
fi

if [[ "$reuse_candidate" != true ]]; then
  mv -- "$stage" "$new_target"
fi
stage=""
candidate_created=1

# ---- Root açılış kurtarıcısını yenile --------------------------------------
if ! install -o root -g root -m 0644 "$new_target/deploy/surum_kurtarma.py" "$HELPER.tmp.$$" \
  || ! mv -f -- "$HELPER.tmp.$$" "$HELPER"; then
  rm -f -- "$HELPER.tmp.$$" 2>/dev/null || true
  rollback_and_fail "Açılış kurtarıcısı yenilenemedi; etkin sürüm korunuyor."
fi

# ---- İşlem journal'ı (güç kesintisi kurtarması) ----------------------------
if ! "$PYTHON3" - "$TRANSACTION_FILE" "$request_id" "$old_target" "$new_target" "$new_rev" "$new_target" <<'PY'
import importlib.util
import os
import sys
from pathlib import Path
target = sys.argv[6]
spec = importlib.util.spec_from_file_location(
    "updateflow_candidate", os.path.join(target, "updateflow.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
request_id = sys.argv[2] or "0" * 32
module._atomic_json(Path(sys.argv[1]), {
    "request_id": request_id,
    "old_target": sys.argv[3],
    "new_target": sys.argv[4],
    "new_rev": sys.argv[5],
})
PY
then
  rollback_and_fail "Güncelleme recovery journal'ı güvenli yazılamadı; etkin sürüm korunuyor."
fi

# ---- Güvenli drain: bot boşta mı? ------------------------------------------
# Bot yeni sürüm hazırlanırken ÇALIŞMAYA devam etti. Servisi durdurmadan önce
# checkpoint isteği yazılır; bot yalnızca hiçbir video işi yokken onaylar.
# İstek kimliği (nonce) tek seferliktir; Telegram isteği yoksa da üretilir.
checkpoint_id="$request_id"
[[ -n "$checkpoint_id" ]] || checkpoint_id=$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')
if ! systemctl is-active --quiet "$SERVICE"; then
  rollback_and_fail "Eski servis aktif değil; checkpoint doğrulanmadan release geçişi yapılmadı."
fi
if ! "$PYTHON3" - "$CHECKPOINT_REQUEST" "${checkpoint_id:-$request_id}" "$CHECKPOINT_LEASE_SECONDS" <<'PY'
import json, os, re, secrets, sys, tempfile, time
from pathlib import Path
path = Path(sys.argv[1])
path.parent.mkdir(parents=True, exist_ok=True)
request_id = sys.argv[2] if re.fullmatch(r"[0-9a-f]{32}", sys.argv[2] or "") else secrets.token_hex(16)
fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"request_id": request_id,
                   "expires_at": time.time() + int(sys.argv[3])}, handle)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(name, 0o640)
    try:
        import grp
        os.chown(name, 0, grp.getgrnam(
            os.environ.get("RLSTG_SERVICE_GROUP")
            or os.environ.get("RLSTG_SERVICE_USER", "rlstg")).gr_gid)
    except (KeyError, OSError):
        pass
    os.replace(name, path)
finally:
    try:
        os.unlink(name)
    except FileNotFoundError:
        pass
PY
then
  rollback_and_fail "Drain checkpoint isteği güvenli yazılamadı; eski release çalışır durumda bırakıldı."
fi
checkpoint_id=$("$PYTHON3" - "$CHECKPOINT_REQUEST" <<'PY' 2>/dev/null || true
import json, sys
try:
    print(json.load(open(sys.argv[1], encoding="utf-8")).get("request_id", ""))
except Exception:
    print("")
PY
)
checkpoint_status=$("$PYTHON3" - "$stage" "$CHECKPOINT_RESULT" "$checkpoint_id" "$CHECKPOINT_WAIT_SECONDS" <<'PYWAIT'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import updateflow
updateflow.CHECKPOINT_RESULT_FILE = Path(sys.argv[2])
print(updateflow.wait_checkpoint_result(sys.argv[3], int(sys.argv[4])))
PYWAIT
)
if [[ "$checkpoint_status" == failed ]]; then
  rollback_and_fail "Bot güvenli drain'i reddetti (aktif video işi sürüyor); güncelleme iptal edildi, release değişmedi."
elif [[ "$checkpoint_status" != succeeded ]]; then
  rollback_and_fail "Drain checkpoint yanıtı ${CHECKPOINT_WAIT_SECONDS} sn içinde alınamadı; güncelleme iptal edildi, release değişmedi."
fi

# Checkpoint onaylandı: bot yeni iş almıyor; şimdi kontrollü durdur.
service_stopped=1
if ! systemctl stop "$SERVICE" || systemctl is-active --quiet "$SERVICE"; then
  rollback_and_fail "Drain onayı alındı ancak eski servis kontrollü biçimde durmadı; eski release korunuyor."
fi
remove_checkpoint_files

# ---- Atomik geçiş ve readiness ---------------------------------------------
next_link="$APP_DIR/.current.next.$$"
ln -s "$new_target" "$next_link"
# Sinyal mv'den hemen sonra gelirse EXIT işleyicisi doğru rollback yapabilsin.
switched=1
mv -Tf -- "$next_link" "$CURRENT"
if ! systemctl start "$SERVICE"; then
  rollback_and_fail "Yeni sürüm başlatılamadı; eski sürüme dönülüyor."
fi
if ! systemctl is-active --quiet "$SERVICE"; then
  rollback_and_fail "Yeni sürüm systemd hazır (READY=1) bildirmedi; eski sürüme dönülüyor."
fi
# restart 8. senaryo: yeniden başlatma hatası ayrıca raporlanır.
switched=0
service_stopped=0
rm -f -- "$TRANSACTION_FILE"
if [[ -n "$request_id" ]]; then
  if ! write_status succeeded "Güncelleme tamamlandı; yeni sürüm hazır (systemd READY=1) ve Telegram bağlantısı doğrulandı." "$old_rev" "$new_rev"; then
    echo "Başarılı güncelleme Telegram durum kaydı yazılamadı." >&2
  fi
fi
remove_active_request
echo "Güncellendi: $old_rev -> $new_rev (systemd READY=1)."
"$PYTHON3" "$new_target/deploy/prune-releases.py" "$RELEASES" "$CURRENT" "$old_target" "$TRANSACTION_FILE" \
  || echo "Release temizliği başarısız oldu; güncelleme yine de başarılı." >&2
systemctl --no-pager --full status "$SERVICE" || true
trap - EXIT
exit 0
