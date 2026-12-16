"""Ses ve video işleme fonksiyonları (ffmpeg, hızlandırma, birleştirme)."""
import os, re, wave, shutil, subprocess, tempfile, uuid, json, math, time
from core.config import VIDEO_CRF, VIDEO_PRESET, SES_ORNEK_HIZI, SES_KANAL, SES_GENISLIK, SES_HIZ_CARPANI
from core.sozlesme import VIDEO_HIZ_MAKS, VIDEO_HIZ_MIN

# Sözleşme sınırları (tek doğruluk kaynağı: core/sozlesme.py).
MAKS_VIDEO_HIZLANDIRMA = VIDEO_HIZ_MAKS
MIN_VIDEO_YAVASLATMA = VIDEO_HIZ_MIN
# Yavaşlatma clamp'i devredeyken (TTS >> video) ses kuyruğu -t ile kesilmeden
# önce son kare dondurarak BU KADAR süreye kadar uzatılır; daha fazlası görsel
# olarak taşımadığı için kırpma + açık uyarı tercih edilir.
MAKS_DONDURULMUS_UZATMA = 8.0
FFMPEG_TIMEOUT = 600
# Kapak sekansı: donuk kapak karesi → geçiş efekti → video; başlık videonun ilk
# saniyelerinde kalır, sonra solarak kaybolur. Süreler video zamanı (hız
# uygulandıktan sonra) cinsindendir.
KAPAK_DONUK_SANIYE = 0.4       # donuk karenin geçiş başlamadan önceki süresi (= videoya eklenen ek süre)
KAPAK_GECIS_SANIYE = 0.4       # kapaktan videoya geçiş efekti süresi
KAPAK_YAZI_SANIYE = 2.4        # başlık videonun bu saniyesine kadar tam görünür (geçişten sonra ~2 sn)
KAPAK_YAZI_SOLMA_SANIYE = 0.4  # başlığın kaybolma süresi
def kapak_yazi_bitis_saniyesi() -> float:
    """Kapaklı render'da başlık katmanının TAMAMEN kaybolduğu çıktı saniyesi.

    Video, KAPAK_DONUK_SANIYE'de xfade ile başlar; başlık videonun
    KAPAK_YAZI_SANIYE'sinde solmaya başlar ve KAPAK_YAZI_SOLMA_SANIYE sürer.
    Altyazı bu andan önce gösterilmez (başlıkla üst üste binmesin).
    """
    return KAPAK_DONUK_SANIYE + KAPAK_YAZI_SANIYE + KAPAK_YAZI_SOLMA_SANIYE


KAPAK_GECIS_EFEKTI = os.environ.get("KAPAK_GECIS_EFEKTI", "fade").strip() or "fade"
FINAL_AUDIO_SAMPLE_RATE = 48000
FINAL_AUDIO_BITRATE = "192k"

# Telegram Bot API limiti için sıkıştırma (core/config tek kaynak).
try:
    from core.config import TELEGRAM_VIDEO_MAX_MB
    TELEGRAM_VIDEO_MAX_BYTES = TELEGRAM_VIDEO_MAX_MB * 1024 * 1024
    TELEGRAM_SAFE_MARGIN_MB = 2
except Exception:
    TELEGRAM_VIDEO_MAX_BYTES = 45 * 1024 * 1024
    TELEGRAM_SAFE_MARGIN_MB = 2
TELEGRAM_AUDIO_BITRATE_LADDER = ["128k", "96k", "64k"]
# İlk render'ın Telegram limiti altında kalması için VBV tavanı (PR #2).
# Tavan yalnız içerik CRF'de bütçeyi aşacak kadar ağırsa etkili olur; bu eşiğin
# üstündeki tavanlar zaten bağlayıcı değildir (-maxrate eklenmez, davranış aynı).
RENDER_ENCODE_TAVANI_MAKS_KBPS = 12000
# VBV/mux payı: hedef bütçenin %90'ı (kalan %10 + TELEGRAM_SAFE_MARGIN_MB emniyet).
RENDER_ENCODE_GUVENLIK_CARPANI = 0.90

def _ffmpeg_yolu_bul() -> str:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    return shutil.which("ffmpeg") or "ffmpeg"
FFMPEG_BIN = _ffmpeg_yolu_bul()

def gecici_dosya_yolu(onek: str, uzanti: str) -> str:
    return os.path.join(tempfile.gettempdir(), f"{onek}_{uuid.uuid4().hex[:8]}.{uzanti}")
def gecici_ses_yolu() -> str:
    return gecici_dosya_yolu("ses", "wav")

def wav_yaz(dosya_yolu: str, audio_data: bytes, ornek_hizi: int = SES_ORNEK_HIZI, kanal: int = SES_KANAL, genislik: int = SES_GENISLIK) -> None:
    with wave.open(dosya_yolu, "wb") as wf:
        wf.setnchannels(kanal); wf.setsampwidth(genislik); wf.setframerate(ornek_hizi); wf.writeframes(audio_data)

