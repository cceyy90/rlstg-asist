"""PR #51 — disk/inode güvenlik rezervi ve geçici klasör temizliği testleri.

Kapsam:
  * core.disk_guard: rezerv hesabı, disk/inode eşikleri, ölçüm hatasında fail-open.
  * telegram.vds_bot: yeni iş başlamadan yapılan kontrol (engel/izin), ölçüm hatası,
    sahipsiz onaylı kapak klasörü temizliği.
  * core.pipeline: kapak + altyazı klasörlerinin tek güvenli cleanup kapsamı
    (normal tamamlanma, render hatası, beklenmeyen istisna).
"""
import os
import sys
import time
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456789:test-only-token-value")
os.environ.setdefault("GEMINI_API_KEY", "test-only-not-a-real-key")

from core import disk_guard  # noqa: E402
from core.session_manifest import SessionManifestStore  # noqa: E402
from telegram import vds_bot  # noqa: E402

GIB = 1024 ** 3


class _Statvfs:
    """os.statvfs sonucunun test karşılığı (40 GiB VDS ölçümü temel alınır)."""

    def __init__(self, blok=4096, toplam_blok=int(40.23 * GIB / 4096),
                 bos_blok=int(30.43 * GIB / 4096),
                 toplam_inode=2_600_000, bos_inode=2_400_000):
        self.f_bsize = blok
        self.f_frsize = blok
        self.f_blocks = toplam_blok
        self.f_bfree = bos_blok
        self.f_bavail = bos_blok
        self.f_files = toplam_inode
        self.f_ffree = bos_inode
        self.f_favail = bos_inode


# --- core.disk_guard ------------------------------------------------------

def test_rezerv_vds_kapasitesine_gore_oransal(tmp_path):
    """40 GiB toplam / 30 GiB boş: rezerv ~%8 (3,2 GiB) ve inode ~%2 olmalı."""
    durum = disk_guard.kapasite_durumu(tmp_path, olc=lambda _yol: _Statvfs())
    assert durum.olculemedi is False
    assert durum.toplam_byte == pytest.approx(40.23 * GIB, rel=1e-3)
    assert durum.rezerv_byte == pytest.approx(0.08 * durum.toplam_byte, rel=0.01)
    assert durum.rezerv_byte >= 3 * GIB, "rezerv tek bir Reels işini rahatça kapsamalı"
    assert durum.rezerv_inode == int(2_600_000 * 0.02)
    assert durum.yeterli is True


def test_disk_rezervin_altinda_engellenir(tmp_path):
    durum_blocked = disk_guard.kapasite_durumu(
        tmp_path, olc=lambda _yol: _Statvfs(bos_blok=int(1 * GIB / 4096)),
    )
    assert durum_blocked.disk_yetersiz is True
    assert durum_blocked.inode_yetersiz is False
    assert durum_blocked.yeterli is False
    mesaj = disk_guard.engel_mesaji(durum_blocked)
    assert "boş disk alanı" in mesaj and "güvenlik rezervi" in mesaj
    assert "Çalışan işler durdurulmadı" in mesaj


def test_inode_rezervin_altinda_engellenir(tmp_path):
    durum = disk_guard.kapasite_durumu(tmp_path, olc=lambda _yol: _Statvfs(bos_inode=10))
    assert durum.disk_yetersiz is False, "disk bol; engel inode olmalı"
    assert durum.inode_yetersiz is True
    assert durum.yeterli is False
    assert "boş inode" in disk_guard.engel_mesaji(durum)


def test_olcum_hatasi_fail_open(tmp_path):
    """Disk ölçülemezse üretim sebepsiz yere durdurulmamalı."""
    def patlat(_yol):
        raise OSError(5, "Input/output error")

    durum = disk_guard.kapasite_durumu(tmp_path, olc=patlat)
    assert durum.olculemedi is True
    assert durum.yeterli is True
    assert "OSError" in durum.hata


