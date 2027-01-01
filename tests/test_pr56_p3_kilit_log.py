"""PR #56 / Revizyon 4 — P3-4: log hatası ağır render kilidini TAKILI bırakmaz.

Claude bulgusu: kilit hatası sırasında ``log()`` da hata verirse süreç içi kilit
serbest bırakılmayabiliyordu (``acquire()`` içinde ``_flock_al()`` istisna
atınca ``self._ic`` tutulu kalıyordu; sonraki hiçbir ağır render kilidi
alamıyordu).

Düzeltme:
  * ``_uyar()`` loglama hatasını yutar (karar zaten verilmiştir),
  * ``acquire()`` beklenmeyen istisnada süreç içi kilidi SERBEST BIRAKIR ve
    fail-closed ``False`` döner,
  * ``release()`` zaten her koşulda serbest bırakır.
"""
import threading


from telegram import vds_bot


def test_log_hatasi_kilit_kararini_bozmaz(tmp_path, monkeypatch):
    """Kilit açma hatası + log hatası: kilit alınmaz, ama TAKILI da kalmaz."""
    engel = tmp_path / "kilit-yolu"
    engel.mkdir()  # kilit "dosyası" bir dizin: os.open → IsADirectoryError
    kilit = vds_bot._AgirRenderKilidi(engel)

    def patlat(*_a, **_k):
        raise RuntimeError("log altyapısı bozuk")

    monkeypatch.setattr(vds_bot, "log", patlat)

    assert kilit.acquire(blocking=False) is False
    assert kilit.locked() is False, "log hatası süreç içi kilidi tutulu bıraktı"

    # Kilit yeniden KULLANILABİLİR olmalı.
    monkeypatch.undo()
    kilit._yol = tmp_path / "agir_render.lock"
    assert kilit.acquire(blocking=False) is True
    kilit.release()
    assert kilit.locked() is False


def test_flock_ve_log_hatasi_birlikte_kilit_kullanilabilir(tmp_path, monkeypatch):
    """``flock`` hatası + log hatası: kilit alınmaz, kilit yeniden kullanılabilir."""
    kilit = vds_bot._AgirRenderKilidi(tmp_path / "agir_render.lock")

    def flock_patlat(*_a, **_k):
        raise OSError(5, "flock başarısız")

    def log_patlat(*_a, **_k):
        raise RuntimeError("log altyapısı bozuk")

    monkeypatch.setattr(vds_bot.fcntl, "flock", flock_patlat)
    monkeypatch.setattr(vds_bot, "log", log_patlat)

    assert kilit.acquire(blocking=False) is False
    assert kilit.locked() is False
    assert kilit._fd is None, "yarım dosya tanımlayıcısı bırakıldı"

    monkeypatch.undo()
    assert kilit.acquire(blocking=False) is True
    kilit.release()


def test_acquire_beklenmeyen_istisnada_kilidi_birakir(tmp_path, monkeypatch):
    """``_flock_al`` beklenmeyen istisna atarsa süreç içi kilit bırakılır."""
    kilit = vds_bot._AgirRenderKilidi(tmp_path / "agir_render.lock")

    def patlat(*_a, **_k):
        raise AttributeError("beklenmeyen hata")

    monkeypatch.setattr(kilit, "_flock_al", patlat)

    assert kilit.acquire(blocking=False) is False
    assert kilit.locked() is False

    monkeypatch.undo()
    assert kilit.acquire(blocking=False) is True
    kilit.release()


def test_release_log_hatasindan_etkilenmez(tmp_path, monkeypatch):
    """``release()`` log/close hatalarına rağmen kilidi serbest bırakır."""
    kilit = vds_bot._AgirRenderKilidi(tmp_path / "agir_render.lock")
    assert kilit.acquire(blocking=False) is True

    def patlat(*_a, **_k):
        raise RuntimeError("log altyapısı bozuk")

    monkeypatch.setattr(vds_bot, "log", patlat)

    kilit.release()  # istisna sızdırmamalı
    assert kilit.locked() is False
    assert kilit._fd is None

    monkeypatch.undo()
    assert kilit.acquire(blocking=False) is True
    kilit.release()


def test_uyari_throttle_log_hatasinda_da_sinirlar(tmp_path, monkeypatch):
    """Log sürekli patlasa da uyarı yolu istisna sızdırmaz ve throttle korunur."""
    engel = tmp_path / "kilit-yolu"
    engel.mkdir()
    kilit = vds_bot._AgirRenderKilidi(engel)
    denemeler = []

    def patlat(metin):
        denemeler.append(metin)
        raise RuntimeError("log altyapısı bozuk")

    monkeypatch.setattr(vds_bot, "log", patlat)

    for _ in range(5):
        assert kilit.acquire(blocking=False) is False

    assert len(denemeler) == 1, f"uyarı her denemede loglanmaya çalışıldı: {len(denemeler)}"


def test_baska_thread_kilit_alabilir_log_hatasindan_sonra(tmp_path, monkeypatch):
    """Log hatası sonrası başka bir thread kilidi normal alıp bırakabilir."""
    kilit = vds_bot._AgirRenderKilidi(tmp_path / "agir_render.lock")
    monkeypatch.setattr(kilit, "_flock_al", lambda: (_ for _ in ()).throw(OSError(5, "x")))
    assert kilit.acquire(blocking=False) is False
    monkeypatch.undo()

    sonuc = {}

    def al():
        sonuc["alindi"] = kilit.acquire(timeout=2)
        if sonuc["alindi"]:
            sonuc["kilitli"] = kilit.locked()
            kilit.release()

    thread = threading.Thread(target=al)
    thread.start()
    thread.join(timeout=10)
    assert sonuc == {"alindi": True, "kilitli": True}
    assert kilit.locked() is False