def temp_dosya_temizle(dosya_yolu: str) -> bool:
    try:
        if dosya_yolu and os.path.exists(dosya_yolu):
            os.remove(dosya_yolu); return True
    except Exception:
        pass
    return False

def sesi_hizlandir(giris_dosyasi: str, cikti_dosyasi: str, hiz_carpani: float, log_ekle) -> bool:
    if abs(hiz_carpani-1.0)<0.001:
        try: shutil.copy2(giris_dosyasi,cikti_dosyasi); return True
        except Exception as e: log_ekle(f"⚠️ Ses kopyalanamadı: {e}"); return False
    if hiz_carpani<0.5 or hiz_carpani>2.0:
        carpanlar=[]; kalan=hiz_carpani
        while kalan>2.0: carpanlar.append(2.0); kalan/=2.0
        while kalan<0.5: carpanlar.append(0.5); kalan/=0.5
        carpanlar.append(round(kalan,4)); atempo_filtreleri=carpanlar
    else:
        atempo_filtreleri=[hiz_carpani]

    filtreler=[f"atempo={c}" for c in atempo_filtreleri]
    atempo_filter=",".join(filtreler)
    ara_dosya=gecici_dosya_yolu("atempo", "wav")
    try:
        komut1=[FFMPEG_BIN,"-y","-i",giris_dosyasi,"-af",atempo_filter,"-c:a","pcm_s16le",ara_dosya]
        sonuc=subprocess.run(komut1,capture_output=True,text=True,timeout=120)
        if sonuc.returncode!=0 or not os.path.exists(ara_dosya) or os.path.getsize(ara_dosya)<=44:
            log_ekle(f"⚠️ ffmpeg atempo hata: {sonuc.stderr[-500:] if sonuc.stderr else 'bilinmeyen'}")
            return False

        komut2=[FFMPEG_BIN,"-y","-i",ara_dosya,"-ar",str(FINAL_AUDIO_SAMPLE_RATE),"-ac",str(SES_KANAL),"-sample_fmt","s16","-c:a","pcm_s16le",cikti_dosyasi]
        sonuc=subprocess.run(komut2,capture_output=True,text=True,timeout=120)
        if sonuc.returncode!=0:
            log_ekle(f"⚠️ ffmpeg resample hata: {sonuc.stderr[-500:] if sonuc.stderr else 'bilinmeyen'}")
            return False
        if not os.path.exists(cikti_dosyasi) or os.path.getsize(cikti_dosyasi)<=44:
            log_ekle("⚠️ ffmpeg çıktı dosyası boş/geçersiz."); return False
        return True
    except Exception as e:
        log_ekle(f"⚠️ ffmpeg beklenmeyen hata: {e}"); return False
    finally:
        temp_dosya_temizle(ara_dosya)

def _ffprobe_yolu() -> str:
    candidate = shutil.which("ffprobe")
    if candidate:
        return candidate
    candidate = FFMPEG_BIN.replace("ffmpeg", "ffprobe")
    if candidate and candidate != FFMPEG_BIN and os.path.exists(candidate):
        return candidate
    return ""

def _parse_ffmpeg_stderr(stderr: str) -> dict:
    out = {"duration": 0.0, "width": 0, "height": 0, "fps": 0.0, "video_codec": "",
           "video_bitrate": 0, "audio_sample_rate": 0, "audio_channels": 0,
           "audio_bitrate": 0, "audio_codec": ""}
    stderr = stderr or ""

    dm = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
    if dm:
        try: out["duration"] = int(dm.group(1)) * 3600 + int(dm.group(2)) * 60 + float(dm.group(3))
        except Exception: pass

    vline = next((l for l in stderr.splitlines() if " Video:" in l), "")
    if vline:
        cm = re.search(r"Video:\s*([A-Za-z0-9_]+)", vline)
        if cm: out["video_codec"] = cm.group(1)
        dm = re.search(r"(\d{2,5})x(\d{2,5})", vline)
        if dm: out["width"], out["height"] = int(dm.group(1)), int(dm.group(2))
        fm = re.search(r"(\d+(?:\.\d+)?)\s*fps", vline)
        if not fm: fm = re.search(r"(\d+(?:\.\d+)?)\s*tbr", vline)
        if fm:
            try: out["fps"] = float(fm.group(1))
            except Exception: pass
        bm = re.search(r"(\d+)\s*kb/s", vline)
        if bm:
            try: out["video_bitrate"] = int(bm.group(1)) * 1000
            except Exception: pass

    aline = next((l for l in stderr.splitlines() if " Audio:" in l), "")
    if aline:
        cm = re.search(r"Audio:\s*([A-Za-z0-9_]+)", aline)
        if cm: out["audio_codec"] = cm.group(1)
        hz = re.search(r"(\d+)\s*Hz", aline)
        if hz:
            try: out["audio_sample_rate"] = int(hz.group(1))
            except Exception: pass
        chm = re.search(r"Hz,\s*(mono|stereo|\d+(?:\.\d+)?)", aline)
        if chm:
            chmap = {"mono": 1, "stereo": 2, "2.1": 3, "3.0": 3, "4.0": 4, "5.0": 5, "5.1": 6, "6.1": 7, "7.1": 8}
            out["audio_channels"] = chmap.get(chm.group(1), 0)
        bm = re.search(r"(\d+)\s*kb/s", aline)
        if bm:
            try: out["audio_bitrate"] = int(bm.group(1)) * 1000
            except Exception: pass
    return out

