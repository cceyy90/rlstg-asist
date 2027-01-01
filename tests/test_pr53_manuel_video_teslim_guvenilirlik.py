"""PR #53 — MANUEL final video teslimat güvenilirliği (N1 P1).

MANUEL Stage E, onaylı final videoyu Telegram'a göndermeden önce yapılandırılmış
güvenli limite göre kontrol eder; limit üstünde yalnızca teslimat için işe özel
geçici kopya üretir, 413 durumunda aynı teslimat kimliğiyle tek kez ek
sıkıştırma dener. Onaylı orijinal artifact ve manifest kaydı hiçbir koşulda
değişmez; teslimat defteri idempotency'si ve kısmi teslimat davranışı korunur.
AUTO kodu bu PR'de değişmez.
"""
import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("TELEGRAM_CHAT_ID", "42")
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

from core import media  # noqa: E402
from core import session_manifest  # noqa: E402
from core.session_manifest import SessionManifestStore, sha256_file  # noqa: E402
from telegram import controlled_pipeline_worker as worker  # noqa: E402
from telegram import delivery_ledger, telegram_pipeline_worker as pipeline_worker  # noqa: E402
from telegram.delivery_ledger import DeliveryLedger  # noqa: E402

CHAT_ID = 42
LIMIT_MB = 45.0


class _Response:
    def __init__(self, *, ok=True, status_code=200, payload=None):
        self.ok = ok
        self.status_code = status_code
        self._payload = payload if payload is not None else {
            "ok": True, "result": {"message_id": 321},
        }

    def json(self):
        return self._payload


def _basari() -> dict:
    return {"ok": True, "status_code": 200}


def _dort_yuz_on_uc() -> dict:
    return {"ok": False, "status_code": 413,
            "payload": {"ok": False, "description": "Request Entity Too Large"}}


def _belirsiz() -> dict:
    return {"ok": False, "status_code": 502,
            "payload": {"ok": False, "description": "Bad Gateway"}}


class _Telegram:
    """Telegram HTTP katmanını kontrollü outcome listesiyle taklit eder."""

    def __init__(self, outcomes, watch=None, probe=None):
        self.outcomes = list(outcomes)
        self.posts = []
        self.probe = probe
        self.watch = Path(watch) if watch else None
        # Her HTTP çağrısı anında orijinal artifact'ın SHA256'sı kaydedilir.
        self.watch_hashes = []

    def post(self, url, data=None, files=None, timeout=None):
        index = len(self.posts)
        video = (files or {}).get("video")
        if self.watch is not None and self.watch.is_file():
            self.watch_hashes.append(sha256_file(self.watch))
        outcome = self.outcomes[min(index, len(self.outcomes) - 1)] if self.outcomes else _basari()
        # Önce tip kontrolü: Exception outcome'ta .get() çağrısı AttributeError üretip
        # asıl hatayı maskelemesin. Exception için HTTP status yoktur (None).
        status = outcome.get("status_code") if isinstance(outcome, dict) else None
        self.posts.append({
            "url": url,
            "data": data,
            "file": Path(video[1].name) if video else None,
            "size": os.path.getsize(video[1].name) if video else None,
            "attempt": self.probe() if self.probe else None,
            "status": status,
        })
        if isinstance(outcome, BaseException):
            raise outcome
        return _Response(**outcome)


def test_telegram_sahte_outcome_tipi_guvenli_ve_istisna_orijinal(tmp_path):
    """Exception outcome: status None, gönderim kaydı var, orijinal istisna aynen yükselir.
    Dict outcome: mevcut HTTP status kaydı korunur."""
    video = tmp_path / "v.mp4"
    video.write_bytes(b"video")
    hata = TimeoutError("sahte zaman aşımı")
    istisna_telegram = _Telegram([hata])
    with video.open("rb") as fh:
        with pytest.raises(TimeoutError) as yakalanan:
            istisna_telegram.post("u", data={}, files={"video": ("v.mp4", fh)})
    assert yakalanan.value is hata, "orijinal istisna maskelenmemeli"
    assert len(istisna_telegram.posts) == 1
    assert istisna_telegram.posts[0]["status"] is None
    assert istisna_telegram.posts[0]["file"] == video

    dict_telegram = _Telegram([_dort_yuz_on_uc()])
    with video.open("rb") as fh:
        yanit = dict_telegram.post("u", data={}, files={"video": ("v.mp4", fh)})
    assert yanit.status_code == 413
    assert dict_telegram.posts[0]["status"] == 413


def _sahte_boyut(orijinal, orijinal_mb, kopya_mb):
    def boyut(dosya_yolu):
        return orijinal_mb if str(dosya_yolu) == str(orijinal) else kopya_mb
    return boyut


def _sahte_sikistirma(kayit):
    """Kademeli sıkıştırmayı taklit eder: gerçek dosya yazar, (yol, kademe) döner.

    hedef_bayt verilirse gerçek sözleşmeye uygun olarak hedefin altında (hedef-1)
    bir çıktı yazar. Aksi halde kademeye göre küçülen dosya üretir.
    """

    def sikistir(video_yolu, log_ekle, limit_mb=None, baslangic_kademesi=0, *, hedef_bayt=None):
        kayit.append({"src": str(video_yolu), "limit_mb": limit_mb,
                      "baslangic": baslangic_kademesi, "hedef": hedef_bayt})
        idx = int(baslangic_kademesi)
        boyut = (4 - idx) * 20000 if hedef_bayt is None else max(4096, int(hedef_bayt) - 1)
        hedef = Path(tempfile.gettempdir()) / f"telegram_sikistir_{idx + 1}_{uuid.uuid4().hex[:8]}.mp4"
        hedef.write_bytes(b"c" * boyut)
        return str(hedef), idx

    return sikistir


def _kademeli(fn):
    """Eski tek-değerli sahte fonksiyonu (yol) yeni (yol, kademe) sözleşmesine uyarlar."""

    def sarmal(*args, **kwargs):
        sonuc = fn(*args, **kwargs)
        return sonuc if isinstance(sonuc, tuple) else (sonuc, 0)

    return sarmal


# --- A) Boyut kararı -------------------------------------------------------

def test_limit_alti_video_sikistirma_cagrilmaz(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_VIDEO_MAX_MB", raising=False)
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"kucuk-video")
    monkeypatch.setattr(media, "dosya_boyutu_mb", lambda _p: 10.0)

    def yasak(*_args, **_kwargs):
        raise AssertionError("Limit altı video sıkıştırılmamalı")

    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", _kademeli(yasak))

    assert worker._manuel_guvenli_teslim_kopyasi(orijinal, lambda *_: None) == (orijinal, -1)


def test_limit_ustu_video_gectici_kopya_olusturur(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_VIDEO_MAX_MB", raising=False)
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"buyuk-video")
    kopya = tmp_path / "kopya.mp4"
    kopya.write_bytes(b"kopya")
    kayit = []

    def sikistir(src, log, limit_mb=None):
        kayit.append({"src": str(src), "limit_mb": limit_mb})
        return str(kopya)

    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", _kademeli(sikistir))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(orijinal, 60.0, 40.0))

    sonuc = worker._manuel_guvenli_teslim_kopyasi(orijinal, lambda *_: None)

    assert sonuc == (kopya, 0)
    assert [(k["src"], k["limit_mb"]) for k in kayit] == [(str(orijinal), LIMIT_MB)]


def test_limit_kaynagi_env_ve_config_uygundur(monkeypatch):
    monkeypatch.delenv("TELEGRAM_VIDEO_MAX_MB", raising=False)
    assert worker._telegram_video_limit_mb() == LIMIT_MB
    assert worker._telegram_video_limit_mb() == pipeline_worker._telegram_video_limit_mb(), \
        "MANUEL ve AUTO aynı limit kaynağını kullanmalı"
    monkeypatch.setenv("TELEGRAM_VIDEO_MAX_MB", "30")
    assert worker._telegram_video_limit_mb() == 30.0