def test_inode_bildirmeyen_dosya_sistemi_inode_kontrolunu_atlar(tmp_path):
    stat = _Statvfs(toplam_inode=0, bos_inode=0)
    durum = disk_guard.kapasite_durumu(tmp_path, olc=lambda _yol: stat)
    assert durum.inode_yetersiz is False
    assert durum.yeterli is True


def test_ayni_aygittaki_yollar_tek_kez_olculur(tmp_path):
    cagrilar = []

    def olc(yol):
        cagrilar.append(yol)
        return _Statvfs()

    durumlar = disk_guard.kapasite_kontrolu([tmp_path, tmp_path / "alt"], olc=olc)
    assert len(cagrilar) == 1, "aynı dosya sistemi iki kez ölçülmemeli (hız)"
    assert len(durumlar) == 1 and durumlar[0].yeterli


def test_rezerv_ortam_degiskeniyle_sabitlenebilir(tmp_path, monkeypatch):
    monkeypatch.setenv("RLSTG_DISK_REZERV_BAYT", "0")
    durum = disk_guard.kapasite_durumu(
        tmp_path, olc=lambda _yol: _Statvfs(bos_blok=int(1 * GIB / 4096)),
    )
    assert durum.rezerv_byte == 0
    assert durum.disk_yetersiz is False


def test_engelleyen_ilk_yetersiz_durumu_doner(tmp_path):
    iyi = disk_guard.kapasite_durumu(tmp_path, olc=lambda _yol: _Statvfs())
    kotu = disk_guard.kapasite_durumu(tmp_path, olc=lambda _yol: _Statvfs(bos_inode=1))
    assert disk_guard.engelleyen([iyi]) is None
    assert disk_guard.engelleyen([iyi, kotu]) is kotu


# --- telegram.vds_bot: üretim başlamadan önceki kontrol -------------------

def _yeterli_durum():
    return disk_guard.KapasiteDurumu(
        yol="/tmp", bos_byte=30 * GIB, toplam_byte=40 * GIB,
        bos_inode=2_400_000, toplam_inode=2_600_000,
        rezerv_byte=3 * GIB, rezerv_inode=52_000,
    )


def _gorev_kos(monkeypatch, tmp_path, durumlar, mod="AUTO"):
    """_scheduled_task_run'ı sahte scheduler/payload ile çalıştırır."""
    kayit = {"calisti": [], "mesajlar": [], "silinen": [], "birakilan": [], "tamamlanan": []}

    class Scheduler:
        def renew(self, *_a, **_k):
            return None

        def release(self, *args, **kwargs):
            kayit["birakilan"].append((args, kwargs))

        def complete(self, *args, **_kwargs):
            kayit["tamamlanan"].append(args)

    class Payloads:
        def get(self, _task_id):
            return {"chat_id": 42, "update_id": "51", "type": "text",
                    "text": "örnek", "tone": "dengeli", "progress_message_id": 9}

        def delete(self, _task_id):
            return None

    monkeypatch.setattr(vds_bot, "TASK_QUEUE_ROOT", tmp_path)
    monkeypatch.setattr(vds_bot, "SCHEDULER_HEARTBEAT_SECONDS", 60)
    monkeypatch.setattr(vds_bot.disk_guard, "kapasite_kontrolu", lambda _yollar: tuple(durumlar))
    monkeypatch.setattr(vds_bot, "job_calistir",
                        lambda _job, lease_context=None: kayit["calisti"].append(lease_context) or 0)
    monkeypatch.setattr(vds_bot, "send",
                        lambda _chat, text, **_k: kayit["mesajlar"].append(text) or {"message_id": 999})
    monkeypatch.setattr(vds_bot, "_controlled_store",
                        lambda: SessionManifestStore(tmp_path / "oturumlar"))
    monkeypatch.setattr(vds_bot, "delete_message", lambda _chat, _mid: kayit["silinen"].append(_mid))

    vds_bot._scheduled_task_run(
        {"task_id": "tg_auto_42_51", "chat_id": "42", "lease_token": "lease", "mode": mod},
        Scheduler(), Payloads(), "worker",
    )
    return kayit