def _ffprobe_bilgi_al(dosya_yolu: str) -> dict:
    sonuc={"width":0,"height":0,"fps":0.0,"fps_rational":"","duration":0.0,"video_bitrate":0,"audio_sample_rate":0,"audio_channels":0,"audio_bitrate":0,"audio_codec":"","video_codec":""}
    ffprobe = _ffprobe_yolu()
    if ffprobe:
        try:
            p=subprocess.run([ffprobe,"-v","error","-show_streams","-show_format","-of","json",dosya_yolu],capture_output=True,text=True,timeout=30)
            data=json.loads(p.stdout or "{}")
            streams=data.get("streams") or []
            video=next((s for s in streams if s.get("codec_type")=="video"),None)
            audio=next((s for s in streams if s.get("codec_type")=="audio"),None)
            if video:
                sonuc["video_codec"]=video.get("codec_name") or ""; sonuc["width"]=int(video.get("width") or 0); sonuc["height"]=int(video.get("height") or 0)
                fps_raw=video.get("avg_frame_rate") or video.get("r_frame_rate") or "0/1"
                try:
                    num,den=fps_raw.split("/",1); num_i,den_i=int(num),int(den)
                    if den_i: sonuc["fps"]=num_i/den_i; sonuc["fps_rational"]=f"{num_i}/{den_i}"
                except Exception:
                    try: sonuc["fps"]=float(fps_raw)
                    except Exception: pass
                try: sonuc["duration"]=float(video.get("duration") or 0.0)
                except Exception: pass
                try: sonuc["video_bitrate"]=int(video.get("bit_rate") or 0)
                except Exception: pass
            if audio:
                sonuc["audio_codec"]=audio.get("codec_name") or ""
                try: sonuc["audio_sample_rate"]=int(audio.get("sample_rate") or 0)
                except Exception: pass
                try: sonuc["audio_channels"]=int(audio.get("channels") or 0)
                except Exception: pass
                try: sonuc["audio_bitrate"]=int(audio.get("bit_rate") or 0)
                except Exception: pass
                if sonuc["duration"]<=0:
                    try: sonuc["duration"]=float(audio.get("duration") or 0.0)
                    except Exception: pass
            if sonuc["duration"]<=0:
                try: sonuc["duration"]=float((data.get("format") or {}).get("duration") or 0.0)
                except Exception: pass
        except Exception:
            pass

    if not sonuc["width"] or not sonuc["height"] or not sonuc["fps"] \
            or sonuc["duration"] <= 0 or not sonuc["audio_sample_rate"]:
        try:
            r = subprocess.run([FFMPEG_BIN, "-hide_banner", "-i", dosya_yolu], capture_output=True, text=True, timeout=30)
            parsed = _parse_ffmpeg_stderr(r.stderr or "")
            for k, v in parsed.items():
                if not sonuc.get(k) and v: sonuc[k] = v
        except Exception:
            pass
    return sonuc

def medya_raporu(dosya_yolu: str, etiket: str, log_ekle) -> dict:
    b=_ffprobe_bilgi_al(dosya_yolu)
    fps=f"{b['fps']:.3f}" if b['fps'] else "?"; sure=f"{b['duration']:.2f}s" if b['duration'] else "?"; coz=f"{b['width']}x{b['height']}" if b['width'] and b['height'] else "?"
    if b["audio_sample_rate"]:
        ses=f"{b['audio_sample_rate']} Hz / {b['audio_channels']}ch / {b['audio_codec'] or '?'}"
        if b["audio_bitrate"]: ses+=f" / {b['audio_bitrate']//1000} kbps"
    else: ses="ses yok"
    log_ekle(f"📐 {etiket}: {coz} | {fps} FPS | {sure} | 🎧 {ses}")
    return b

def video_suresini_al(video_yolu: str) -> float:
    return float(_ffprobe_bilgi_al(video_yolu).get("duration",0.0))


def _bitrate_kbps(deger) -> int:
    """'192k' / '192000' / 192 → kbps tam sayısı (geçersizse 0)."""
    try:
        return max(0, int(str(deger).strip().lower().rstrip("k")))
    except Exception:
        return 0


