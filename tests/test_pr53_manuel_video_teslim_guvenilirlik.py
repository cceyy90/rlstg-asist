"""PR #53 — MANUEL final video teslimat güvenilirliği (N1 P1).

MANUEL Stage E, onaylı final videoyu Telegram'a göndermeden önce yapılandırılmış
güvenli limite göre kontrol eder; limit üstünde yalnızca teslimat için işe özel
geçici kopya üretir, 413 durumunda aynı teslimat kimliğiyle tek kez ek
sıkıştırma dener. Onaylı orijinal artifact ve manifest kaydı hiçbir koşulda
değişmez; teslimat defteri idempotency'si ve kısmi teslimat davranışı korunur.
AUTO kodu bu PR'de değişmez.
"""
import json
import os
import sys
import tempfile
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

    def __init__(self, outcomes, watch=None):
        self.outcomes = list(outcomes)
        self.posts = []
        self.watch = Path(watch) if watch else None
        # Her HTTP çağrısı anında orijinal artifact'ın SHA256'sı kaydedilir.
        self.watch_hashes = []

    def post(self, url, data=None, files=None, timeout=None):
        index = len(self.posts)
        video = (files or {}).get("video")
        if self.watch is not None and self.watch.is_file():
            self.watch_hashes.append(sha256_file(self.watch))
        self.posts.append({
            "url": url,
            "data": data,
            "file": Path(video[1].name) if video else None,
        })
        outcome = self.outcomes[min(index, len(self.outcomes) - 1)] if self.outcomes else _basari()
        if isinstance(outcome, Exception):
            raise outcome
        return _Response(**outcome)


def _sahte_boyut(orijinal, orijinal_mb, kopya_mb):
    def boyut(dosya_yolu):
        return orijinal_mb if str(dosya_yolu) == str(orijinal) else kopya_mb
    return boyut


def _sahte_sikistirma(kayit):
    """Gerçek mekanizmayla aynı kaydı (kaynak + limit) tutar ve işe özel kopya üretir."""

    def sikistir(video_yolu, log_ekle, limit_mb=None):
        kayit.append({"src": str(video_yolu), "limit_mb": limit_mb})
        hedef = Path(tempfile.gettempdir()) / f"pr53_teslim_{uuid.uuid4().hex[:8]}.mp4"
        hedef.write_bytes(b"compressed-video")
        return str(hedef)

    return sikistir


# --- A) Boyut kararı -------------------------------------------------------

def test_limit_alti_video_sikistirma_cagrilmaz(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_VIDEO_MAX_MB", raising=False)
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"kucuk-video")
    monkeypatch.setattr(media, "dosya_boyutu_mb", lambda _p: 10.0)

    def yasak(*_args, **_kwargs):
        raise AssertionError("Limit altı video sıkıştırılmamalı")

    monkeypatch.setattr(media, "telegram_limitine_sigdir", yasak)

    assert worker._manuel_guvenli_teslim_kopyasi(orijinal, lambda *_: None) == orijinal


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

    monkeypatch.setattr(media, "telegram_limitine_sigdir", sikistir)
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(orijinal, 60.0, 40.0))

    sonuc = worker._manuel_guvenli_teslim_kopyasi(orijinal, lambda *_: None)

    assert sonuc == kopya
    assert kayit == [{"src": str(orijinal), "limit_mb": LIMIT_MB}]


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
    monkeypatch.setattr(media, "telegram_limitine_sigdir", lambda src, log, limit_mb=None: str(orijinal))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(orijinal, 60.0, 40.0))

    with pytest.raises(RuntimeError, match="geçici kopya üretilemedi"):
        worker._manuel_guvenli_teslim_kopyasi(orijinal, lambda *_: None)


def test_sikistirilmis_kopya_hala_buyuk_gonderim_engellendi(tmp_path, monkeypatch):
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"buyuk-video")
    kopya = tmp_path / "kopya.mp4"
    kopya.write_bytes(b"hala-buyuk")
    monkeypatch.setattr(media, "telegram_limitine_sigdir", lambda *_a, **_k: str(kopya))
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
    monkeypatch.setattr(media, "telegram_limitine_sigdir", _sahte_sikistirma(kayit))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(orijinal, 60.0, 40.0))
    ledger, telegram = _ledger_ve_telegram(tmp_path, monkeypatch, [_basari()])

    worker._send_controlled_final_video(
        str(orijinal), "açıklama", allow_retry=False, log=lambda *_: None,
    )

    assert len(telegram.posts) == 1
    assert telegram.posts[0]["file"] != orijinal
    assert kayit == [{"src": str(orijinal), "limit_mb": LIMIT_MB}]
    assert ledger.summary()["overall"] == "delivered"
    assert ledger.summary()["assets"]["controlled_final_video"]["status"] == "delivered"
    assert sha256_file(orijinal) == orijinal_hash
    assert not telegram.posts[0]["file"].exists(), "geçici kopya gönderim bitince temizlenmeli"


def test_ilk_gonderim_413_kontrollu_fallback_delivered(tmp_path, monkeypatch):
    orijinal = tmp_path / "final.mp4"
    orijinal.write_bytes(b"orijinal-video")
    monkeypatch.setattr(media, "telegram_limitine_sigdir", _sahte_sikistirma([]))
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
    monkeypatch.setattr(media, "telegram_limitine_sigdir", _sahte_sikistirma([]))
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
    monkeypatch.setattr(media, "telegram_limitine_sigdir", lambda src, log, limit_mb=None: str(orijinal))
    monkeypatch.setattr(media, "dosya_boyutu_mb", _sahte_boyut(orijinal, 10.0, 10.0))
    ledger, telegram = _ledger_ve_telegram(tmp_path, monkeypatch, [_dort_yuz_on_uc()])

    with pytest.raises(RuntimeError, match="aynı dosya yeniden gönderilmedi"):
        worker._send_controlled_final_video(
            str(orijinal), "açıklama", allow_retry=False, log=lambda *_: None,
        )

    assert len(telegram.posts) == 1, "yeni kopya üretilemezse aynı dosya yeniden gönderilmez"
    assert ledger.summary()["assets"]["controlled_final_video"]["status"] == "failed_definitive"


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

    def yeni_outcomes(self, outcomes):
        self.telegram = _Telegram(outcomes, watch=self.final_video)
        self._monkeypatch.setattr(pipeline_worker.requests, "post", self.telegram.post)
        return self.telegram

    def manifest(self):
        return self.store.read(self.session_id)

    def artifact_kaydi(self):
        return dict((self.manifest().get("artifacts") or {}).get("final_video") or {})


def test_stage_e_buyuk_video_kopya_ile_gonderilir_ve_artifact_korunur(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_VIDEO_MAX_MB", raising=False)
    ortam = _ManuelEOrtam(tmp_path, monkeypatch, [_basari()])
    monkeypatch.setattr(media, "telegram_limitine_sigdir", _sahte_sikistirma([]))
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
    monkeypatch.setattr(media, "telegram_limitine_sigdir", _sahte_sikistirma([]))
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
    monkeypatch.setattr(media, "telegram_limitine_sigdir", _sahte_sikistirma([]))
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
    monkeypatch.setattr(media, "telegram_limitine_sigdir", _sahte_sikistirma([]))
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
    monkeypatch.setattr(media, "telegram_limitine_sigdir", lambda src, log, limit_mb=None: str(ortam.final_video))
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