def test_disk_yeterliyken_uretim_devam_eder(monkeypatch, tmp_path):
    kayit = _gorev_kos(monkeypatch, tmp_path, [_yeterli_durum()])
    assert kayit["calisti"], "rezerv yeterliyken iş başlatılmalı"
    assert not any("güvenli biçimde başlatılmadı" in m for m in kayit["mesajlar"])
    assert all(
        kwargs.get("error") != "capacity_reserve_blocked"
        for _args, kwargs in kayit["birakilan"]
    ), "üretim kapasite rezervi nedeniyle bırakılmamalı"


def test_disk_rezerv_altinda_yeni_is_guvenli_bicimde_engellenir(monkeypatch, tmp_path):
    engelli = disk_guard.KapasiteDurumu(
        yol="/tmp", bos_byte=1 * GIB, toplam_byte=40 * GIB,
        bos_inode=2_400_000, toplam_inode=2_600_000,
        rezerv_byte=3 * GIB, rezerv_inode=52_000,
    )
    kayit = _gorev_kos(monkeypatch, tmp_path, [engelli])
    assert kayit["calisti"] == [], "rezerv altında yeni iş başlatılmamalı"
    assert len(kayit["mesajlar"]) == 1
    assert "boş disk alanı" in kayit["mesajlar"][0]
    assert kayit["silinen"] == [9], "seçim/ilerleme mesajı temizlenmeli"
    assert kayit["tamamlanan"] == []
    assert kayit["birakilan"][0][1]["retry"] is False
    assert kayit["birakilan"][0][1]["error"] == "capacity_reserve_blocked"


def test_inode_rezerv_altinda_yeni_is_guvenli_bicimde_engellenir(monkeypatch, tmp_path):
    engelli = disk_guard.KapasiteDurumu(
        yol="/tmp", bos_byte=30 * GIB, toplam_byte=40 * GIB,
        bos_inode=100, toplam_inode=2_600_000,
        rezerv_byte=3 * GIB, rezerv_inode=52_000,
    )
    kayit = _gorev_kos(monkeypatch, tmp_path, [engelli])
    assert kayit["calisti"] == []
    assert "boş inode" in kayit["mesajlar"][0]
    assert kayit["birakilan"][0][1]["retry"] is False


def test_oturumsuz_manuel_gorevde_kapasite_engeli_kurtarma_vaat_etmez(monkeypatch, tmp_path):
    """B-03: oturum henüz yoksa 'onaylar korundu' denmez; yeniden gönderim istenir."""
    engelli = disk_guard.KapasiteDurumu(
        yol="/tmp", bos_byte=1 * GIB, toplam_byte=40 * GIB,
        bos_inode=2_400_000, toplam_inode=2_600_000,
        rezerv_byte=3 * GIB, rezerv_inode=52_000,
    )
    kayit = _gorev_kos(monkeypatch, tmp_path, [engelli], mod="MANUEL")
    mesaj = kayit["mesajlar"][0]
    assert kayit["calisti"] == [], "rezerv altında MANUEL aşama da başlatılmamalı"
    assert "Kontrollü oturum ve önceki onayların korundu" not in mesaj
    assert "henüz kontrollü oturum oluşmadı" in mesaj
    assert "yeniden göndermen gerekir" in mesaj
    assert kayit["birakilan"][0][1]["error"] == "capacity_reserve_blocked"


