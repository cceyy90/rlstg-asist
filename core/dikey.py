"""Yatay/kare videoyu 1080x1920 dikeye çevirir.

Ön plan ortada, arka plan aynı videonun blurlu hali. Dikey video'ya dokunmaz.
Herhangi bir adım düşerse orijinal video aynen kullanılır (üretim durmaz).
"""
import os
import subprocess

from core.media import (
    FFMPEG_BIN, FFMPEG_TIMEOUT, _ffprobe_bilgi_al, gecici_dosya_yolu, temp_dosya_temizle,
)

HEDEF_W, HEDEF_H = 1080, 1920
MAKS_MB = 18          # Gemini'ye inline yüklenecek ara dosya üst sınırı
MAKS_FPS = 30
PRESET = "superfast"


def gorunen_boyut(video_yolu):
    """Döndürme etiketi uygulanmış GERÇEK görüntü boyutu (ilk kareden ölçülür)."""
    kare = gecici_dosya_yolu("dikey_kontrol", "jpg")
    try:
        r = subprocess.run(
            [FFMPEG_BIN, "-y", "-i", str(video_yolu), "-frames:v", "1", "-q:v", "5", kare],
            capture_output=True, text=True, timeout=60,
        )
        if r.returncode != 0 or not os.path.exists(kare):
            return None
        from PIL import Image
        with Image.open(kare) as im:
            return im.size
    except Exception:
        return None
    finally:
        temp_dosya_temizle(kare)


def _filtre(fps_dusur):
    fps = f",fps={MAKS_FPS}" if fps_dusur else ""
    return (
        "[0:v]split=2[bg][fg];"
        "[bg]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,"
        f"boxblur=12:2,eq=brightness=-0.05,scale={HEDEF_W}:{HEDEF_H},setsar=1[b];"
        f"[fg]scale={HEDEF_W}:-2,setsar=1[f];"
        f"[b][f]overlay=(W-w)/2:(H-h)/2{fps},format=yuv420p[v]"
    )


def videoyu_dikeye_cevir(video_yolu, log):
    """(kullanilacak_yol, cevrildi_mi) döner. Asla istisna fırlatmaz."""
    cikti = None
    try:
        boyut = gorunen_boyut(video_yolu)
        if not boyut:
            log("⚠️ Video yönü ölçülemedi; orijinal video kullanılıyor.")
            return video_yolu, False
        w, h = boyut
        if w < h:
            log(f"📐 Video zaten dikey ({w}x{h}); dönüştürme yok.")
            return video_yolu, False

        bilgi = _ffprobe_bilgi_al(str(video_yolu))
        sure = float(bilgi.get("duration") or 0.0)
        fps_dusur = float(bilgi.get("fps") or 0.0) > MAKS_FPS + 0.5
        kbps = int(MAKS_MB * 8192 / sure) - 128 if sure > 0 else 4000
        kbps = max(600, min(8000, kbps))

        log(f"📐 Yatay video algılandı ({w}x{h}); {HEDEF_W}x{HEDEF_H} dikeye çevriliyor (blurlu arka plan).")
        cikti = gecici_dosya_yolu("dikey", "mp4")
        komut = [
            FFMPEG_BIN, "-y", "-i", str(video_yolu),
            "-filter_complex", _filtre(fps_dusur),
            "-map", "[v]", "-map", "0:a:0?",
            "-c:v", "libx264", "-preset", PRESET, "-crf", "22",
            "-maxrate", f"{kbps}k", "-bufsize", f"{2 * kbps}k", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", cikti,
        ]
        r = subprocess.run(komut, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT)
        if r.returncode != 0 or not os.path.exists(cikti) or os.path.getsize(cikti) < 1024:
            log(f"⚠️ Dikey dönüştürme başarısız; orijinal video kullanılıyor: {(r.stderr or '')[-300:]}")
            temp_dosya_temizle(cikti)
            return video_yolu, False
        yeni = _ffprobe_bilgi_al(cikti)
        if float(yeni.get("duration") or 0.0) <= 0:
            log("⚠️ Dikey çıktı okunamadı; orijinal video kullanılıyor.")
            temp_dosya_temizle(cikti)
            return video_yolu, False
        mb = os.path.getsize(cikti) / (1024 * 1024)
        log(f"📐 Dikey video hazır: {yeni.get('width')}x{yeni.get('height')} | {mb:.1f} MB")
        return cikti, True
    except Exception as exc:
        log(f"⚠️ Dikey dönüştürme atlandı: {type(exc).__name__}: {str(exc)[:160]}")
        if cikti:
            temp_dosya_temizle(cikti)
        return video_yolu, False