def test_gercek_sikistirma_mekanizmasi_is_tmpdir_kullanir(monkeypatch, tmp_path):
    is_tmp = tmp_path / "is"
    is_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(is_tmp))
    orijinal = tmp_path / "buyuk.mp4"
    with orijinal.open("wb") as handle:
        handle.truncate(46 * 1024 * 1024)

    def sahte_sikistir(giris_yolu, cikti_yolu, log_ekle, **_kwargs):
        Path(cikti_yolu).write_bytes(b"kucuk-kopya")
        return True

    monkeypatch.setattr(media, "videoyu_telegram_icin_sikistir", sahte_sikistir)
    monkeypatch.setattr(media, "medya_raporu", lambda *_a, **_k: {})

    sonuc = media.telegram_limitine_sigdir(str(orijinal), lambda *_: None, limit_mb=LIMIT_MB)

    assert Path(sonuc).parent == is_tmp
    assert Path(sonuc).is_file()


def test_sikistirma_basarisiz_guvenli_hata(tmp_path, monkeypatch):
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"buyuk-video")
    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", _kademeli(lambda *a, **k: str(orijinal)))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(orijinal, 60.0, 40.0))

    with pytest.raises(RuntimeError, match="geçici kopya üretilemedi"):
        worker._manuel_guvenli_teslim_kopyasi(orijinal, lambda *_: None)


def test_sikistirilmis_kopya_hala_buyuk_gonderim_engellendi(tmp_path, monkeypatch):
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"buyuk-video")
    kopya = tmp_path / "kopya.mp4"
    kopya.write_bytes(b"hala-buyuk")
    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", _kademeli(lambda *_a, **_k: str(kopya)))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(orijinal, 60.0, 50.0))

    with pytest.raises(RuntimeError, match="engellendi"):
        worker._manuel_guvenli_teslim_kopyasi(orijinal, lambda *_: None)


# --- B) Gönderim + teslimat defteri ---------------------------------------

def _ledger_ve_telegram(tmp_path, monkeypatch, outcomes):
    ledger = DeliveryLedger(tmp_path / "queue", "controlled_pr53_E")
    ledger.initialize_assets({"controlled_final_video": "pending"})
    monkeypatch.setattr(pipeline_worker, "_DELIVERY_CONTEXT", (ledger, lambda: True))
    telegram = _Telegram(outcomes)
    monkeypatch.setattr(pipeline_worker.requests, "post", telegram.post)
    return ledger, telegram


def test_sikistirilmis_video_kopya_gonderilir_ve_ledger_delivered(tmp_path, monkeypatch):
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"orijinal-video")
    orijinal_hash = sha256_file(orijinal)
    kayit = []
    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", _kademeli(_sahte_sikistirma(kayit)))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(orijinal, 60.0, 40.0))
    ledger, telegram = _ledger_ve_telegram(tmp_path, monkeypatch, [_basari()])

    worker._send_controlled_final_video(
        str(orijinal), "açıklama", allow_retry=False, log=lambda *_: None,
    )

    assert len(telegram.posts) == 1
    assert telegram.posts[0]["file"] != orijinal
    assert [(k["src"], k["limit_mb"]) for k in kayit] == [(str(orijinal), LIMIT_MB)]
    assert ledger.summary()["overall"] == "delivered"
    assert ledger.summary()["assets"]["controlled_final_video"]["status"] == "delivered"
    assert sha256_file(orijinal) == orijinal_hash
    assert not telegram.posts[0]["file"].exists(), "geçici kopya gönderim bitince temizlenmeli"


def test_ilk_gonderim_413_kontrollu_fallback_delivered(tmp_path, monkeypatch):
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"orijinal-video")
    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", _kademeli(_sahte_sikistirma([])))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(orijinal, 60.0, 40.0))
    ledger, telegram = _ledger_ve_telegram(tmp_path, monkeypatch, [_dort_yuz_on_uc(), _basari()])

    worker._send_controlled_final_video(
        str(orijinal), "açıklama", allow_retry=False, log=lambda *_: None,
    )

    assert len(telegram.posts) == 2, "413 sonrası yalnız bir kez fallback denemeli"
    assert telegram.posts[0]["file"] != orijinal
    assert telegram.posts[1]["file"] != orijinal
    assert telegram.posts[0]["file"] != telegram.posts[1]["file"], "fallback yeni kopya göndermeli"
    parca = ledger.summary()["assets"]["controlled_final_video"]["parts"]["0"]
    assert parca["attempt"] == 2
    assert parca["status"] == "delivered"
    assert ledger.summary()["overall"] == "delivered"
    assert not telegram.posts[0]["file"].exists()
    assert not telegram.posts[1]["file"].exists()


def test_fallback_tekrar_413_sonsuz_retry_yok(tmp_path, monkeypatch):
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"orijinal-video")
    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", _kademeli(_sahte_sikistirma([])))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(orijinal, 60.0, 40.0))
    ledger, telegram = _ledger_ve_telegram(tmp_path, monkeypatch, [_dort_yuz_on_uc(), _dort_yuz_on_uc()])

    with pytest.raises(pipeline_worker.TelegramDeliveryError) as hata:
        worker._send_controlled_final_video(
            str(orijinal), "açıklama", allow_retry=False, log=lambda *_: None,
        )

    assert hata.value.status_code == 413
    assert len(telegram.posts) == 2, "ikinci 413 sonrası üçüncü gönderim olmamalı"
    parca = ledger.summary()["assets"]["controlled_final_video"]["parts"]["0"]
    assert parca["attempt"] == 2
    assert parca["status"] == "failed_definitive"
    assert ledger.summary()["overall"] == "failed"

    # Kurtarma sonrası yeniden deneme: orijinal büyük dosya değil, yeniden
    # sıkıştırılmış kopya gönderilmeli.
    telegram2 = _Telegram([_basari()])
    monkeypatch.setattr(pipeline_worker.requests, "post", telegram2.post)
    worker._send_controlled_final_video(
        str(orijinal), "açıklama", allow_retry=True, log=lambda *_: None,
    )
    assert len(telegram2.posts) == 1
    assert telegram2.posts[0]["file"] != orijinal
    assert ledger.summary()["overall"] == "delivered"


def test_413_fallback_aynı_dosyayi_kontrolsuz_yeniden_yuklemez(tmp_path, monkeypatch):
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"video")
    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", _kademeli(lambda *a, **k: str(orijinal)))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(orijinal, 10.0, 10.0))
    ledger, telegram = _ledger_ve_telegram(tmp_path, monkeypatch, [_dort_yuz_on_uc()])
    loglar = []

    # P2-5 (PR #55): yerel fallback kopyası üretilemezse yerel hata ayrıca
    # loglanır, ilk Telegram 413 hatası korunarak yükseltilir.
    with pytest.raises(pipeline_worker.TelegramDeliveryError) as hata:
        worker._send_controlled_final_video(
            str(orijinal), "açıklama", allow_retry=False,
            log=lambda *a: loglar.append(" ".join(str(x) for x in a)),
        )

    assert hata.value.status_code == 413
    assert any("yerel sıkıştırma kopyası üretilemedi" in satir for satir in loglar), loglar
    assert len(telegram.posts) == 1, "yeni kopya üretilemezse aynı dosya yeniden gönderilmez"
    parca = ledger.summary()["assets"]["controlled_final_video"]["parts"]["0"]
    assert parca["status"] == "failed_definitive"
    # P2-1 (PR #55): 413 alan boyut deftere kalıcı yazılır; resume aynı
    # dosyayı tekrar yüklemez.
    assert parca["rejected_size_bytes"] == orijinal.stat().st_size


# --- C) Stage E uçtan uca: manifest + ledger + artifact koruması -----------

