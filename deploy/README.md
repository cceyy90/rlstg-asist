# VDS kurulumu ve güvenli güncelleme

Ubuntu/Debian, Python 3.10+ ve systemd içindir. Gerçek sunucuda kurulum root yetkisi ve ağ erişimi gerektirir.

## Kurulum

Bu değişiklikler `main` dalına alındıktan sonra temiz VDS'de:

```sh
curl -fsSL https://raw.githubusercontent.com/cceyy90/rlstg-asist/main/deploy/bootstrap.sh | sudo bash
```

Kurulum sırları terminal üzerinden ister; bunları sohbet, Git veya komut argümanlarında paylaşmayın. Ortam değişkenleri `rlstg.env.example` dosyasında açıklanır. Mevcut checkout'u geçirmeden önce veri ve ortam dosyasının yedeğini alın:

```sh
sudo bash /opt/rlstg-asist/deploy/install.sh
sudo bash /opt/rlstg-asist/current/deploy/install.sh --converge
```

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
- İstek/checkpoint/journal: `/var/lib/rlstg/update`.
- Paylaşılan bakım kilidi: `/run/lock/rlstg/update.lock`.
- Root-only ön kontrol kayıtları: `/var/log/rlstg-update`.

## İşleyiş

Yetkili Telegram sohbetinde `/guncelle` isteği root systemd güncelleyicisine iletilir. `/surum` etkin sürümü gösterir; `/restart` yeniden başlatma içindir. Bot root olarak çalışmaz.

Güncelleyici güvenilir origin, temiz izlenen dosyalar, yeni release'e ayrı venv/bağımlılık kurulumu, derleme/import ve Telegram `getMe` kontrollerini yapar. Tamamlanmamış staging yeniden kullanılmaz. Bot checkpoint ile boşta olduğunu doğrulamadan geçiş yapılmaz; bekleme süresi dolarsa güncelleme reddedilir. `current` atomik değiştirilir ve systemd `READY=1` beklenir; başarısızlıkta önceki release'e dönülür. Kalıcı veriler ve sırlar güncelleme sırasında değiştirilmez.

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

`pytest -q`; güncelleme entegrasyon testleri gerçek Git ve shell güncelleyicisini kullanır, Telegram/systemd/pip ağ ve servis davranışlarını taklit eder. Root veya parolasız sudo gerekir. Bu testler gerçek VDS/systemd ve canlı Telegram doğrulamasının yerine geçmez.