def telegram_video_limit_mb() -> float:
    """Gönderim limiti (env > core.config > 45 MB); worker ile aynı kaynak."""
    try:
        from core.config import TELEGRAM_VIDEO_MAX_MB as varsayilan
    except Exception:
        varsayilan = 45
    try:
        return float(os.environ.get("TELEGRAM_VIDEO_MAX_MB", str(varsayilan)))
    except Exception:
        return float(varsayilan)


def render_boyut_plani(hedef_sure: float, limit_mb: float = None) -> dict:
    """İlk render için Telegram limitine göre video bitrate tavanı (VBV) planı.

    Amaç: CRF VIDEO_CRF ile yapılan İLK encode'un çıktısı limit altında kalsın;
    ağır videoda ikinci bir CRF sıkıştırma encode'u (CPU + nesil kaybı) çoğu
    zaman gerekmesin. Kalite CRF ile belirlenir; tavan (maxrate/bufsize) yalnız
    içerik bütçeyi aşacak kadar ağırsa bağlayıcı olur. Tavan etkisizse
    (kısa video) maxrate_kbps None döner ve komut mevcut davranışla aynı kalır.
    """
    bilgi = {"limit_mb": 0.0, "butce_mb": 0.0, "maxrate_kbps": None, "bufsize_kbps": 0}
    try:
        sure = float(hedef_sure or 0.0)
    except Exception:
        sure = 0.0
    limit = float(limit_mb) if limit_mb is not None else telegram_video_limit_mb()
    bilgi["limit_mb"] = round(limit, 2)
    if sure <= 0 or limit <= 0:
        return bilgi
    butce_mb = min(limit, max(0.5, limit - float(TELEGRAM_SAFE_MARGIN_MB)))
    bilgi["butce_mb"] = round(butce_mb, 2)
    toplam_kbps = int(butce_mb * 8192.0 / sure * RENDER_ENCODE_GUVENLIK_CARPANI)
    video_kbps = toplam_kbps - _bitrate_kbps(FINAL_AUDIO_BITRATE)
    if video_kbps <= 0:
        video_kbps = 250
    if video_kbps >= RENDER_ENCODE_TAVANI_MAKS_KBPS:
        return bilgi
    bilgi["maxrate_kbps"] = int(video_kbps)
    bilgi["bufsize_kbps"] = int(video_kbps * 2)
    return bilgi


def _boyut_plani_argumanlari(boyut_plani) -> list:
    plan = boyut_plani if isinstance(boyut_plani, dict) else {}
    kbps = plan.get("maxrate_kbps")
    if not kbps:
        return []
    buf = plan.get("bufsize_kbps") or int(kbps) * 2
    return ["-maxrate", f"{int(kbps)}k", "-bufsize", f"{int(buf)}k"]