class _ManuelEOrtam:
    """Gerçek SessionManifestStore/DeliveryLedger/ControlledPipeline ile Stage E."""

    def __init__(self, tmp_path, monkeypatch, outcomes, *, caption="açıklama", video_bytes=b"final-video"):
        self.tmp_path = tmp_path
        self.store = SessionManifestStore(tmp_path / "sessions")
        source = tmp_path / "source.mp4"
        source.write_bytes(b"source-video")
        manifest = self.store.create_session(
            CHAT_ID, source_path=source, metadata={"controlled_pipeline": True}, reserve_bytes=0,
        )
        self.session_id = manifest["session_id"]
        self.final_video = self.store._session_dir(self.session_id) / "final.mp4"
        self.final_video.write_bytes(video_bytes)
        manifest = self.store.register_artifact(
            self.session_id, manifest["revision"], "final_video", self.final_video,
        )
        self.payload = {"caption_state": {"reels_aciklamasi": caption, "reels_hashtagleri": ["#pr53"]}}
        payload_path = self.store._session_dir(self.session_id) / "payload.json"
        payload_path.write_text(json.dumps(self.payload, ensure_ascii=False), encoding="utf-8")
        manifest = self.store.register_artifact(
            self.session_id, manifest["revision"], "payload", payload_path,
        )
        self.store._write_update(
            self.session_id, manifest["revision"], lambda current: current.update(status="TESLIM_HAZIR"),
        )
        self.ledger = DeliveryLedger(tmp_path / "queue", f"controlled_{self.session_id}_E")
        self.api_calls = []
        self.telegram_calismalari = []
        self.telegram = None
        self._monkeypatch = monkeypatch
        monkeypatch.setattr(session_manifest, "SessionManifestStore", lambda *a, **k: self.store)
        monkeypatch.setattr(pipeline_worker, "_DELIVERY_CONTEXT", (self.ledger, lambda: True))
        monkeypatch.setattr(delivery_ledger, "start_lease_watchdog", lambda *_a, **_k: None)
        monkeypatch.setenv("TELEGRAM_CHAT_ID", str(CHAT_ID))
        monkeypatch.setenv("CONTROLLED_STAGE", "E")
        monkeypatch.setenv("CONTROLLED_ACTION", "render_delivery")
        monkeypatch.setenv("CONTROLLED_SESSION_ID", self.session_id)
        monkeypatch.delenv("CONTROLLED_SOURCE_PATH", raising=False)
        monkeypatch.setattr(worker, "_api", self._api)
        self.yeni_outcomes(outcomes)

    def _api(self, method, *, data=None, files=None, timeout=60):
        self.api_calls.append({"method": method, "data": data, "files": files})
        return {"ok": True, "result": {"message_id": 9000 + len(self.api_calls)}}

    def _video_attempt(self):
        part = self.ledger.summary()["assets"]["controlled_final_video"].get("parts", {}).get("0") or {}
        return part.get("attempt")

    def yeni_outcomes(self, outcomes):
        """Yeni bir Telegram çalıştırması başlatır; her çalıştırma ayrı kaydedilir."""
        self.telegram = _Telegram(outcomes, watch=self.final_video, probe=self._video_attempt)
        self.telegram_calismalari.append(self.telegram)
        self._monkeypatch.setattr(pipeline_worker.requests, "post", self.telegram.post)
        return self.telegram

    def tum_gonderimler(self):
        """Tüm çalıştırmaların gönderimleri, çalıştırma indeksiyle birlikte (son nesneye bağımlı değil)."""
        return [(i, post) for i, calisma in enumerate(self.telegram_calismalari) for post in calisma.posts]

    def manifest(self):
        return self.store.read(self.session_id)

    def artifact_kaydi(self):
        return dict((self.manifest().get("artifacts") or {}).get("final_video") or {})


