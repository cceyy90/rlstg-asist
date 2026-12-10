# indtkp-asist ile ortak güncelleme standardı

## Referans ve kısa karşılaştırma

Kaynak: `cceyy90/indtkp-asist`, main commit **1f97a815b848a2d7f7f9b548239a2805ecb2f665**.
Bu entegrasyon referans dosyaları temel alır; çalışma anında diğer depodan kod indirmez.

| Alan | Önceki PR #9 | Bu revizyon / indtkp standardı |
|---|---|---|
| Güncelleme | Ayrı yazılmış updater/protokol | Referans `deploy/update.sh` ve `updateflow.py` yapısı: istek → path → root updater → stage/venv → ön kontrol → checkpoint → yedek → atomik geçiş → readiness |
| Restart | sudoers ile systemctl | Botun güvenli çıkışı, süreç çıkana kadar bakım kilidi, systemd `Restart=always`; sudo yok, fetch/update yok |
| Yedek | Yalnız ayrı VDS geçiş yedeği | Referans `backup.py`: OpenSSL CMS AES-256-GCM + manifest + doğrulama; hata varsa geçiş yok |
| Rollback/kesinti | Ayrıca Python kurtarıcı ve boot recovery servisi | Aynı updater içindeki `rollback_and_fail`, EXIT trap ve `recover_interrupted_switch`; ayrı servis yok |
| Durum/izin | Ayrı bot alt dizini ve izin yardımcısı | Referanstaki `update-*.json` dosyaları ve servis kullanıcısına ait durum dizini; root'a ait ortak bakım kilidi |
| Release temizliği | Ayrı uygulama | Referans `deploy/prune-releases.py`, yalnız başarılı readiness sonrasında |

`deploy/install.sh`, `deploy/configure-github-token.sh`, `deploy/git-askpass.sh` ve update unit'i de referanstan uyarlanmıştır. Referansın token yenileme Telegram özelliği, Actions handoff'u ve Telethon cursor/legacy journal doğrulaması bu projeye taşınmaz: bunlar rlstg video botunun ihtiyacı değildir. Başka projeler veya Otoxtra entegrasyonu değiştirilmez.

### Zorunlu teknik farklar

- Telethon yerine mevcut Bot API long polling kullanılır. Ön kontrol `python -m telegram.saglik --check`; readiness yalnız ilk başarılı `getUpdates` yanıtıdır, `getMe`/`deleteWebhook` değildir. Sonuç bildirimi senkron Bot API adaptörüdür.
- Telethon cursor checkpoint'i yerine mevcut video worker/kuyruk boşluğu, dequeue ve onay aynı kilitle korunur. En fazla **300 saniye** beklenir; iş bitmezse servis durdurulmadan güncelleme iptal edilir. Kuyruk ve video işleme yapısı değişmez; güncelleme istenirken normal mesaj kabulü sürer. Onay sonrası polling duraklar; işlenmeyen offset ilerletilmez.
- Referansın dört küçük dosyası yerine `.env`, GitHub sır dosyası ve kalıcı `data/` ağacı yedeklenir (pending/disk kuyrukları dahil). Büyük videoları RAM'e yüklememek için arşiv/hash akışı parça parça okunur; şifreleme/manifest/doğrulama standardı aynıdır. Boş dizinler ve izin metadata'sı korunur; desteklenmeyen symlink/özel dosyada sessiz atlama yerine güncelleme iptal edilir.
- Dağıtım adları/yolları rlstg içindir. `/home/rlstg/rlstg-asist` eski kurulumuna yönelik `migrate-vds.py` yalnız tek seferlik veri aktarım adaptörüdür; güncelleme zincirinde çalışmaz veya servis eklemez.
- Testlerde bulunan yarım venv/pip hatasının başarı sayılmaması için açık hata kontrolü ve staging tamamlanma damgası tutulmuştur. Telethon'a özgü, videoyu kesebilecek SIGTERM legacy fallback'i yoktur.

**Sonuç:** Ayrı recovery/privilege/izin mimarisi yoktur; rlstg artık referansla aynı güncelleme standardının video-bot adaptasyonunu kullanır. Birebir byte eşitliği iddia edilmez; yukarıdaki teknik farklar bilinçlidir. Bu PR iki depoyu otomatik eşzamanlayan yeni bir framework oluşturmaz.

## Yerleşim ve kurulum

Ubuntu, Python 3.10+, systemd ve OpenSSL 3+ gerekir. Bu komutlar yalnız açık operatör onayı ve değişikliklerin main'e alınmasından sonra uygulanır. **Bu çalışma sırasında gerçek VDS/systemd veya canlı Telegram testi yapılmadı; VDS'ye bağlanılmadı.**