def video_ve_sesi_birlestir(video_yolu: str, ses_yolu: str, cikti_yolu: str, log_ekle, kapak=None, dikey_filtre=None, altyazi_filtre=None) -> bool:
    if not ses_yolu or not os.path.exists(ses_yolu): return False
    input_bilgi = medya_raporu(video_yolu, "INPUT", log_ekle)
    ses_raporu = medya_raporu(ses_yolu, f"TTS {SES_HIZ_CARPANI:.2f}x SONRASI", log_ekle)

    video_sure = float(input_bilgi.get("duration", 0.0))
    ses_sure = float(ses_raporu.get("duration", 0.0))
    if video_sure <= 0 or ses_sure <= 0:
        log_ekle("❌ Senkron için geçerli video/TTS süresi alınamadı.")
        return False

    # math.ceil korunuyor: Sesin doğal bitişini (decay/reverb tail) kesmemek için
    # hedef süre yukarı yuvarlanır. Tam saniyede kesilirse ses ortadan kesilmiş gibi duyulur.
    hedef_sure = float(max(1, math.ceil(ses_sure)))

    # Kapak sekansı videonun başına KAPAK_DONUK_SANIYE ek süre getirir; ses kapak
    # karesinde başlar. Video kısmının süresi bu kadar kısalır (senkron korunur).
    ek_sure = KAPAK_DONUK_SANIYE if kapak else 0.0
    if kapak and hedef_sure - ek_sure < 1.0:
        log_ekle("⚠️ Seslendirme kapak sekansı için çok kısa; kapaksız render ediliyor.")
        kapak, ek_sure = None, 0.0
    video_hedef = hedef_sure - ek_sure

    video_hiz = video_sure / video_hedef
    if video_hiz > MAKS_VIDEO_HIZLANDIRMA:
        video_hiz = MAKS_VIDEO_HIZLANDIRMA
        video_hedef = video_sure / video_hiz
        hedef_sure = video_hedef + ek_sure
        log_ekle(f"⚠️ TTS çok kısa; video hızlandırma sınırı {MAKS_VIDEO_HIZLANDIRMA:.2f}x uygulandı.")
    elif video_hiz < MIN_VIDEO_YAVASLATMA:
        video_hiz = MIN_VIDEO_YAVASLATMA
        video_hedef = video_sure / video_hiz
        hedef_sure = video_hedef + ek_sure
        log_ekle(f"⚠️ TTS çok uzun; video yavaşlatma sınırı {MIN_VIDEO_YAVASLATMA:.2f}x uygulandı.")

    speed_filter = f"setpts=PTS/{video_hiz:.8f}"
    hareket = 'hızlandırma' if video_hiz > 1.001 else 'yavaşlatma' if video_hiz < 0.999 else '1:1'
    log_ekle(f"🎚️ VIDEO-TTS SENKRONU: video {video_sure:.2f}s + TTS {ses_sure:.2f}s → hedef {hedef_sure:.2f}s | video hızı {video_hiz:.3f}x ({hareket}).")

    # Not: unsharp/lanczos gibi kalite filtreleri kasıtlı olarak YOK; GitHub Actions
    # CPU'sunu yorar, halo/artifact yaratır; Instagram/Telegram yüklemede kendi
    # keskinleştirmesini zaten uygular.
    video_filtresi = speed_filter

    # Yavaşlatma clamp'i devredeyken (TTS >> video) eski davranış ses kuyruğunu
    # sessizce kesiyordu: kapanış CTA'sı cümlenin ortasında susuyordu. Kuyruk
    # makul bir süreye sığıyorsa video SON KARE DONdurularak uzatılır; ses
    # eksiksiz kalır. Çok uzun kuyrukta kırpma kaçınılmazdır ama artık SESSİZ
    # değildir.
    kesilecek_sure = max(0.0, ses_sure - hedef_sure)
    if kesilecek_sure > 0.05 and video_hiz <= MIN_VIDEO_YAVASLATMA + 1e-9:
        if kesilecek_sure <= MAKS_DONDURULMUS_UZATMA:
            video_filtresi = f"{speed_filter},tpad=stop_mode=clone:stop_duration={kesilecek_sure + 0.5:.3f}"
            hedef_sure = ses_sure
            log_ekle(f"🎥 Video son kare dondurularak {kesilecek_sure:.1f}s uzatılıyor; ses kuyruğu (kapanış dahil) tamamen korunuyor.")
        else:
            log_ekle(f"⚠️ TTS, yavaşlatma sınırında {kesilecek_sure:.1f}s uzun; ses kuyruğunun sonu {hedef_sure:.2f}s'te kesilecek (kapanış CTA'sı etkilenebilir). Kısa seslendirme yeniden üretilmeli.")

    # Dikey kompozisyon (blurlu arka plan + ortada ön plan) ORIJINAL kareye burada
    # uygulanır: analiz kopyası hiçbir koşulda render kaynağı değildir.
    if dikey_filtre:
        video_filtresi = f"{video_filtresi},{dikey_filtre}"

    output_fps = input_bilgi.get("fps") or 30.0
    # İlk render Telegram limitini dikkate alır: bütçeye sığacak VBV tavanı
    # (maxrate/bufsize). Etkisizse (kısa video) plan boştur ve komut değişmez.
    boyut_plani = render_boyut_plani(hedef_sure)
    if boyut_plani.get("maxrate_kbps"):
        log_ekle(
            f"📏 Render boyut planı: hedef ≤ {boyut_plani['limit_mb']:.0f} MB (bütçe {boyut_plani['butce_mb']:.1f} MB), "
            f"video tavanı {boyut_plani['maxrate_kbps']} kbps (CRF {VIDEO_CRF}, {VIDEO_PRESET})."
        )
    if kapak:
        komut = _kapakli_senkron_komutu(video_yolu, ses_yolu, cikti_yolu, video_filtresi, hedef_sure, output_fps, kapak, altyazi_filtre=altyazi_filtre, boyut_plani=boyut_plani)
        log_ekle(f"🎬 Kapak sekansı: {KAPAK_DONUK_SANIYE:.1f}s donuk kapak → {KAPAK_GECIS_SANIYE:.1f}s '{KAPAK_GECIS_EFEKTI}' geçişi → video; başlık {KAPAK_YAZI_SANIYE:.1f}s'ye kadar ekranda.")
    else:
        if altyazi_filtre:
            # Altyazı zamanları nihai çıktı zaman çizelgesindedir (ses t=0'da başlar);
            # filtre hız/dikey kompozisyondan SONRA, zincirin sonunda uygulanır.
            video_filtresi = f"{video_filtresi},{altyazi_filtre}"
        komut = _senkron_komutu(video_yolu, ses_yolu, cikti_yolu, video_filtresi, hedef_sure, output_fps, boyut_plani=boyut_plani)
    if altyazi_filtre:
        log_ekle("🔤 Altyazı filtresi render'a eklendi.")
    render_baslangic = time.perf_counter()
    try:
        r = subprocess.run(komut, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT)
        render_bitis = time.perf_counter()
        render_suresi = render_bitis - render_baslangic
        if r.returncode != 0:
            log_ekle(f"⚠️ Video render ffmpeg hatası: {(r.stderr or '')[-800:]}")
            log_ekle(f"🎬 FFmpeg render süresi: {render_suresi:.2f}s (başarısız)")
            return False
        log_ekle(f"🎬 FFmpeg render süresi: {render_suresi:.2f}s")
        medya_raporu(cikti_yolu, "OUTPUT", log_ekle)
        if os.path.exists(cikti_yolu) and os.path.getsize(cikti_yolu) > 0:
            cikti_mb = dosya_boyutu_mb(cikti_yolu)
            if boyut_plani.get("maxrate_kbps") and cikti_mb > boyut_plani["limit_mb"]:
                log_ekle(
                    f"📦 İlk render {cikti_mb:.1f} MB > Telegram {boyut_plani['limit_mb']:.0f} MB limiti; "
                    "boyut sıkıştırması uygulanacak."
                )
            elif boyut_plani.get("maxrate_kbps"):
                log_ekle(f"✅ İlk render limit altında: {cikti_mb:.1f} MB ≤ {boyut_plani['limit_mb']:.0f} MB (ek sıkıştırma gerekmiyor).")
            return True
        return False
    except Exception as e:
        render_bitis = time.perf_counter()
        render_suresi = render_bitis - render_baslangic
        log_ekle(f"⚠️ Video render hatası: {e} (render süresi: {render_suresi:.2f}s)")
        return False