def test_stage_e_buyuk_video_kopya_ile_gonderilir_ve_artifact_korunur(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_VIDEO_MAX_MB", raising=False)
    ortam = _ManuelEOrtam(tmp_path, monkeypatch, [_basari()])
    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", _kademeli(_sahte_sikistirma([])))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(ortam.final_video, 60.0, 40.0))
    orijinal_hash = sha256_file(ortam.final_video)
    orijinal_kayit = ortam.artifact_kaydi()

    worker.main()

    assert ortam.manifest()["status"] == "TESLIM_EDILDI"
    assert ortam.ledger.summary()["overall"] == "delivered"
    assert ortam.ledger.summary()["assets"]["controlled_final_video"]["status"] == "delivered"
    assert len(ortam.telegram.posts) == 1
    assert ortam.telegram.posts[0]["file"] != ortam.final_video
    assert ortam.telegram.watch_hashes == [orijinal_hash], "gönderim sırasında orijinal hash değişmemeli"
    assert ortam.artifact_kaydi() == orijinal_kayit, "manifest artifact yolu/hash'i değişmemeli"
    assert not ortam.telegram.posts[0]["file"].exists()


def test_stage_e_413_fallback_ledger_delivered_ve_manifest_teslim_edildi(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_VIDEO_MAX_MB", raising=False)
    ortam = _ManuelEOrtam(tmp_path, monkeypatch, [_dort_yuz_on_uc(), _basari()])
    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", _kademeli(_sahte_sikistirma([])))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(ortam.final_video, 60.0, 40.0))
    orijinal_hash = sha256_file(ortam.final_video)

    worker.main()

    assert ortam.manifest()["status"] == "TESLIM_EDILDI"
    assert ortam.ledger.summary()["assets"]["controlled_final_video"]["status"] == "delivered"
    parca = ortam.ledger.summary()["assets"]["controlled_final_video"]["parts"]["0"]
    assert parca["attempt"] == 2
    assert len(ortam.telegram.posts) == 2
    assert all(post["file"] != ortam.final_video for post in ortam.telegram.posts)
    assert ortam.telegram.watch_hashes == [orijinal_hash, orijinal_hash]
    assert all(not post["file"].exists() for post in ortam.telegram.posts)


def test_stage_e_ambiguous_cift_gonderim_yok(tmp_path, monkeypatch):
    ortam = _ManuelEOrtam(tmp_path, monkeypatch, [_belirsiz()])
    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", _kademeli(_sahte_sikistirma([])))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(ortam.final_video, 10.0, 10.0))

    with pytest.raises(pipeline_worker.TelegramDeliveryError) as hata:
        worker.main()

    assert hata.value.ambiguous is True
    assert ortam.manifest()["status"] == "TESLIM_BELIRSIZ"
    assert ortam.ledger.summary()["overall"] == "ambiguous"
    assert len(ortam.telegram.posts) == 1, "belirsiz teslimat tekrar gönderilmemeli"

    ortam.yeni_outcomes([_basari()])
    with pytest.raises(Exception):
        worker.main()
    assert ortam.telegram.posts == [], "belirsiz durumda yeni denemede de video gönderilmemeli"
    assert ortam.manifest()["status"] == "TESLIM_BELIRSIZ"


def test_stage_e_video_zaten_delivered_yeniden_gonderim_yok(tmp_path, monkeypatch):
    ortam = _ManuelEOrtam(tmp_path, monkeypatch, [])
    ortam.ledger.initialize_assets({"controlled_final_video": "pending", "controlled_caption": "pending"})
    ortam.ledger.begin("controlled_final_video", 0, 1, lease_valid=lambda: True)
    ortam.ledger.finish("controlled_final_video", 0, "delivered", message_id=77)

    worker.main()

    assert ortam.manifest()["status"] == "TESLIM_EDILDI"
    assert ortam.ledger.summary()["assets"]["controlled_final_video"]["status"] == "delivered"
    assert ortam.telegram.posts == [], "teslim edilmiş video yeniden gönderilmemeli"
    assert ortam.api_calls and ortam.api_calls[-1]["method"] == "sendMessage"


def test_stage_e_kismi_teslimat_korunur_ve_eksik_parca_tamamlanir(tmp_path, monkeypatch):
    uzun_caption = "a" * 1100
    ortam = _ManuelEOrtam(
        tmp_path, monkeypatch, [_basari(), _dort_yuz_on_uc()], caption=uzun_caption,
    )
    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", _kademeli(_sahte_sikistirma([])))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(ortam.final_video, 10.0, 10.0))

    with pytest.raises(pipeline_worker.TelegramDeliveryError):
        worker.main()

    assert ortam.manifest()["status"] == "HATA_KURTARILABILIR"
    assert ortam.ledger.summary()["assets"]["controlled_final_video"]["status"] == "delivered"
    assert ortam.ledger.summary()["assets"]["controlled_caption"]["status"] == "failed_definitive"
    assert ortam.ledger.summary()["overall"] == "partial"
    assert len(ortam.telegram.posts) == 2, "video + açıklama parçası gönderilmeli"

    # Kurtarma: aynı onaylı render paketiyle yalnız teslimat yeniden denenir;
    # video tekrar gönderilmez, yalnız eksik açıklama parçası tamamlanır.
    manifest = ortam.manifest()
    assert manifest["status"] == "HATA_KURTARILABILIR"
    assert manifest.get("resume_state") == "E_CALISIYOR"
    ortam.store.transition(ortam.session_id, manifest["revision"], "E_CALISIYOR")

    def dogrulanmis_paket(flow, session_id, current, log):
        # Gerçek _existing_render_package onay zincirini yeniden doğrular; burada
        # yalnız başarılı doğrulama sonucu (TESLIM_HAZIR + aynı artifact) taklit edilir.
        flow.store.transition(session_id, current["revision"], "TESLIM_HAZIR")
        return ortam.final_video, ortam.payload

    monkeypatch.setattr(worker, "_existing_render_package", dogrulanmis_paket)
    ortam.yeni_outcomes([_basari()])

    worker.main()

    assert ortam.manifest()["status"] == "TESLIM_EDILDI"
    assert ortam.ledger.summary()["assets"]["controlled_final_video"]["status"] == "delivered"
    assert ortam.ledger.summary()["assets"]["controlled_caption"]["status"] == "delivered"
    assert ortam.ledger.summary()["overall"] == "delivered"
    assert len(ortam.telegram.posts) == 1, "yeniden denemede yalnız açıklama gönderilmeli"
    assert ortam.telegram.posts[0]["data"]["text"].startswith(uzun_caption[:500])


def test_stage_e_sikistirma_basarisiz_kurtarilabilirde_guvenli_hata(tmp_path, monkeypatch):
    ortam = _ManuelEOrtam(tmp_path, monkeypatch, [])
    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", _kademeli(lambda src, log, limit_mb=None: str(ortam.final_video)))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(ortam.final_video, 60.0, 40.0))

    with pytest.raises(RuntimeError, match="geçici kopya üretilemedi"):
        worker.main()

    assert ortam.manifest()["status"] == "HATA_KURTARILABILIR"
    assert ortam.telegram.posts == [], "sıkıştırma başarısızken gönderim yapılmamalı"
    assert "geçici kopya üretilemedi" in str(ortam.manifest().get("last_error") or "")


# --- D) AUTO izolasyonu ---------------------------------------------------

def test_auto_normal_video_davranisi_degismez(monkeypatch, tmp_path):
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"auto-video")
    monkeypatch.setattr(pipeline_worker, "dosya_boyutu_mb", lambda _p: 12.0)
    sikistirma = []
    monkeypatch.setattr(
        pipeline_worker, "telegram_limitine_sigdir",
        lambda *a, **k: sikistirma.append(1) or str(orijinal),
    )
    gonderimler = []
    monkeypatch.setattr(
        pipeline_worker, "send_video",
        lambda path, caption, **_k: gonderimler.append(str(path)) or {"ok": True},
    )
    monkeypatch.setattr(pipeline_worker, "_DELIVERY_CONTEXT", None)

    yol = pipeline_worker._telegram_video_boyutunu_dogrula_ve_sikistir(
        str(orijinal), lambda *_: None, [],
    )
    pipeline_worker._send_video_with_fallback(str(orijinal), "cap", lambda *_: None, [])

    assert yol == str(orijinal)
    assert gonderimler == [str(orijinal)]
    assert sikistirma == [], "AUTO normal video sıkıştırmada değişiklik olmamalı"


# --- E) Gerçek geçici dosya sistemi + gerçek ffmpeg (N1 düzeltmesi) ---------

_FFMPEG_OK = bool(media.FFMPEG_BIN) and os.path.exists(media.FFMPEG_BIN)
requires_ffmpeg = pytest.mark.skipif(not _FFMPEG_OK, reason="ffmpeg binary bulunamadı")


@pytest.fixture
def izole_tmp(tmp_path, monkeypatch):
    """Yalnızca bu testin kullandığı geçici dizin; diğer uygulamaların temp'i dokunulmaz."""
    is_tmp = tmp_path / "is_tmp"
    is_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(is_tmp))
    return is_tmp


# B-5: Aynı suredeki kaynak video süreç boyunca bir kez üretilir; çağrılar
# baytları birebir kopyalar. Kademe-sınırı assert'leri (ör. "0.55 MB -> idx==1")
# dosya boyutuna bağlıdır; bu yüzden preset değiştirilmez, aynı baytlar taşınır.
# Önbellek kökü pytest altında aşağıdaki oturum kapsamlı autouse fixture ile
# tmp_path_factory'nin yönettiği oturum dizininde açılır: izole_tmp test
# sırasında tempfile.tempdir'i yamalasa da basetemp mutlak yol olduğundan
# önbellek is_tmp içine DÜŞMEZ (testler is_tmp içeriğini birebir doğrular).
# Fixture oturum sonunda yalnızca kendi ürettiği kökü siler (P2-2); pytest'in
# basetemp saklama politikasına ve başka testlerin dosyalarına dokunmaz.
# Beklenmedik kapanışta (SIGKILL) kalan kök dizinler basetemp saklama
# politikasıyla (son 3 koşu) sonraki koşularda temizlenir. pytest'siz doğrudan
# kullanım yedeği _kaynak_koku()'ndaki mkdtemp + tek atexit kaydıdır (P2-3).
# P2-A: Oturum sonunda sözlük ve kök de finally bloğunda sıfırlanır; böylece
# aynı süreçte ikinci bir pytest oturumu (pytest.main() tekrarı) silinmiş eski
# köke işaret eden bayat önbellek girdisi görmez.
_GERCEK_VIDEO_CACHE = {}
_GERCEK_VIDEO_KOKU = None


@pytest.fixture(scope="session", autouse=True)
def _pr53_kaynak_koku(tmp_path_factory):
    """Önbellek kökünü pytest'in yönettiği oturum dizininde açar.

    Oturum sonunda yalnızca bu fixture'ın ürettiği kök dizin silinir; pytest'in
    basetemp saklama politikasına ve başka testlerin dosyalarına/önbellek
    alanlarına dokunulmaz. Sıfırlamalar güvenli finally bloğundadır (P2-A).
    """
    global _GERCEK_VIDEO_KOKU
    kok = tmp_path_factory.mktemp("pr53_kaynak_cache")
    _GERCEK_VIDEO_KOKU = kok
    try:
        yield kok
    finally:
        shutil.rmtree(kok, ignore_errors=True)
        _GERCEK_VIDEO_CACHE.clear()
        _GERCEK_VIDEO_KOKU = None


def _kaynak_koku():
    """Önbellek kökü; pytest oturumu yoksa sürece özel güvenli kök üretir.

    Doğrudan (pytest'siz) kullanım yedeğidir: paylaşılan geçici dizinde
    öngörülebilir sabit ad yerine mkdtemp ile benzersiz kök açılır; normal
    çıkışta tek atexit kaydıyla temizlenir, beklenmedik kapanışta kalan kök
    benzersiz adıyla başka çalıştırmaları etkilemez.
    """
    global _GERCEK_VIDEO_KOKU
    if _GERCEK_VIDEO_KOKU is None:
        kok = Path(tempfile.mkdtemp(prefix="pr53_kaynak_cache_"))
        atexit.register(shutil.rmtree, kok, ignore_errors=True)
        _GERCEK_VIDEO_KOKU = kok
    return _GERCEK_VIDEO_KOKU