Temiz VDS (eski VDS için aşağıdaki geçiş prosedürünü kullanın):

```sh
sudo git clone --branch main https://github.com/cceyy90/rlstg-asist.git /opt/rlstg-asist
sudo bash /opt/rlstg-asist/deploy/install.sh
```

Örnekten oluşturulan `/etc/rlstg.env` alanlarını sunucunun kendi terminalinde doldurup kurucuyu tekrar çalıştırın. Sırları sohbet, Git, URL veya komut argümanlarında paylaşmayın. GitHub read token'ı `deploy/configure-github-token.sh` ile root terminalinde ayarlanır. `/guncelle` yetkisi için `ALLOWED_CHAT_IDS` boş olmamalıdır.

- Kod: `/opt/rlstg-asist/releases/<sha>`; etkin kod: `current` symlink'i.
- Veri: `/var/lib/rlstg/data`; release `data` bağlantısı buraya gider.
- Sırlar: `/etc/rlstg.env` root:rlstg 0640, `/etc/rlstg.github.env` root:root 0600.
- Durum/checkpoint/transaction: `/var/lib/rlstg/update`, rlstg:rlstg 0750 (referansın servis-kullanıcısı durum modeli).
- Bakım kilidi: `/run/lock/rlstg/update.lock`, root:rlstg 0660; root'a ait dizinde bot kilidi silemez/değiştiremez.
- Yedek: `/var/backups/rlstg` root:root 0700; tanı: `/var/log/rlstg-update` root:root 0700. Eski unit durumunda referanstaki `.git` altı root-only fallback kullanılır.

### Şifreli kalıcı veri yedeği

Referansta olduğu gibi güncellemeden önce **yalnız public X.509 alıcı sertifikası** `/etc/rlstg-backup-recipient.pem` yolunda root:root 0644 olarak kurulmalıdır. Private key VDS'ye konmaz. Sertifika yok/geçersizse güncelleme eski servisi geri başlatır ve release değiştirmez. İlk kurulum sertifika eksikliğini uyarı olarak bildirir.

Anahtar ve sertifikayı yalnız güvenilir, VDS dışındaki operatör makinesinde üretin; örnek:

```sh
openssl req -x509 -newkey rsa:3072 -keyout rlstg-backup-private.pem \
  -out rlstg-backup-recipient.pem -days 365 -subj '/CN=rlstg-backup'
```

Private key'i şifreli/offline saklayın. VDS'ye yalnız `.pem` public sertifikayı güvenli aktarın ve root terminalinde izinlerini ayarlayın. Envelope kontrolü tam decrypt kanıtı değildir; gerçek geri açma doğrulaması private key'in bulunduğu operatör makinesinde yapılır.

## Mevcut `/home/rlstg/rlstg-asist` VDS'si için tek geçiş prosedürü

**Onay olmadan çalıştırmayın. Eski kurulumda temiz-VDS installer'ını doğrudan çalıştırmayın.**

1. Aktif videonun, RAM kuyruğunun ve ton seçimi bekleyen isteklerin bitmesini bekleyin; bakım sırasında yeni mesaj göndermeyin. Eski botun RAM kuyruğu disk kopyasıyla kurtarılamaz. Diskteki kuyruk/pending/çalışma dosyaları tam yedekle korunur.
2. `sudo systemctl show rlstg-bot.service -p WorkingDirectory -p FragmentPath -p DropInPaths` ile eski servisi doğrulayın. WorkingDirectory `/home/rlstg/rlstg-asist` olmalıdır. Özel drop-in/farklı servis varsa otomatik geçişi kullanmayın. `df -h /opt /var/lib` ile tam eski ağaç (venv dahil), veri kopyası, şifreli yedek ve yeni venv için alanı denetleyin. Geçiş adaptörü cgroup v2 ve `systemctl freeze` gerektirir; yoksa eski kurulumu değiştirmeden iptal eder.
3. Main'e alım ve açık onaydan sonra:

```sh
sudo git clone --branch main https://github.com/cceyy90/rlstg-asist.git /opt/rlstg-asist
sudo python3 /opt/rlstg-asist/deploy/migrate-vds.py --confirm-idle
```

Özel repo erişimi sunucuda önceden hazır olmalıdır. Mevcut checkout varsa yeniden klonlamayın; doğrulamadan üzerine yazmayın. Dolu hedef `.env`/veri/current varsa script durur.