def dosya_boyutu_mb(dosya_yolu: str) -> float:
    try:
        return os.path.getsize(dosya_yolu) / (1024 * 1024)
    except Exception:
        return 0.0


def video_telegram_limitini_asar_mi(dosya_yolu: str, limit_mb: float = None, log_ekle=None) -> bool:
    if limit_mb is None:
        try:
            from core.config import TELEGRAM_VIDEO_MAX_MB
            limit_mb = float(TELEGRAM_VIDEO_MAX_MB)
        except Exception:
            limit_mb = 45.0
    if not dosya_yolu or not os.path.exists(dosya_yolu):
        return False
    size_mb = dosya_boyutu_mb(dosya_yolu)
    asar = size_mb > limit_mb
    if log_ekle and size_mb > 0:
        if asar:
            log_ekle(f"\u26a0\ufe0f Telegram limiti kontrol\u00fc: {size_mb:.1f} MB > {limit_mb:.0f} MB \u2014 s\u0131k\u0131\u015ft\u0131rma gerekli.")
        else:
            log_ekle(f"\u2705 Telegram limiti kontrol\u00fc: {size_mb:.1f} MB / {limit_mb:.0f} MB (uygun)")
    return asar


def _telegram_sikistirma_filtreleri(max_dimension: int = None, fps_limit: float = None, giris_bilgisi: dict = None) -> list:
    filtreler = []
    if max_dimension and giris_bilgisi:
        w = giris_bilgisi.get("width") or 0
        h = giris_bilgisi.get("height") or 0
        if max(w, h) > max_dimension:
            filtreler.append("scale=720:1280:force_original_aspect_ratio=decrease")
            filtreler.append("setsar=1")
    if fps_limit and giris_bilgisi:
        fps = giris_bilgisi.get("fps") or 0
        if fps > (fps_limit + 0.5):
            filtreler.append(f"fps={int(fps_limit)}")
    return filtreler


def videoyu_telegram_icin_sikistir(
    giris_yolu: str,
    cikti_yolu: str,
    log_ekle,
    crf: int = 26,
    preset: str = None,
    max_dimension: int = None,
    fps_limit: float = None,
    audio_bitrate: str = "128k",
) -> bool:
    if preset is None:
        preset = VIDEO_PRESET
    if not giris_yolu or not os.path.exists(giris_yolu):
        if callable(log_ekle):
            log_ekle(f"\u26a0\ufe0f S\u0131k\u0131\u015ft\u0131rma girdisi bulunamad\u0131: {giris_yolu}")
        return False
    giris_bilgi = _ffprobe_bilgi_al(giris_yolu)
    vf_filtreler = _telegram_sikistirma_filtreleri(max_dimension, fps_limit, giris_bilgi)
    cmd = [FFMPEG_BIN, "-y", "-i", giris_yolu]
    if vf_filtreler:
        cmd += ["-vf", ",".join(vf_filtreler)]
    cmd += ["-c:v", "libx264", "-preset", str(preset), "-crf", str(int(crf)), "-pix_fmt", "yuv420p"]
    if fps_limit:
        cmd += ["-r", f"{float(fps_limit):.3f}"]
    cmd += ["-c:a", "aac", "-b:a", str(audio_bitrate), "-ac", str(SES_KANAL), "-ar", str(FINAL_AUDIO_SAMPLE_RATE), "-movflags", "+faststart", cikti_yolu]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=FFMPEG_TIMEOUT)
        if r.returncode != 0:
            if callable(log_ekle):
                log_ekle(f"\u26a0\ufe0f ffmpeg s\u0131k\u0131\u015ft\u0131rma hatas\u0131 (CRF{crf} {preset}): {(r.stderr or '')[-700:]}")
            return False
        ok = os.path.exists(cikti_yolu) and os.path.getsize(cikti_yolu) > 1024
        if not ok and callable(log_ekle):
            log_ekle(f"\u26a0\ufe0f S\u0131k\u0131\u015ft\u0131rma \u00e7\u0131kt\u0131s\u0131 olu\u015fmad\u0131: {cikti_yolu}")
        return ok
    except Exception as exc:
        if callable(log_ekle):
            log_ekle(f"\u26a0\ufe0f S\u0131k\u0131\u015ft\u0131rma beklenmeyen hata: {exc}")
        return False