def test_kapasite_olculemezse_uretim_devam_eder(monkeypatch, tmp_path):
    olculemeyen = disk_guard.KapasiteDurumu(yol="/tmp", olculemedi=True, hata="OSError: boom")
    kayit = _gorev_kos(monkeypatch, tmp_path, [olculemeyen])
    assert kayit["calisti"], "ölçüm yapılamazsa üretim sebepsiz yere engellenmemeli"
    assert all(
        kwargs.get("error") != "capacity_reserve_blocked"
        for _args, kwargs in kayit["birakilan"]
    ), "ölçüm hatası üretimi engellememeli"


def test_kapasite_kontrolu_statvfs_hatasinda_engel_uretmez(monkeypatch):
    """._kapasite_engeli: statvfs patlarsa None döner (fail-open)."""
    def patlat(_yol):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(disk_guard.os, "statvfs", patlat)
    assert vds_bot._kapasite_engeli() is None


def test_kapasite_kontrolu_gercek_olcumde_mesaj_uretmez():
    """Gerçek VDS/CI diskinde (bol alan) kontrol üretimi engellemez."""
    assert vds_bot._kapasite_engeli() is None


# --- Sahipsiz onaylı kapak klasörleri -------------------------------------

def _yaslandir(yol, saniye):
    zaman = time.time() - saniye
    os.utime(yol, (zaman, zaman))


def test_sahipsiz_onayli_kapak_klasoru_yas_siniriyla_temizlenir(monkeypatch, tmp_path):
    eski = tmp_path / f"{vds_bot.ONAYLI_KAPAK_ONEKI}eski"
    eski.mkdir()
    eski_dosya = eski / "kapak.jpg"
    eski_dosya.write_bytes(b"x")
    _yaslandir(eski_dosya, vds_bot.JOB_TIMEOUT_SECONDS * 3)
    _yaslandir(eski, vds_bot.JOB_TIMEOUT_SECONDS * 3)
    taze = tmp_path / f"{vds_bot.ONAYLI_KAPAK_ONEKI}taze"
    taze.mkdir()
    yabanci = tmp_path / "baska_uygulama_tmp"
    yabanci.mkdir()
    _yaslandir(yabanci, vds_bot.JOB_TIMEOUT_SECONDS * 3)

    monkeypatch.setattr(vds_bot.tempfile, "gettempdir", lambda: str(tmp_path))
    silinen = vds_bot._eski_onayli_kapak_klasorlerini_temizle()

    assert silinen == [eski.name]
    assert not eski.exists()
    assert taze.exists(), "taze klasör (aktif render) korunmalı"
    assert yabanci.exists(), "başka uygulamanın klasörüne dokunulmamalı"


def test_gunluk_temizlik_onayli_kapak_klasorlerini_de_tarar(monkeypatch):
    cagrilar = []
    monkeypatch.setattr(vds_bot, "_eski_is_klasorlerini_temizle",
                        lambda log_ekle=None, simdi=None: cagrilar.append("is") or [])
    monkeypatch.setattr(vds_bot, "_eski_orijinal_videolari_temizle",
                        lambda log_ekle=None, simdi=None: cagrilar.append("orijinal") or [])
    monkeypatch.setattr(vds_bot, "_eski_onayli_kapak_klasorlerini_temizle",
                        lambda log_ekle=None, simdi=None: cagrilar.append("kapak") or [])
    monkeypatch.setattr(vds_bot, "_eski_kalici_gorevleri_temizle",
                        lambda log_ekle=None: cagrilar.append("gorev") or 0)
    vds_bot._gerekirse_gecici_temizlik_yap(0.0, simdi=1_000_000.0)
    assert cagrilar == ["is", "orijinal", "kapak", "gorev"]


# --- core.pipeline: kapak + altyazı klasörleri ----------------------------

class _SahteMod:
    def result(self, *a, **k):
        return {}


