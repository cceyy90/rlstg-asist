# VDS kurulumu ve güvenli güncelleme

Ubuntu/Debian, Python 3.10+ ve systemd içindir. Gerçek sunucuda kurulum root yetkisi ve ağ erişimi gerektirir.

## Kurulum

Bu değişiklikler `main` dalına alındıktan sonra temiz VDS'de:

```sh
curl -fsSL https://raw.githubusercontent.com/cceyy90/rlstg-asist/main/deploy/bootstrap.sh | sudo bash
```

Kurulum sırları terminal üzerinden ister; bunları sohbet, Git veya komut argümanlarında paylaşmayın. Ortam değişkenleri `rlstg.env.example` dosyasında açıklanır.

## Mevcut VDS için tek geçiş prosedürü

**Bu prosedür yalnız açık onay ve kodun main'e alınmasından sonra operatör tarafından VDS'de uygulanır. PR testleri VDS'de çalıştırılmamıştır.** Eski kurulum `/home/rlstg/rlstg-asist`, servis `rlstg-bot.service` olmalıdır. Farklı servis adı, WorkingDirectory veya özel drop-in varsa otomatik geçişi çalıştırmayın.

1. Eski botta aktif videonun, bellek kuyruğunun ve ton seçimi bekleyen isteklerin bitmesini bekleyin; bakım sırasında yeni mesaj göndermeyin. Eski botun RAM kuyruğu diske yedeklenemez; bu yüzden boş kuyruk operatör tarafından doğrulanmalıdır. Diske yazılmış kuyruklar/çalışma dosyaları tümüyle korunur. Cgroup v2 ve `systemctl freeze` desteği gereklidir; destek yoksa script eski servisi değiştirmeden durur.
2. `sudo systemctl show rlstg-bot.service -p WorkingDirectory -p FragmentPath -p DropInPaths` ile eski servisi doğrulayın. `df -h /opt /var/lib` ile tam eski ağaç yedeği (venv dahil), veri kopyası ve yeni venv için yeterli alanı denetleyin. `/opt/rlstg-asist` yeni checkout, `/etc/rlstg.env` ve `/var/lib/rlstg/data` ise henüz kullanılmıyor olmalıdır. Dolu hedeflere otomatik birleştirme/üzerine yazma yapılmaz.
3. Eski servisi silmeden veya elle durdurmadan, yalnız şu yolu kullanın (temiz VDS bootstrap komutunu eski VDS'de çalıştırmayın):

```sh
sudo git clone --branch main https://github.com/cceyy90/rlstg-asist.git /opt/rlstg-asist
sudo python3 /opt/rlstg-asist/deploy/migrate-vds.py --confirm-idle
```

Özel depo için sunucunun kendi GitHub erişimi önceden hazır olmalıdır; token'ı URL'ye/komut satırına yazmayın. Zaten checkout varsa yeniden klonlamayın; origin/main kaynağını inceleyip doğrulamadan script'i çalıştırmayın.

Script önce kaynak `.env` ve servis WorkingDirectory/aktifliğini doğrular. `.env`'yi `/etc/rlstg.env`'ye kopyalar; yeni release/venv hazırlığını eski servis çalışırken, servis/birim/current değiştirmeden yapar. Ardından eski cgroup'u dondurur ve çalışan alt worker olmadığını doğrular. Eski ağacın tamamını (gizli dosyalar, `.env`, `data/`, `pending/`, disk kuyrukları ve çalışma dosyaları dahil) `/var/lib/rlstg/migration-backups/legacy-*/source` altına kopyalar ve dosyaları byte düzeyinde doğrular; yedek 0700 root alanındadır. Eski unit dosyaları da yedeklenir.

Yedek doğrulanınca eski servis durdurulur. `data/` kalıcı veri dizinine aktarılır; kökteki `pending/` de `data/pending/` ile çakışma kontrolüyle birleştirilir. Aynı isimde farklı içerik varsa geçiş iptal edilir. Diğer çalışma/kuyruk dosyaları tam yedekte korunur ve `/var/lib/rlstg/legacy-work` bu korumalı kopyaya işaret eder. Bunlar körlemesine yeni pipeline'a verilmez. Yeni botun ilk başarılı Telegram `getUpdates` yanıtı systemd readiness'i tamamlamalıdır.

4. Başarıdan sonra Telegram `/surum`, `/restart` ve örnek bir iş ile operatör doğrulaması yapın. **Eski `/home/rlstg/rlstg-asist` veya yedekleri silmeyin.** Script hiçbir eski kaynak dosyasını silmez. Hata halinde dondurulan eski servis çözülür; cutover başladıysa unit dosyaları geri yüklenir ve eski servis başlatılarak aktifliği doğrulanır. Yeni hedefte kalan tanı/veri kopyalarını tekrar çalıştırmadan önce inceleyin; otomatik silinmez veya üzerine yazılmaz. Eski servisin yeniden başlaması da başarısızsa script hata verir; bunu başarılı geçiş saymayın.

Kurulum kaynakları `origin/main` commit'inden üretir. Özel depolarda başlangıç klonunun GitHub erişimi ayrıca hazır olmalıdır. GitHub güncelleme erişimini kurmak/yenilemek için sunucunun kendi terminalinde:

```sh
sudo bash /opt/rlstg-asist/current/deploy/configure-github-token.sh
# Değiştirmek için aynı komuta --replace ekleyin.
```

## Yerleşim

- Kod: `/opt/rlstg-asist/releases/<sha>`; etkin sürüm: `current` symlink'i.
- Kalıcı veri: `/var/lib/rlstg/data`; release'lerdeki `data` buraya bağlanır.
- Bot sırları: `/etc/rlstg.env`, root:rlstg 0640.
- GitHub sırrı: `/etc/rlstg.github.env`, root:root 0600.
- Root journal/checkpoint lease: `/var/lib/rlstg/update`, root:rlstg 0750.
- Bot istek/durum/checkpoint yanıtı ve bildirim kilidi: `update/bot`, root:rlstg 0770. Bot üst dizine yazamaz; journal/lease silemez.
- Paylaşılan bakım kilidi: `/run/lock/rlstg/update.lock`.
- Root-only ön kontrol kayıtları: `/var/log/rlstg-update`.

## İşleyiş

Yetkili Telegram sohbetinde `/guncelle` isteği root systemd güncelleyicisine iletilir. `/surum` etkin sürümü gösterir; `/restart` yeniden başlatma içindir. Bot root olarak çalışmaz. `/restart` için sudoers yalnız `/usr/bin/systemctl --no-block restart rlstg-bot.service` sabit komutuna izin verir; başka unit, shell, start veya güncelleme yetkisi verilmez.

Güncelleyici güvenilir origin, temiz izlenen dosyalar, yeni release'e ayrı venv/bağımlılık kurulumu, derleme/import ve Telegram `getMe` kontrollerini yapar. Tamamlanmamış staging yeniden kullanılmaz. Bot checkpoint ile boşta olduğunu doğrulamadan geçiş yapılmaz; monotonic saatle en fazla 300 saniye beklenir; süre dolarsa servis durdurulmadan güncelleme reddedilir. Worker dequeue/running geçişi, checkpoint onayı ve gelen mesajın kuyruğa eklenmesi aynı kilitle korunur. Kuyruk boşalmadan onay verilmez; normal mesaj kabulü drain sırasında devam eder. Yalnız onaydan sonra polling/worker duraklatılır; işlenmeyen Telegram offset ilerletilmez ve açılışta bekleyen Telegram mesajları silinmez. `current` atomik değiştirilir ve ilk başarılı `getUpdates` yanıtından sonra gönderilen systemd `READY=1` beklenir (`getMe`/`deleteWebhook` readiness değildir); başarısızlıkta önceki release'e dönülür. Kalıcı veriler ve sırlar güncelleme sırasında değiştirilmez.

Açılışta `rlstg-recovery.service`, bottan önce yarım kalmış journal'ı denetler ve gerekirse eski release'i seçer. Bozuk journal otomatik silinmez; müdahale gerektirir. Bu servis botu kendi içinden başlatmaz (systemd bağımlılık döngüsünü önler).

## Tanı

```sh
systemctl status rlstg-bot rlstg-update.path rlstg-recovery
sudo journalctl -u rlstg-update -u rlstg-bot -u rlstg-recovery -n 100
sudo python3 /usr/local/libexec/rlstg/surum_kurtarma.py --kontrol
sudo ls -la /var/log/rlstg-update
```

Tanı çıktılarını paylaşmadan önce sırları temizleyin. Journal/kilit dosyalarını çalışan güncelleyici varken elle silmeyin.

## Geliştirici doğrulaması

`pytest -q`; gerçek `rlstg` kimliğiyle izin ve sudoers eşleşme testleri de sandbox içinde çalışır (gerçek restart çalıştırılmaz). güncelleme entegrasyon testleri gerçek Git ve shell güncelleyicisini kullanır, Telegram/systemd/pip ağ ve servis davranışlarını taklit eder. Root veya parolasız sudo gerekir. Bu testler gerçek VDS/systemd ve canlı Telegram doğrulamasının yerine geçmez.