def _gercek_video(path, sure=3):
    base = _GERCEK_VIDEO_CACHE.get(sure)
    if base is None:
        kok = _kaynak_koku() / f"sure{sure}_{os.getpid()}"
        kok.mkdir(parents=True, exist_ok=True)
        base = kok / "base.mp4"
        subprocess.run(
            [media.FFMPEG_BIN, "-y", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30",
             "-t", str(sure), "-c:v", "libx264", "-preset", "veryfast", "-crf", "0",
             "-pix_fmt", "yuv420p", str(base)],
            capture_output=True, check=True,
        )
        _GERCEK_VIDEO_CACHE[sure] = base
    shutil.copyfile(base, path)
    return Path(path)


def _tmp_icerigi(is_tmp):
    return {p.name for p in is_tmp.iterdir()}


def _ilk_video_sirasi_olmayan_log(*_):
    return None


@requires_ffmpeg
def test_gercek_tum_kademeler_yetersiz_yalniz_donen_dosya_kalir(izole_tmp, tmp_path):
    kaynak = _gercek_video(tmp_path / "kaynak.mp4")
    hash_once = sha256_file(kaynak)

    sonuc, idx = media.telegram_limitine_sigdir_kademeli(str(kaynak), lambda *_: None, limit_mb=0.01)

    assert idx == len(media._TELEGRAM_SIKISTIRMA_KADEMELERI) - 1, "en küçük kademe dönmeli"
    assert _tmp_icerigi(izole_tmp) == {Path(sonuc).name}, "yalnız döndürülen dosya kalmalı (ara kopyalar silinmeli)"
    assert sha256_file(kaynak) == hash_once, "orijinal video değişmemeli"


@requires_ffmpeg
def test_gercek_basarili_kademe_ara_kopyalari_temizler(izole_tmp, tmp_path):
    kaynak = _gercek_video(tmp_path / "kaynak.mp4")
    hash_once = sha256_file(kaynak)

    sonuc, idx = media.telegram_limitine_sigdir_kademeli(str(kaynak), lambda *_: None, limit_mb=0.55)

    assert idx == 1, "0.55 MB limitinde 2. kademe (≈0.49 MB) ilk uygun kademe olmalı"
    assert os.path.getsize(sonuc) <= int(0.55 * 1024 * 1024)
    assert _tmp_icerigi(izole_tmp) == {Path(sonuc).name}, "1. kademenin ara kopyası silinmeli"
    assert sha256_file(kaynak) == hash_once


def test_kademe_basarisiz_kismi_cikti_silinir(izole_tmp, tmp_path, monkeypatch):
    kaynak = tmp_path / "kaynak.mp4"
    kaynak.write_bytes(b"x" * (2 * 1024 * 1024))

    def kismi_ve_basarisiz(giris, cikti, log, **_k):
        Path(cikti).write_bytes(b"kismi-cikti")  # ffmpeg yarım çıktı bırakmış gibi
        return False

    monkeypatch.setattr(media, "videoyu_telegram_icin_sikistir", kismi_ve_basarisiz)

    sonuc, idx = media.telegram_limitine_sigdir_kademeli(str(kaynak), lambda *_: None, limit_mb=0.5)

    assert sonuc == str(kaynak) and idx == -1
    assert _tmp_icerigi(izole_tmp) == set(), "başarısız kademelerin kısmi çıktıları silinmeli"
    assert kaynak.read_bytes() == b"x" * (2 * 1024 * 1024)


def test_istisnada_tum_gecici_kopyalar_silinir(izole_tmp, tmp_path, monkeypatch):
    kaynak = tmp_path / "kaynak.mp4"
    kaynak.write_bytes(b"x" * (2 * 1024 * 1024))
    cagri = {"n": 0}

    def yazar_ve_ok(giris, cikti, log, **_k):
        Path(cikti).write_bytes(b"c" * (1024 * 1024))  # limit (0.5 MB) üstü → döngü sürer
        return True

    def ikinci_kademede_patla(yol, log):
        cagri["n"] += 1
        if cagri["n"] == 2:
            raise OSError("beklenmeyen ffprobe hatası")

    monkeypatch.setattr(media, "videoyu_telegram_icin_sikistir", yazar_ve_ok)
    monkeypatch.setattr(media, "medya_raporu", lambda yol, etiket, log: ikinci_kademede_patla(yol, log) or {})

    with pytest.raises(OSError):
        media.telegram_limitine_sigdir_kademeli(str(kaynak), lambda *_: None, limit_mb=0.5)

    assert _tmp_icerigi(izole_tmp) == set(), "istisna durumunda da geçici kopyalar silinmeli"
    assert kaynak.read_bytes() == b"x" * (2 * 1024 * 1024)


@requires_ffmpeg
def test_eszamanli_sikistirmalar_birbirinin_dosyasini_silmez(izole_tmp, tmp_path):
    kaynak_a = _gercek_video(tmp_path / "a.mp4", sure=2)
    kaynak_b = _gercek_video(tmp_path / "b.mp4", sure=2)
    yabanci = izole_tmp / "diger_uygulama_gecici.mp4"
    yabanci.write_bytes(b"baska-uygulama")
    yabanci_sikistirma_benzeri = izole_tmp / "telegram_sikistir_9_zzzzzzzz.mp4"
    yabanci_sikistirma_benzeri.write_bytes(b"baska-is-sikistirma")

    sonuclar = {}
    hatalar = []

    def calistir(ad, kaynak):
        try:
            sonuclar[ad] = media.telegram_limitine_sigdir_kademeli(str(kaynak), lambda *_: None, limit_mb=0.55)
        except Exception as exc:  # pragma: no cover - test iletişimi
            hatalar.append(exc)

    threads = [threading.Thread(target=calistir, args=("a", kaynak_a)),
               threading.Thread(target=calistir, args=("b", kaynak_b))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not hatalar
    yol_a, _ = sonuclar["a"]
    yol_b, _ = sonuclar["b"]
    assert Path(yol_a).is_file() and Path(yol_b).is_file(), "her iş kendi sonucunu korumalı"
    assert _tmp_icerigi(izole_tmp) == {Path(yol_a).name, Path(yol_b).name, yabanci.name, yabanci_sikistirma_benzeri.name}
    assert yabanci.read_bytes() == b"baska-uygulama"


def test_guvenli_temizlik_orijinali_ve_yabanci_dosyayi_silmez(izole_tmp, tmp_path):
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"onayli-final")
    yabanci = izole_tmp / "baska_is.mp4"
    yabanci.write_bytes(b"baska")
    kopya = izole_tmp / "telegram_sikistir_1_abcdef12.mp4"
    kopya.write_bytes(b"gecici")

    worker._guvenli_gecici_kopyayi_sil(orijinal, orijinal, lambda *_: None)
    worker._guvenli_gecici_kopyayi_sil(yabanci, orijinal, lambda *_: None)
    worker._guvenli_gecici_kopyayi_sil(kopya, orijinal, lambda *_: None)

    assert orijinal.read_bytes() == b"onayli-final"
    assert yabanci.exists(), "sıkıştırma öneki taşımayan dosya silinmemeli"
    assert not kopya.exists(), "bu teslimatın sıkıştırma kopyası silinmeli"