def _pipeline_kos(tmp_path, monkeypatch, render_hatasi=None):
    """Kapak + altyazı klasörlerini açan minimum pipeline akışı."""
    from core import pipeline as pl

    wav = tmp_path / "tts.wav"
    wav.write_bytes(b"RIFF" + b"0" * 200)
    orijinal = str(tmp_path / "giris.mp4")

    acilan: list[str] = []

    def sahte_mkdtemp(prefix="", **_kwargs):
        yol = tmp_path / f"{prefix}{uuid.uuid4().hex[:8]}"
        yol.mkdir()
        acilan.append(str(yol))
        return str(yol)

    def sahte_kapak(*_a, **_k):
        return {"kapak_jpg": str(tmp_path / "kapak.jpg"), "katman_png": str(tmp_path / "katman.png"),
                "genislik": 1080, "yukseklik": 1920}

    def sahte_render(*_a, **_k):
        if render_hatasi is not None:
            raise render_hatasi
        return True

    qa_donus = ({}, "m", {}, {}, True, None, "DUO", str(wav), {}, {},
                {"overall": "PASS"}, 0, "m", "m", True)
    with patch.object(pl, "_resolve_video_duration_strict", return_value=30.0), \
         patch.object(pl, "_forensic_analiz_calistir", return_value=({}, "m")), \
         patch.object(pl, "_research_calistir", return_value=({}, "m")), \
         patch.object(pl, "_editorial_calistir", return_value=({}, "m")), \
         patch.object(pl, "_anlatim_modu_arka_planda", return_value=_SahteMod()), \
         patch.object(pl, "_qa_regeneration_loop", return_value=qa_donus), \
         patch.object(pl, "_kapak_basligini_sec_ve_uygula", side_effect=lambda *a, **k: {}), \
         patch.object(pl, "KAPAK_AKTIF", True), \
         patch.object(pl, "ALTYAZI_AKTIF", True), \
         patch.object(pl, "kapak_hazirla", side_effect=sahte_kapak), \
         patch.object(pl, "altyazi_hazirla", return_value={"ass": "x"}), \
         patch.object(pl, "altyazi_filtresi", return_value=None), \
         patch.object(pl, "video_ve_sesi_birlestir", side_effect=sahte_render), \
         patch.object(pl.tempfile, "mkdtemp", side_effect=sahte_mkdtemp):
        pl.pipeline_calistir(
            router=object(), video_bytes=b"ANALIZ", mime_type="video/mp4",
            temp_input_video=orijinal, video_analiz_notlari="", metin_uretim_notlari="",
            sure_saniye=30, icerik_tonu="dengeli", secilen_ses_ingilizce="Autonoe",
            log_ekle=lambda m: None, dikey_kompozisyon=True,
        )
    kapak_klasorleri = [y for y in acilan if Path(y).name.startswith("kapak_")]
    altyazi_klasorleri = [y for y in acilan if Path(y).name.startswith("altyazi_")]
    return kapak_klasorleri, altyazi_klasorleri


def test_kapak_ve_altyazi_klasoru_normal_tamamlanmada_silinir(tmp_path, monkeypatch):
    kapak, altyazi = _pipeline_kos(tmp_path, monkeypatch)
    assert len(kapak) == 1 and len(altyazi) == 1, "iki geçici klasör de açılmalı"
    assert not Path(kapak[0]).exists(), "normal tamamlanmada kapak klasörü silinmeli"
    assert not Path(altyazi[0]).exists(), "altyazı klasörü mevcut davranışını korumalı"


def test_kapak_ve_altyazi_klasoru_render_hatasindan_sonra_silinir(tmp_path, monkeypatch):
    with pytest.raises(RuntimeError):
        _pipeline_kos(tmp_path, monkeypatch, render_hatasi=RuntimeError("beklenmeyen render hatası"))
    kalan = [p for p in tmp_path.iterdir() if p.is_dir()]
    assert [p.name for p in kalan if p.name.startswith(("kapak_", "altyazi_"))] == [], \
        f"istisnada geçici klasör kalmamalı: {[p.name for p in kalan]}"