Script eski `.env` ve servis kimliğini doğrular; yeni release'i eski servis çalışırken hazırlar. Dondurulan eski cgroup'da alt worker varsa iptal eder. Kaynak ağacın tamamını (gizli dosyalar, `.env`, `data/`, kök `pending/`, disk kuyrukları ve çalışma dosyaları) `/var/lib/rlstg/migration-backups/legacy-*/source` içine byte düzeyinde doğrulayarak yedekler; unit dosyalarını saklar. Eski kaynak silinmez.

Yedek sonrası servis durdurulur; `data/` kalıcı yere kopyalanır ve kök `pending/` çakışma kontrollü birleştirilir. Farklı içerikli aynı dosya üzerine yazılmaz. Diğer çalışma/kuyruk dosyaları root-only tam yedekte, `legacy-work` bağlantısıyla korunur; körlemesine yeni pipeline'a verilmez. Yeni servis gerçek polling readiness'i tamamlamalıdır. Hata halinde eski unit'ler geri yüklenir, eski servis başlatılır ve aktifliği doğrulanır. Eski servis de başlayamazsa script bunu başarı saymaz; manuel müdahale gerekir. Tamamlanmayan yeni hedef kopyaları otomatik silinmez/üzerine yazılmaz.

4. Başarıdan sonra operatör `/surum`, `/restart` ve bir örnek işi doğrular; public yedek sertifikasını kurar. **Eski kaynak ve yedekleri silmeyin.** Geçişi yeniden denemeden önce kalan hedefleri inceleyin.

## Güncelleme, restart ve kesinti

- `/guncelle`: yalnız yetkili sohbet; `update-request.json` → path unit → updater. Stage/venv/sağlık → güvenli worker checkpoint → eski servis stop → doğrulanan şifreli yedek → symlink geçişi → readiness. Hata halinde eski release geri seçilip servis başlatılır.
- `/restart`: güncelleme/fetch/yedek/sudo çalıştırmaz. Aktif iş/kuyruk varsa reddedilir; boşta ise ortak kilit süreç çıkana kadar tutulur ve systemd botu yeniden başlatır.
- Kesinti: referans gibi EXIT trap toparlar; ani güç kaybında transaction bir **sonraki updater çağrısında** yeniden doğrulanır/toparlanır. Yeni bir boot recovery servisi yoktur. Bozuk/uyuşmayan transaction'da otomatik geçiş yapılmaz. `sudo bash /opt/rlstg-asist/current/deploy/update.sh` manuel update/recovery yoludur; salt-okunur kontrol komutu değildir.

Tanı: `sudo journalctl -u rlstg-update -u rlstg-bot -n 100`. Günlükleri paylaşmadan sırları temizleyin; çalışan bakım sırasında lock/transaction dosyalarını elle silmeyin.

## Testler

`pytest -q`; ortak şifreli yedek testleri de referanstan uyarlanmıştır. Entegrasyon testleri gerçek Git/shell/OpenSSL, sahte systemd/Telegram/pip kullanır. Gerçek `rlstg` kimliğiyle durum yazımı sandbox içinde sınanır. VDS'de kurulum/güncelleme/rollback veya canlı Telegram doğrulaması yapılmış sayılmaz. Test çıktısı/log/medya/anahtarlar Git'e eklenmez.

### PR içi ikinci sadeleştirme denetimi

Referans dosyalar, üretim çağrıları ve test çağrıları birlikte tarandı; sırf önceki revizyonda yazıldığı için katman tutulmadı.
- `/guncelle` için video/ton `PENDING` listesine yazan ikinci tekrar engeli kaldırıldı; tek otorite ortak flock + request/status protokolüdür. Kullanılmayan açılış duyurusu, checkpoint temizleme API'si ve bildirim taşıma bayrağı silindi.
- Sağlık adaptöründe tek `--check` komutu kaldı; kullanılmayan `--hazir`, ağ kontrolünü atlama modu ve çağrılmayan parametre/yol sarmalları kaldırıldı. Testler ağı üretim bayrağıyla kapatmak yerine Telegram yanıtını taklit eder.
- Eski test katmanındaki ikinci checkpoint botu, miras kilit sarmalayıcısı, kilidi silip yeniden yaratma ve ayrı recovery çağrı taklidi kaldırıldı. `test_deploy_review.py` silindi; farklı yarış/izin/geçiş/readiness senaryoları ana akış testlerine taşındı. Yinelenen başarı/veri/rollback senaryoları birleştirildi; gerçekte budama sınamayan test kaldırıldı.
- Kalan rlstg'ye özgü üretim kodu Bot API bildirim/readiness, video worker checkpoint'i (300 saniye sınırı), büyük veri için akışlı/dizinli yedek ve onaylı eski VDS geçiş adaptörüdür. Üç referans unit dışında servis yoktur.