@requires_ffmpeg
def test_gercek_413_fallback_ilk_kopyadan_farkli_ve_kucuk(izole_tmp, tmp_path, monkeypatch):
    orijinal = _gercek_video(tmp_path / "final.mp4")
    orijinal_hash = sha256_file(orijinal)
    monkeypatch.setattr(worker, "_telegram_video_limit_mb", lambda: 0.55)
    ledger, telegram = _ledger_ve_telegram(tmp_path, monkeypatch, [_dort_yuz_on_uc(), _basari()])

    worker._send_controlled_final_video(str(orijinal), "açıklama", allow_retry=False, log=lambda *_: None)

    assert len(telegram.posts) == 2
    ilk, ikinci = telegram.posts
    assert ilk["file"] != ikinci["file"], "fallback yeni bir dosya göndermeli"
    assert ikinci["size"] < ilk["size"], f"fallback ({ikinci['size']}) ilk kopyadan ({ilk['size']}) küçük olmalı"
    assert ikinci["size"] <= int(0.55 * 1024 * 1024), "fallback limit içinde olmalı"
    assert ledger.summary()["overall"] == "delivered"
    assert ledger.summary()["assets"]["controlled_final_video"]["parts"]["0"]["attempt"] == 2
    assert sha256_file(orijinal) == orijinal_hash, "orijinal gerçek fallback boyunca değişmemeli"
    assert _tmp_icerigi(izole_tmp) == set(), "gönderim sonrası hiçbir geçici kopya kalmamalı"


@requires_ffmpeg
def test_gercek_413_fallback_ikinci_413_sonrasi_durur_ve_temizler(izole_tmp, tmp_path, monkeypatch):
    orijinal = _gercek_video(tmp_path / "final.mp4")
    orijinal_hash = sha256_file(orijinal)
    monkeypatch.setattr(worker, "_telegram_video_limit_mb", lambda: 0.55)
    ledger, telegram = _ledger_ve_telegram(tmp_path, monkeypatch, [_dort_yuz_on_uc(), _dort_yuz_on_uc()])

    with pytest.raises(pipeline_worker.TelegramDeliveryError):
        worker._send_controlled_final_video(str(orijinal), "açıklama", allow_retry=False, log=lambda *_: None)

    assert len(telegram.posts) == 2, "üçüncü gönderim olmamalı"
    assert ledger.summary()["assets"]["controlled_final_video"]["status"] == "failed_definitive"
    assert sha256_file(orijinal) == orijinal_hash
    assert _tmp_icerigi(izole_tmp) == set(), "hata sonrası geçici kopyalar sızmamalı"


@requires_ffmpeg
def test_fallback_basarisizliginda_dosya_sizintisi_olmaz(izole_tmp, tmp_path, monkeypatch):
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"o" * (2 * 1024 * 1024))
    monkeypatch.setattr(worker, "_telegram_video_limit_mb", lambda: 0.55)
    ledger, telegram = _ledger_ve_telegram(tmp_path, monkeypatch, [_dort_yuz_on_uc()])
    cagri = {"n": 0}

    def ilk_kucuk_sonra_buyuk(giris, cikti, log, **_k):
        cagri["n"] += 1
        # 1. çağrı: limit içinde ilk kopya; sonraki (fallback): ilk kopyadan BÜYÜK
        Path(cikti).write_bytes(b"c" * (400 * 1024 if cagri["n"] == 1 else 450 * 1024))
        return True

    monkeypatch.setattr(media, "videoyu_telegram_icin_sikistir", ilk_kucuk_sonra_buyuk)
    loglar = []

    # P2-5 (PR #55): küçülmeyen yerel fallback kopyası ilk 413'ü maskelemez.
    with pytest.raises(pipeline_worker.TelegramDeliveryError) as hata:
        worker._send_controlled_final_video(
            str(orijinal), "açıklama", allow_retry=False,
            log=lambda *a: loglar.append(" ".join(str(x) for x in a)),
        )
    assert hata.value.status_code == 413
    assert any("yerel sıkıştırma kopyası üretilemedi" in satir and "küçük değil" in satir
               for satir in loglar), loglar

    assert len(telegram.posts) == 1, "küçülmeyen fallback kopyası gönderilmemeli"
    assert _tmp_icerigi(izole_tmp) == set(), "başarısız fallback ve ilk kopya silinmeli"
    assert orijinal.read_bytes() == b"o" * (2 * 1024 * 1024)


@requires_ffmpeg
def test_auto_sikistirma_gercek_dosyada_yalniz_sonucu_birakir(izole_tmp, tmp_path, monkeypatch):
    """AUTO davranışı: aynı dönen dosya, aynı uyarı; yalnızca ara kopyalar temizlenir."""
    orijinal = _gercek_video(tmp_path / "auto_final.mp4")
    orijinal_hash = sha256_file(orijinal)
    monkeypatch.setattr(pipeline_worker, "_telegram_video_limit_mb", lambda: 0.55)
    uyarilar = []

    sonuc = pipeline_worker._telegram_video_boyutunu_dogrula_ve_sikistir(str(orijinal), lambda *_: None, uyarilar)

    assert sonuc != str(orijinal) and Path(sonuc).is_file()
    assert os.path.getsize(sonuc) <= int(0.55 * 1024 * 1024)
    assert _tmp_icerigi(izole_tmp) == {Path(sonuc).name}
    assert sha256_file(orijinal) == orijinal_hash
    assert uyarilar and "otomatik sıkıştırma" in uyarilar[0]


def test_auto_normal_video_sikistirmaya_girmez(izole_tmp, tmp_path, monkeypatch):
    orijinal = tmp_path / "auto_kucuk.mp4"
    orijinal.write_bytes(b"k" * 1024)
    monkeypatch.setattr(pipeline_worker, "_telegram_video_limit_mb", lambda: 45.0)

    def yasak(*_a, **_k):
        raise AssertionError("AUTO normal videoda FFmpeg çağrılmamalı")

    monkeypatch.setattr(media, "videoyu_telegram_icin_sikistir", yasak)

    sonuc = pipeline_worker._telegram_video_boyutunu_dogrula_ve_sikistir(str(orijinal), lambda *_: None, [])

    assert sonuc == str(orijinal)
    assert _tmp_icerigi(izole_tmp) == set(), "normal videoda geçici dosya oluşmamalı"


# --- F) PR #53 düzeltme turu: limit altı orijinal + 413 (gerçek ffmpeg/gerçek dosya) ---

@pytest.fixture
def gercek_limit_alti_video(tmp_path):
    """Varsayılan 45 MB limitinin altında, gerçek bir video (≈4 MB)."""
    return _gercek_video(tmp_path / "limit_alti_final.mp4", sure=3)


@requires_ffmpeg
def test_limit_alti_orijinal_413_200_ikinci_kopya_kucuk_ve_delivered(izole_tmp, tmp_path, monkeypatch, gercek_limit_alti_video):
    orijinal = gercek_limit_alti_video
    hash_once = sha256_file(orijinal)
    ledger, telegram = _ledger_ve_telegram(tmp_path, monkeypatch, [_dort_yuz_on_uc(), _basari()])
    telegram.watch = orijinal
    monkeypatch.delenv("TELEGRAM_VIDEO_MAX_MB", raising=False)
    assert orijinal.stat().st_size < 45 * 1024 * 1024, "senaryo: orijinal limit altında olmalı"

    worker._send_controlled_final_video(str(orijinal), "açıklama", allow_retry=False, log=lambda *_: None)

    assert len(telegram.posts) == 2
    ilk, ikinci = telegram.posts
    assert ilk["file"] == orijinal, "ilk gönderim orijinal dosya olmalı (limit altı, sıkıştırma yok)"
    assert ikinci["file"] != orijinal
    assert ikinci["size"] < ilk["size"], f"ikinci ({ikinci['size']}) ilkinden ({ilk['size']}) küçük olmalı"
    summary = ledger.summary()
    assert summary["overall"] == "delivered"
    assert summary["assets"]["controlled_final_video"]["status"] == "delivered"
    assert telegram.watch_hashes == [hash_once, hash_once]
    assert sha256_file(orijinal) == hash_once, "orijinal video değişmemeli"
    assert _tmp_icerigi(izole_tmp) == set(), "geçici kopya kalmamalı"


