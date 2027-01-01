"""Kurtarılabilir final video artefakt deposu (P1-4).

Sorun: AUTO üretimi final videoyu geçici iş klasörüne yazıyordu. Telegram
teslimatı kesin reddedilse ya da sonucu belirsiz kalsa bile parent worker
``finally`` bloğunda bu klasörü siliyordu; kurtarılabilecek üretim çıktısı
kayboluyordu.

Çözüm: final video, Telegram'a gönderim DENENMEDEN hemen önce bu depoya
alınır. Aynı dosya sisteminde ``os.link`` ile (kopyalama maliyeti ve ek disk
kullanımı yok), değilse fsync'li kopya + SHA-256 doğrulamasıyla. Kayıt, görev
kimliği (AUTO task) ile birlikte atomik bir manifest olarak tutulur; teslimat
defteri (``DeliveryLedger.recoverable_artifacts``) aynı ilişkiyi ikinci kez
saklar, böylece bot yeniden başlasa da dosya↔görev ilişkisi kaybolmaz.

Politika (saklama / temizlik):
  * Teslimat BAŞARILI olduğunda kayıt hemen bırakılır (``release``): mevcut
    güvenli temizlik davranışı korunur, kurtarılabilir kopya birikmez.
  * Kesin başarısızlıkta ya da belirsiz sonuçta dosya KORUNUR; otomatik tekrar
    gönderim YAPILMAZ (çift gönderim riski). Belirsiz kayıt operatör kararıyla
    ele alınır.
  * Saklama süresi varsayılan 14 gündür (``RLSTG_FINAL_ARTEFAKT_SAKLAMA_GUN``).
    Temizlik yalnızca saklama süresi DOLMUŞ kayıtları siler; disk temizliği
    taze kurtarılabilir final videoyu hiçbir koşulda silmez.
  * Her görev kendi klasöründe tutulur; bir görevin kaydı başka bir görevin
    dosyasına dokunamaz ve depo kökü dışına yazılamaz.
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import math
import os
import re
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from telegram.delivery_ledger import _atomic_json

_TASK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
ARTIFACT_NAME = "final_video.mp4"
MANIFEST_NAME = "artifact.json"
SCHEMA_VERSION = 1
DEFAULT_RETENTION_SECONDS = 14 * 24 * 60 * 60
RETENTION_ENV = "RLSTG_FINAL_ARTEFAKT_SAKLAMA_GUN"
_DELIVERY_STATUSES = frozenset({"pending", "delivered", "failed_definitive", "ambiguous"})
_CHUNK = 1024 * 1024


class FinalArtifactError(RuntimeError):
    """Artefakt kaydı güvenli biçimde kurulamadı/okunamadı."""


class ArtifactConflictError(FinalArtifactError):
    """Aynı görev için DOĞRULANMIŞ bir artefakt var; yeni içerik reddedildi.

    ``preserve()`` bu hatayı yalnız mevcut kayıt **ve dosya** SHA-256 ile
    doğrulandığında ve yeni kaynak FARKLI içerik taşıdığında yükseltir. Depodaki
    doğrulanmış kopya hiçbir zaman doğrulanmamış yeni içerikle değiştirilmez.
    """


def retention_seconds(now: float | None = None) -> float:
    """Saklama süresi (saniye); ortam değişkeni yoksa 14 gün."""
    raw = str(os.environ.get(RETENTION_ENV, "") or "").strip()
    days = DEFAULT_RETENTION_SECONDS / (24 * 60 * 60)
    if raw:
        try:
            days = float(raw)
        except ValueError:
            days = DEFAULT_RETENTION_SECONDS / (24 * 60 * 60)
    if not math.isfinite(days) or days < 0:
        days = DEFAULT_RETENTION_SECONDS / (24 * 60 * 60)
    return days * 24 * 60 * 60


def sha256_of(path: str | Path, chunk: int = _CHUNK) -> str:
    """Dosyanın SHA-256 özeti (bütünlük doğrulaması için)."""
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while True:
            block = stream.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


class FinalArtifactStore:
    """Görev başına kurtarılabilir final video kaydı."""

    def __init__(self, root: str | Path):
        raw = Path(root)
        if raw.is_symlink():
            raise FinalArtifactError("Final artifact root cannot be a symlink.")
        if raw.exists() and not raw.is_dir():
            raise FinalArtifactError("Final artifact root is not a directory.")
        raw.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root = raw

    # --- Yollar -----------------------------------------------------------
    def task_dir(self, task_id: str) -> Path:
        if not isinstance(task_id, str) or not _TASK_RE.fullmatch(task_id):
            raise FinalArtifactError("Invalid task_id for artifact store.")
        return self.root / task_id

    def manifest_path(self, task_id: str) -> Path:
        return self.task_dir(task_id) / MANIFEST_NAME

    def video_path(self, task_id: str) -> Path:
        return self.task_dir(task_id) / ARTIFACT_NAME

    # --- Kayıt ------------------------------------------------------------
    def preserve(
        self,
        source: str | Path,
        task_id: str,
        *,
        chat_id: str | int | None = None,
        mode: str = "AUTO",
        delivery_status: str = "pending",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Final videoyu kalıcı ve doğrulanmış biçimde depoya alır.

        Aynı görev için aynı içerik zaten korunuyorsa mevcut kayıt döner
        (idempotent); böylece yeniden deneme/yeniden başlatma çift kopya
        üretmez.
        """
        src = Path(source)
        if not src.is_file() or src.is_symlink():
            raise FinalArtifactError("Final video is missing or is a symlink.")
        if delivery_status not in _DELIVERY_STATUSES:
            raise FinalArtifactError("Invalid delivery status for artifact.")
        kayit_yasi = time.time() if now is None else float(now)
        kaynak_hash = sha256_of(src)
        kaynak_boyut = src.stat().st_size

        mevcut = None
        try:
            mevcut = self.read(task_id)
        except FileNotFoundError:
            mevcut = None
        except Exception:
            mevcut = None
        if mevcut and mevcut.get("sha256") == kaynak_hash:
            # Kayıt VAR diye koruma KANITLANMIŞ sayılmaz: hedef dosyanın kendisi
            # (varlık + boyut + SHA-256) doğrulanır. Hedef bozuk/eksikse kaynak
            # hâlâ elimizdeyken aşağıda güvenle YENİDEN oluşturulur; kaynak da
            # yoksa/kopyalanamıyorsa preserve başarısız olur (sessiz "tamam" yok).
            if self._hedef_dogrulanir(task_id, kaynak_hash, mevcut.get("size_bytes")):
                return mevcut
            logging.getLogger(__name__).warning(
                "Recoverable artifact target missing/corrupt; rebuilding from source "
                "(task=%s).", task_id,
            )
        elif mevcut:
            # Kayıt var ama kaynak FARKLI içerik taşıyor (aynı görev için yeni
            # üretim/yarım deneme). Mevcut kopya manifest + DOSYA SHA-256 ile
            # doğrulanıyorsa üzerine YAZILMAZ: doğrulanmış artefakt, doğrulanmamış
            # yeni içerikle değiştirilmez (P2-1). Doğrulama yalnız bu dalda
            # yapılır; normal/idempotent yolda ek hash maliyeti yoktur.
            if self._hedef_dogrulanir(task_id, str(mevcut.get("sha256") or ""),
                                      mevcut.get("size_bytes")):
                korunan = str(mevcut.get("sha256") or "")
                logging.getLogger(__name__).warning(
                    "Verified artifact kept; new content rejected (task=%s, "
                    "kept=%s…, rejected=%s…).", task_id, korunan[:12], kaynak_hash[:12],
                )
                raise ArtifactConflictError(
                    "Bu görev için doğrulanmış bir artefakt zaten var; yeni içerik "
                    f"reddedildi ve mevcut kopya korundu (görev={task_id}, "
                    f"korunan={korunan[:12]}…, reddedilen={kaynak_hash[:12]}…)."
                )
            logging.getLogger(__name__).warning(
                "Existing artifact is missing/corrupt; rebuilding from source "
                "(task=%s).", task_id,
            )

        hedef_klasor = self.task_dir(task_id)
        hedef_klasor.mkdir(parents=True, exist_ok=True, mode=0o700)
        hedef = hedef_klasor / ARTIFACT_NAME
        if hedef.is_symlink():
            raise FinalArtifactError("Artifact target cannot be a symlink.")
        # Eski hedef SİLİNMEZ: yeni kopya doğrulanana kadar korunur (atomik
        # değişim ``_place`` içinde). Kopyalama/yazma hatasında önceki sağlam
        # artefakt yerinde kalır (P2-1).
        yontem = self._place(src, hedef, kaynak_hash)

        depo_hash = sha256_of(hedef)
        if depo_hash != kaynak_hash:  # kopya bozuldu: asla yarım dosya bırakma
            hedef.unlink(missing_ok=True)
            raise FinalArtifactError("Artifact integrity check failed.")
        boyut = hedef.stat().st_size
        if boyut != kaynak_boyut:
            hedef.unlink(missing_ok=True)
            raise FinalArtifactError("Artifact size check failed.")

        saklama = retention_seconds()
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "task_id": task_id,
            "mode": str(mode or "AUTO").upper(),
            "chat_id": "" if chat_id is None else str(chat_id),
            "artifact": ARTIFACT_NAME,
            "sha256": depo_hash,
            "size_bytes": int(boyut),
            "placement": yontem,
            "source_name": _safe_name(src.name),
            "created_at": kayit_yasi,
            "retention_until": kayit_yasi + float(saklama),
            "delivery_status": delivery_status,
            "released": False,
        }
        _atomic_json(self.manifest_path(task_id), manifest)
        return manifest

    def _place(self, src: Path, hedef: Path, kaynak_hash: str) -> str:
        """Dosyayı ATOMİK biçimde hedefe alır: önce hardlink, olmazsa kopya.

        Geçici ad → doğrulama → ``os.replace``. Böylece MEVCUT sağlam artefakt,
        yeni kopya hazır ve doğrulanmış olana kadar yerinde kalır: kopyalama
        başarısız olursa önceki artefakt korunur (P2-1).
        """
        gecici_ad = f".{hedef.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        gecici = hedef.parent / gecici_ad
        try:
            os.link(src, gecici)
        except OSError as exc:
            if exc.errno not in {
                errno.EXDEV, errno.EPERM, errno.EACCES, errno.EMLINK,
                errno.ENOTSUP, errno.EOPNOTSUPP, errno.EEXIST,
            }:
                raise
        else:
            try:
                os.replace(gecici, hedef)  # atomik: hedef ya eski ya yeni, asla yarım
            except OSError:
                gecici.unlink(missing_ok=True)
                raise
            return "hardlink"
        fd, gecici_ad = tempfile.mkstemp(prefix=".artifact.", suffix=".tmp", dir=str(hedef.parent))
        gecici = Path(gecici_ad)
        try:
            with open(src, "rb") as kaynak, os.fdopen(fd, "wb") as cikti:
                shutil.copyfileobj(kaynak, cikti, _CHUNK)
                cikti.flush()
                os.fsync(cikti.fileno())
            if sha256_of(gecici) != kaynak_hash:
                raise FinalArtifactError("Artifact copy is corrupt.")
            os.replace(gecici, hedef)
            klasor_fd = os.open(hedef.parent, os.O_RDONLY)
            try:
                os.fsync(klasor_fd)
            finally:
                os.close(klasor_fd)
        finally:
            gecici.unlink(missing_ok=True)
        return "copy"

    # --- Okuma / doğrulama ------------------------------------------------
    def read(self, task_id: str) -> dict[str, Any]:
        path = self.manifest_path(task_id)
        if path.is_symlink():
            raise FinalArtifactError("Artifact manifest cannot be a symlink.")
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise
        except (OSError, ValueError) as exc:
            raise FinalArtifactError("Artifact manifest is unreadable.") from exc
        if (
            not isinstance(manifest, dict)
            or manifest.get("schema_version") != SCHEMA_VERSION
            or manifest.get("task_id") != task_id
            or not isinstance(manifest.get("sha256"), str)
            or len(manifest["sha256"]) != 64
        ):
            raise FinalArtifactError("Artifact manifest schema is invalid.")
        return manifest

    def _hedef_dogrulanir(self, task_id: str, sha256_beklenen: str,
                          boyut_beklenen: Any = None) -> bool:
        """Hedef video gerçekten duruyor mu: varlık + boyut + SHA-256.

        Doğrulama her çağrıda dosyayı yeniden okur; manifestin varlığı tek
        başına kanıt sayılmaz (dosya silinmiş/bozulmuş olabilir).
        """
        if not sha256_beklenen:
            return False
        path = self.video_path(task_id)
        if path.is_symlink() or not path.is_file():
            return False
        try:
            if boyut_beklenen is not None and path.stat().st_size != int(boyut_beklenen):
                return False
            return sha256_of(path) == sha256_beklenen
        except (OSError, TypeError, ValueError):
            return False

    def verify(self, task_id: str) -> bool:
        """Dosya gerçekten manifestteki içerik mi? (sessizce True varsaymaz)"""
        try:
            manifest = self.read(task_id)
        except Exception:
            return False
        return self._hedef_dogrulanir(
            task_id, str(manifest.get("sha256") or ""), manifest.get("size_bytes"),
        )

    def mark_delivery(self, task_id: str, status: str, *, now: float | None = None) -> dict[str, Any]:
        if status not in _DELIVERY_STATUSES:
            raise FinalArtifactError("Invalid delivery status for artifact.")
        manifest = self.read(task_id)
        manifest["delivery_status"] = status
        manifest["updated_at"] = time.time() if now is None else float(now)
        _atomic_json(self.manifest_path(task_id), manifest)
        return manifest

    # --- Bırakma / temizlik ----------------------------------------------
    def release(self, task_id: str, *, reason: str = "") -> bool:
        """Korunan kopyayı siler (başarılı teslimat veya saklama süresi sonu).

        Yalnızca kendi görev klasörüne dokunur; klasör adı doğrulanmış görev
        kimliğidir ve depo kökü dışına çıkılamaz.
        """
        klasor = self.task_dir(task_id)
        if not klasor.exists():
            return False
        if klasor.is_symlink():
            raise FinalArtifactError("Artifact directory cannot be a symlink.")
        if reason:
            logging.getLogger(__name__).info(
                "Recoverable final video released (task=%s, reason=%s).", task_id, reason,
            )
        shutil.rmtree(klasor, ignore_errors=True)
        return True

    def purge(self, task_id: str, *, reason: str = "expired", now: float | None = None) -> bool:
        """Saklama süresi dolan kaydı siler (asla süresi dolmamışı silmez)."""
        su_an = time.time() if now is None else float(now)
        try:
            manifest = self.read(task_id)
        except FileNotFoundError:
            manifest = None  # yarım kalmış kayıt: yaş kararı klasörden verilir
        except Exception:
            # Manifest okunamıyorsa yaş kararı dosya zamanından verilir.
            manifest = None
        if manifest is None:
            # Manifesti olmayan klasör (crash artığı olabilir) SAKALAMA SÜRESİ
            # dolmadan silinmez: yeni bir kaydın yarım kalmış hâli olabilir.
            try:
                yas = su_an - os.path.getmtime(self.task_dir(task_id))
            except OSError:
                return False
            if yas < retention_seconds():
                return False
        if manifest is not None:
            retention_until = manifest.get("retention_until")
            if isinstance(retention_until, (int, float)) and su_an < float(retention_until):
                return False
        return self.release(task_id, reason=reason)

    def cleanup(
        self,
        *,
        now: float | None = None,
        ledger_delivery: Callable[[str], str | None] | None = None,
        on_release: Callable[[str, dict[str, Any] | None, str], None] | None = None,
    ) -> list[str]:
        """Saklama politikasını uygular; kurtarılabilir taze kayıtları korur.

        ``on_release(task_id, manifest, reason)`` verilirse kayıt silinmeden ÖNCE
        çağrılır (defterde "expired" işaretlemek için).

        ``ledger_delivery(task_id)`` verilirse teslimat defteriyle uzlaştırılır:
        defter "delivered" diyorsa (teslimat başarılı, kayıt bırakılamadan
        kesinti olmuş) kopya güvenle silinir. Defter "ambiguous"/"failed" ise
        kayıt saklama süresi dolana kadar KORUNUR.
        """
        su_an = time.time() if now is None else float(now)
        silinen = []
        if self.root.is_symlink():
            raise FinalArtifactError("Final artifact root cannot be a symlink.")
        try:
            adaylar = list(self.root.iterdir())
        except OSError:
            return silinen
        for klasor in adaylar:
            try:
                if klasor.name.startswith("."):
                    continue
                if klasor.is_symlink() or not klasor.is_dir():
                    continue  # depo yalnızca görev klasörlerini yönetir
                if not _TASK_RE.fullmatch(klasor.name):
                    continue
                manifest = None
                try:
                    manifest = self.read(klasor.name)
                except Exception:
                    manifest = None
                if manifest is not None:
                    durum = str(manifest.get("delivery_status") or "pending")
                    if durum == "delivered":
                        self._bildir(on_release, klasor.name, manifest, "delivered")
                        if self.release(klasor.name, reason="delivered"):
                            silinen.append(klasor.name)
                        continue
                    if callable(ledger_delivery):
                        try:
                            if str(ledger_delivery(klasor.name) or "") == "delivered":
                                self._bildir(on_release, klasor.name, manifest, "ledger_delivered")
                                if self.release(klasor.name, reason="ledger_delivered"):
                                    silinen.append(klasor.name)
                                continue
                        except Exception:
                            pass  # defter okunamıyorsa yaş kuralına düş
                if self.purge(klasor.name, reason="expired", now=su_an):
                    self._bildir(on_release, klasor.name, manifest, "expired")
                    silinen.append(klasor.name)
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Recoverable artifact cleanup skipped for %s (%s).",
                    getattr(klasor, "name", "?"), type(exc).__name__,
                )
                continue
        return silinen

    def _bildir(self, on_release, task_id, manifest, reason):
        if not callable(on_release):
            return
        try:
            on_release(task_id, manifest, reason)
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Recoverable artifact release hook failed (%s): %s", task_id, type(exc).__name__,
            )

    def list(self) -> list[dict[str, Any]]:
        kayitlar = []
        for klasor in sorted(self.root.iterdir()):
            if klasor.is_symlink() or not klasor.is_dir() or not _TASK_RE.fullmatch(klasor.name):
                continue
            try:
                kayitlar.append(self.read(klasor.name))
            except Exception:
                continue
        return kayitlar


def _safe_name(name: str) -> str:
    """Yalnızca tanı amaçlı dosya adı; yol bileşeni taşımaz."""
    temiz = re.sub(r"[^A-Za-z0-9._-]", "_", str(name or ""))[:120]
    return temiz or "final_video.mp4"


def artifact_ledger_record(manifest: dict[str, Any], status: str) -> dict[str, Any]:
    """DeliveryLedger.record_recoverable_artifact için sade kayıt.

    Defterde yalnızca doğrulanabilir alanlar tutulur: görev kimliği, içerik
    özeti, boyut, göreli dosya yolu ve saklama sınırı.
    """
    return {
        "status": status,
        "task_id": str(manifest.get("task_id") or ""),
        "sha256": str(manifest.get("sha256") or ""),
        "size_bytes": int(manifest.get("size_bytes") or 0),
        "relative_path": f"{manifest.get('task_id')}/{ARTIFACT_NAME}",
        "created_at": float(manifest.get("created_at") or 0.0),
        "retention_until": float(manifest.get("retention_until") or 0.0),
        "delivery_status": str(manifest.get("delivery_status") or "pending"),
        "mode": str(manifest.get("mode") or "AUTO"),
    }