def telegram_limitine_sigdir(video_yolu: str, log_ekle, limit_mb: float = None) -> str:
    if limit_mb is None:
        try:
            from core.config import TELEGRAM_VIDEO_MAX_MB
            limit_mb = float(TELEGRAM_VIDEO_MAX_MB)
        except Exception:
            limit_mb = 45.0
    limit_bytes = int(limit_mb * 1024 * 1024)
    if not video_yolu or not os.path.exists(video_yolu):
        return video_yolu
    orig_size = os.path.getsize(video_yolu)
    if orig_size <= limit_bytes:
        if callable(log_ekle):
            log_ekle(f"\u2705 Telegram limiti kontrol\u00fc: {orig_size/1024/1024:.1f} MB / {limit_mb:.0f} MB (uygun)")
        return video_yolu
    if callable(log_ekle):
        log_ekle(f"\u26a0\ufe0f Video {orig_size/1024/1024:.1f} MB > Telegram {limit_mb:.0f} MB limiti; otomatik s\u0131k\u0131\u015ft\u0131rma ba\u015fl\u0131yor...")
    # Kademeler HER ZAMAN orijinal dosyayı girdi alır: zincirleme encode
    # (önceki denemenin çıktısını yeniden kodlamak) nesil kaybı ekliyordu.
    # Ölçüm (75s 1080x1920 yüksek hareketli, 2 CPU, girdi 133 MB CRF20):
    #  limit 10 MB (2 kademe): zincirli 68.2s SSIM 0.9669/38.61 dB →
    #                          zincirsiz 74.5s (+9%) SSIM 0.9674/38.91 dB
    #  limit  2 MB (4 kademe): zincirli 91.3s SSIM 0.9591/36.76 dB →
    #                          zincirsiz 135.1s (+48%) SSIM 0.9647/38.23 dB
    # Yani bu değişikliğin kazancı nesil kaybı yokluğu (kalite), bedeli süre.
    # Kademelere VBV tavanı EKLENMEZ: CRF30 kademesinde 250 kbps tabanına
    # düşüp kaliteyi bozuyordu (PSNR 36.76 → 33.09 dB, ölçüldü).
    kademeler = [
        {"crf": 26, "max_dim": None, "fps": None, "audio": "128k", "aciklama": "CRF 26 (hafif)"},
        {"crf": 28, "max_dim": 1280, "fps": None, "audio": "128k", "aciklama": "720p + CRF 28"},
        {"crf": 28, "max_dim": 1280, "fps": 30, "audio": "96k", "aciklama": "720p + 30fps + CRF 28"},
        {"crf": 30, "max_dim": 1280, "fps": 30, "audio": "96k", "aciklama": "720p + 30fps + CRF 30 (agresif)"},
    ]
    en_iyi_cikti = video_yolu
    en_kucuk_boyut = orig_size
    for idx, kademe in enumerate(kademeler, 1):
        cikti = gecici_dosya_yolu(f"telegram_sikistir_{idx}", "mp4")
        ok = videoyu_telegram_icin_sikistir(
            video_yolu, cikti, log_ekle,
            crf=kademe["crf"], max_dimension=kademe["max_dim"],
            fps_limit=kademe["fps"], audio_bitrate=kademe["audio"],
        )
        if not ok or not os.path.exists(cikti):
            if callable(log_ekle):
                log_ekle(f"\u26a0\ufe0f S\u0131k\u0131\u015ft\u0131rma denemesi {idx} ba\u015far\u0131s\u0131z: {kademe['aciklama']}")
            continue
        yeni_boyut = os.path.getsize(cikti)
        medya_raporu(cikti, f"SIKI\u015eTIRMA {idx} ({kademe['aciklama']})", log_ekle)
        if callable(log_ekle):
            log_ekle(f"\U0001f4e6 Deneme {idx}: {yeni_boyut/1024/1024:.1f} MB ({kademe['aciklama']})")
        if yeni_boyut < en_kucuk_boyut:
            en_kucuk_boyut = yeni_boyut
            en_iyi_cikti = cikti
        if yeni_boyut <= limit_bytes:
            if callable(log_ekle):
                log_ekle(f"\u2705 Telegram limitine s\u0131\u011fd\u0131r\u0131ld\u0131: {yeni_boyut/1024/1024:.1f} MB \u2264 {limit_mb:.0f} MB (deneme {idx}: {kademe['aciklama']})")
            return cikti
    if en_iyi_cikti != video_yolu and callable(log_ekle):
        if os.path.getsize(en_iyi_cikti) > limit_bytes:
            log_ekle(f"\u26a0\ufe0f En agresif s\u0131k\u0131\u015ft\u0131rmada h\u00e2l\u00e2 {os.path.getsize(en_iyi_cikti)/1024/1024:.1f} MB > {limit_mb:.0f} MB; en k\u00fc\u00e7\u00fck dosya kullan\u0131lacak (Telegram 413 alabilir).")
    return en_iyi_cikti