@requires_ffmpeg
def test_limit_alti_orijinal_413_413_ucuncu_gonderim_yok_ve_temizlik(izole_tmp, tmp_path, monkeypatch, gercek_limit_alti_video):
    orijinal = gercek_limit_alti_video
    hash_once = sha256_file(orijinal)
    ledger, telegram = _ledger_ve_telegram(tmp_path, monkeypatch, [_dort_yuz_on_uc(), _dort_yuz_on_uc(), _basari()])
    telegram.watch = orijinal

    with pytest.raises(pipeline_worker.TelegramDeliveryError):
        worker._send_controlled_final_video(str(orijinal), "açıklama", allow_retry=False, log=lambda *_: None)

    assert len(telegram.posts) == 2, "tam iki gönderim; üçüncü gönderim olmamalı"
    assert telegram.posts[0]["file"] == orijinal
    assert telegram.posts[1]["file"] != orijinal
    summary = ledger.summary()
    part = summary["assets"]["controlled_final_video"]["parts"]["0"]
    assert part["status"] == "failed_definitive"
    assert part["http_status"] == 413
    assert part["attempt"] == 2
    assert summary["overall"] == "failed"
    assert sha256_file(orijinal) == hash_once, "orijinal video değişmemeli"
    assert _tmp_icerigi(izole_tmp) == set(), "iki 413 sonrası geçici kopyalar silinmeli"


@requires_ffmpeg
def test_stage_e_gercek_akis_413_kurtarma_ve_resume(izole_tmp, tmp_path, monkeypatch, gercek_limit_alti_video):
    """Gerçek Stage E (manifest + ledger + worker.main). Yalnızca render paketi doğrulaması
    (_existing_render_package) taklit edilir; teslimat yolu gerçektir.

    Beklenen sıra:
      Çalıştırma 1: [413, 413]  -> orijinal (attempt 1), fallback (attempt 2), ikisi de 413
      Çalıştırma 2 (resume): [200] -> PR #55/P2-1: 413 alan ilk dosya tekrar
      yüklenmez; defterdeki kalıcı sınırın altındaki kopya tek gönderimde
      başarıyla teslim edilir (attempt 3).
    Her iki çalıştırmanın gönderimleri ayrı ayrı ve toplam olarak doğrulanır.
    """
    orijinal = gercek_limit_alti_video
    hash_once = sha256_file(orijinal)
    ortam = _ManuelEOrtam(tmp_path, monkeypatch, [_dort_yuz_on_uc(), _dort_yuz_on_uc()],
                          video_bytes=orijinal.read_bytes())
    orijinal_kayit = ortam.artifact_kaydi()

    # --- Çalıştırma 1 ---
    with pytest.raises(pipeline_worker.TelegramDeliveryError):
        worker.main()
    calisma1 = ortam.telegram_calismalari[0]
    m1 = ortam.manifest()
    assert m1["status"] == "HATA_KURTARILABILIR"
    assert m1.get("resume_state") == "E_CALISIYOR"
    # main() genel işleyicisi last_error'ı üzerine yazar; 413 nedeni orada görünmelidir.
    assert "413" in str(m1.get("last_error", ""))
    assert m1["artifacts"]["final_video"] == orijinal_kayit, "çalıştırma 1 sonrası artifact kaydı değişmemeli"
    assert len(calisma1.posts) == 2
    assert [p["status"] for p in calisma1.posts] == [413, 413]
    assert [p["attempt"] for p in calisma1.posts] == [1, 2]
    assert calisma1.posts[0]["file"] == ortam.final_video
    assert calisma1.posts[1]["size"] < calisma1.posts[0]["size"]
    assert calisma1.watch_hashes == [hash_once, hash_once], "çalıştırma 1 orijinal hash'i değiştirmemeli"
    ilk_gonderim_boyutu_1 = calisma1.posts[0]["size"]
    ortam_ledger_1 = ortam.ledger.summary()["assets"]["controlled_final_video"]["parts"]["0"]
    assert ortam_ledger_1["status"] == "failed_definitive"
    assert ortam_ledger_1["attempt"] == 2
    assert ortam_ledger_1["http_status"] == 413
    assert ortam.ledger.summary()["overall"] == "failed"

    # --- Çalıştırma 2: kullanıcı yeniden dener (resume) ---
    ortam.store.transition(ortam.session_id, m1["revision"], "E_CALISIYOR")

    def dogrulanmis_paket(flow, session_id, current, log):
        flow.store.transition(session_id, current["revision"], "TESLIM_HAZIR")
        return ortam.final_video, ortam.payload

    monkeypatch.setattr(worker, "_existing_render_package", dogrulanmis_paket)
    ortam.yeni_outcomes([_basari()])
    worker.main()
    calisma2 = ortam.telegram_calismalari[1]

    # Çalıştırma 2 gönderimleri (PR #55/P2-1): KNOWN 413 sınırı defterde
    # kalıcı olduğundan ilk dosya tekrar yüklenmez; tek gönderim, sınırı
    # aşan ilk boyuttan küçük kopyayla yapılır (attempt 3).
    assert [p["status"] for p in calisma2.posts] == [200]
    assert [p["attempt"] for p in calisma2.posts] == [3]
    assert calisma2.posts[0]["file"] != ortam.final_video
    assert calisma2.posts[0]["size"] < ilk_gonderim_boyutu_1, \
        "kurtarma kopyası bilinen 413 alan ilk boyuttan küçük olmalı"
    assert calisma2.watch_hashes == [hash_once], "çalıştırma 2 orijinal hash'i değiştirmemeli"

    # --- Toplam ve son durum: yalnızca son nesneye değil, tüm çalıştırmalara bakılır ---
    assert len(ortam.telegram_calismalari) == 2
    tum = ortam.tum_gonderimler()
    assert len(tum) == 3, "iki çalıştırmanın toplam gönderimi 3 olmalı (413 alan ilk dosya tekrar yüklenmez)"
    assert [(i, p["status"], p["attempt"]) for i, p in tum] == [
        (0, 413, 1), (0, 413, 2), (1, 200, 3),
    ]
    assert sum(1 for _, p in tum if p["status"] == 200) == 1, "yalnızca bir başarılı video gönderimi olmalı"
    assert tum[1][1]["file"] != ortam.final_video and tum[1][1]["file"] is not None
    assert tum[2][1]["size"] < tum[1][1]["size"], \
        "resume kopyası çalıştırma 1'in 413 alan fallback'inden de küçük olmalı"

    m2 = ortam.manifest()
    assert m2["status"] == "TESLIM_EDILDI"
    assert m2["artifacts"]["final_video"] == orijinal_kayit, "çalıştırma 2 sonrası artifact kaydı değişmemeli"
    summary = ortam.ledger.summary()
    assert summary["overall"] == "delivered"
    part = summary["assets"]["controlled_final_video"]["parts"]["0"]
    assert part["status"] == "delivered"
    assert part["attempt"] == 3
    assert part["http_status"] == 200
    assert part["rejected_size_bytes"] == tum[1][1]["size"]

    # Orijinal artifact: kaynak dosya hash'i iki çalıştırma boyunca korunur.
    # TESLIM_EDILDI sonrası mevcut cleanup_media oturum medyasını bilerek siler (değiştirilmedi).
    assert sha256_file(orijinal) == hash_once
    assert _tmp_icerigi(izole_tmp) == set(), "iki çalıştırma sonrası geçici kopya kalmamalı"