def _senkron_komutu(video_yolu, ses_yolu, cikti_yolu, video_filtresi, hedef_sure, output_fps, boyut_plani=None):
    """Video+TTS birleştirme ffmpeg komutunu kurar (test edilebilirlik için ayrı)."""
    return [FFMPEG_BIN, "-y", "-i", video_yolu, "-i", ses_yolu, "-filter:v", video_filtresi, "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-preset", VIDEO_PRESET, "-crf", str(VIDEO_CRF), *_boyut_plani_argumanlari(boyut_plani), "-pix_fmt", "yuv420p", "-r", f"{output_fps:.6f}", "-af", "apad", "-c:a", "aac", "-ar", str(FINAL_AUDIO_SAMPLE_RATE), "-ac", str(SES_KANAL), "-b:a", FINAL_AUDIO_BITRATE, "-t", f"{hedef_sure:.6f}", cikti_yolu]


def _kapakli_senkron_komutu(video_yolu, ses_yolu, cikti_yolu, video_filtresi, hedef_sure, output_fps, kapak, altyazi_filtre=None, boyut_plani=None):
    """Kapaklı render komutu.

    Girdiler: 0=video, 1=ses, 2=kapak JPG (donuk), 3=şeffaf başlık katmanı (PNG).
    Donuk kapak karesi xfade ile videoya geçer; başlık katmanı (kapağın aynısı)
    videonun ilk KAPAK_YAZI_SANIYE saniyesinde kalıp solar, bu yüzden geçiş
    sırasında yazı yerinde sabit kalır, yalnızca arka plan değişir.
    """
    w, h = int(kapak["genislik"]), int(kapak["yukseklik"])
    fps = f"{float(output_fps):.6f}"
    donuk_uzunluk = KAPAK_DONUK_SANIYE + KAPAK_GECIS_SANIYE + 0.1
    katman_uzunluk = KAPAK_YAZI_SANIYE + KAPAK_YAZI_SOLMA_SANIYE + 0.2
    filtre = (
        f"[0:v]{video_filtresi},fps={fps},scale={w}:{h},setsar=1,format=yuv420p,settb=AVTB[vb];"
        f"[3:v]format=rgba,fade=t=out:st={KAPAK_YAZI_SANIYE:.3f}:d={KAPAK_YAZI_SOLMA_SANIYE:.3f}:alpha=1[ov];"
        f"[vb][ov]overlay=0:0:eof_action=pass,format=yuv420p,setpts=PTS-STARTPTS,fps={fps},settb=AVTB[vt];"
        f"[2:v]scale={w}:{h},setsar=1,fps={fps},format=yuv420p,settb=AVTB[st];"
        f"[st][vt]xfade=transition={KAPAK_GECIS_EFEKTI}:duration={KAPAK_GECIS_SANIYE:.3f}:offset={KAPAK_DONUK_SANIYE:.3f}"
        + (f"[vxf];[vxf]{altyazi_filtre}[vout]" if altyazi_filtre else "[vout]")
    )
    return [
        FFMPEG_BIN, "-y",
        "-i", video_yolu, "-i", ses_yolu,
        "-loop", "1", "-framerate", fps, "-t", f"{donuk_uzunluk:.3f}", "-i", str(kapak["kapak_jpg"]),
        "-loop", "1", "-framerate", fps, "-t", f"{katman_uzunluk:.3f}", "-i", str(kapak["katman_png"]),
        "-filter_complex", filtre, "-map", "[vout]", "-map", "1:a:0",
        "-c:v", "libx264", "-preset", VIDEO_PRESET, "-crf", str(VIDEO_CRF), *_boyut_plani_argumanlari(boyut_plani), "-pix_fmt", "yuv420p", "-r", fps,
        "-af", "apad", "-c:a", "aac", "-ar", str(FINAL_AUDIO_SAMPLE_RATE), "-ac", str(SES_KANAL), "-b:a", FINAL_AUDIO_BITRATE,
        "-t", f"{hedef_sure:.6f}", cikti_yolu,
    ]


def _ses_suresini_al(dosya_yolu: str) -> float:
    return float(_ffprobe_bilgi_al(dosya_yolu).get("duration", 0.0))