@requires_ffmpeg
def test_p2_1_resume_ayni_413_alan_ilk_dosyayi_tekrar_yuklemez(izole_tmp, tmp_path, monkeypatch, gercek_limit_alti_video):
    """PR #55/P2-1 düzeltmesi: resume, bilinen 413 boyutunu tekrar yüklemez.

    Çalıştırma 1 deftere en küçük reddedilen boyutu kalıcı yazar; çalıştırma
    2 yalnız o sınırın altındaki tek kopyayı dener.
    """
    orijinal = gercek_limit_alti_video
    ortam = _ManuelEOrtam(tmp_path, monkeypatch, [_dort_yuz_on_uc(), _dort_yuz_on_uc()],
                          video_bytes=orijinal.read_bytes())
    with pytest.raises(pipeline_worker.TelegramDeliveryError):
        worker.main()
    ilk_run_boyut = ortam.telegram.posts[0]["size"]
    m1 = ortam.manifest()
    ortam.store.transition(ortam.session_id, m1["revision"], "E_CALISIYOR")
    monkeypatch.setattr(worker, "_existing_render_package",
                        lambda flow, sid, cur, log: (flow.store.transition(sid, cur["revision"], "TESLIM_HAZIR") and None) or (ortam.final_video, ortam.payload))
    ortam.yeni_outcomes([_dort_yuz_on_uc(), _dort_yuz_on_uc()])
    with pytest.raises(pipeline_worker.TelegramDeliveryError):
        worker.main()
    assert ilk_run_boyut not in [p["size"] for p in ortam.telegram.posts], \
        "bilinen 413 alan ilk dosya yeniden yüklenmemeli"
    assert len(ortam.telegram.posts) == 1, "resume yalnız sınır altı tek kopyayı denemeli"
    assert ortam.telegram.posts[0]["size"] < ilk_run_boyut
    part = ortam.ledger.summary()["assets"]["controlled_final_video"]["parts"]["0"]
    assert part["rejected_size_bytes"] == ortam.telegram.posts[0]["size"]


# --- G) PR #55: P2-3 timeout/connection, P2-4 kademe başlangıcı, P2-5 ayrımı ---

def _istemci_hatasi(tip):
    return tip("sahte istemci hatası")


@pytest.mark.parametrize("tip", [
    pipeline_worker.requests.ReadTimeout,
    pipeline_worker.requests.ConnectionError,
])
def test_p2_3_stage_e_timeout_ve_connection_belirsiz_ve_cift_gonderim_yok(tmp_path, monkeypatch, tip):
    """P2-3: istemci hatasında ledger ambiguous, manifest TESLIM_BELIRSIZ ve
    yeniden denemede video tekrar gönderilmez (çift teslimat koruması)."""
    ortam = _ManuelEOrtam(tmp_path, monkeypatch, [_istemci_hatasi(tip)])
    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", _kademeli(_sahte_sikistirma([])))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(ortam.final_video, 10.0, 10.0))

    with pytest.raises(tip):
        worker.main()

    assert ortam.manifest()["status"] == "TESLIM_BELIRSIZ"
    parca = ortam.ledger.summary()["assets"]["controlled_final_video"]["parts"]["0"]
    assert parca["status"] == "ambiguous"
    assert parca["attempt"] == 1
    assert len(ortam.telegram.posts) == 1

    ortam.yeni_outcomes([_basari()])
    with pytest.raises(Exception):
        worker.main()
    assert ortam.telegram.posts == [], "belirsiz sonuçta çift gönderim yapılmamalı"
    assert ortam.manifest()["status"] == "TESLIM_BELIRSIZ"


def test_p2_3_fallback_gonderiminde_timeout_temizligi_ve_belirsiz(tmp_path, monkeypatch):
    """Fallback gönderimi timeout olursa kopyalar silinir, durum belirsiz kalır."""
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"o" * 20000)
    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", _kademeli(_sahte_sikistirma([])))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(orijinal, 10.0, 10.0))
    ledger, telegram = _ledger_ve_telegram(
        tmp_path, monkeypatch,
        [_dort_yuz_on_uc(), _istemci_hatasi(pipeline_worker.requests.ReadTimeout)],
    )

    with pytest.raises(pipeline_worker.requests.ReadTimeout):
        worker._send_controlled_final_video(
            str(orijinal), "açıklama", allow_retry=False, log=lambda *_: None,
        )

    assert len(telegram.posts) == 2, "413 sonrası tek fallback denenmeli; timeout sonrası üçüncü gönderim yok"
    parca = ledger.summary()["assets"]["controlled_final_video"]["parts"]["0"]
    assert parca["status"] == "ambiguous" and parca["attempt"] == 2
    # Fallback kopyası silinir; onaylı orijinal (ilk gönderim dosyası) korunur.
    assert not telegram.posts[1]["file"].exists()
    assert telegram.posts[0]["file"] == orijinal and orijinal.is_file()


def test_p2_4_fallback_orijinalden_ilk_kademeden_baslar(tmp_path, monkeypatch):
    """P2-4: fallback sıkıştırma, önceki denemenin kopyasından değil onaylı
    orijinal dosyadan ve ilk kademeden (baslangic=0) başlar; hedef ilk
    gönderim boyutunun bir bayt altıdır."""
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"orijinal-video")
    kayit = []
    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", _kademeli(_sahte_sikistirma(kayit)))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(orijinal, 60.0, 40.0))
    _ledger_ve_telegram(tmp_path, monkeypatch, [_dort_yuz_on_uc(), _basari()])

    worker._send_controlled_final_video(
        str(orijinal), "açıklama", allow_retry=False, log=lambda *_: None,
    )

    assert len(kayit) == 2
    assert kayit[0]["src"] == str(orijinal), "ön sıkıştırma orijinalden başlamalı"
    assert kayit[1]["src"] == str(orijinal), \
        "fallback önceki denemenin kopyasından değil orijinalden başlamalı"
    assert kayit[1]["baslangic"] == 0, "fallback ilk kademeden başlamalı"
    # İlk gönderim dosyası sahte sıkıştırmanın ilk çıktısıdır: (4-0)*20000 bayt.
    assert kayit[1]["hedef"] == (4 * 20000) - 1


def test_p2_5_yerel_sikistirma_oserror_413_gibi_gosterilmez(tmp_path, monkeypatch):
    """P2-5: gönderim öncesi yerel sıkıştırma OSError verirse hiç gönderim
    yapılmaz; hata yerel hata olarak kalır (Telegram 413 değildir)."""
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"orijinal-video")

    def patlayan(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", patlayan)
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(orijinal, 60.0, 40.0))
    _ledger, telegram = _ledger_ve_telegram(tmp_path, monkeypatch, [_basari()])

    with pytest.raises(OSError):
        worker._send_controlled_final_video(
            str(orijinal), "açıklama", allow_retry=False, log=lambda *_: None,
        )
    assert telegram.posts == []


def test_p2_5_stage_e_yerel_hata_last_error_413_iceremez(tmp_path, monkeypatch):
    ortam = _ManuelEOrtam(tmp_path, monkeypatch, [_basari()])
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(ortam.final_video, 60.0, 40.0))

    def patlayan(*_a, **_k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(media, "telegram_limitine_sigdir_kademeli", patlayan)

    with pytest.raises(OSError):
        worker.main()

    manifest = ortam.manifest()
    assert manifest["status"] == "HATA_KURTARILABILIR"
    assert "413" not in str(manifest.get("last_error") or "")
    assert ortam.telegram.posts == []


@pytest.mark.parametrize("ilk_bayt", [0, 1, 4096])
def test_fallback_cok_kucuk_ilk_dosyada_kesinlikle_sikistirmaz_ve_yuklemez(izole_tmp, tmp_path, monkeypatch, ilk_bayt):
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"o" * (2 * 1024 * 1024))
    monkeypatch.setattr(worker, "_telegram_video_limit_mb", lambda: 45.0)

    def yasak(*_a, **_k):
        raise AssertionError("çok küçük ilk dosyada FFmpeg/sıkıştırma çağrılmamalı")

    monkeypatch.setattr(media, "videoyu_telegram_icin_sikistir", yasak)

    with pytest.raises(RuntimeError, match="çok küçük|aynı dosya yeniden gönderilmedi"):
        worker._manuel_413_fallback_kopyasi(orijinal, ilk_bayt, lambda *_: None)
    assert orijinal.read_bytes() == b"o" * (2 * 1024 * 1024)
    assert _tmp_icerigi(izole_tmp) == set()
