# wparchive — Salt-okunur WhatsApp Kişisel Arşivi

Ana WhatsApp hesabına **bağlı bir cihaz** olarak çalışan, **hiçbir yazma işlemi
yapmayan** arşiv sistemi: gelen tüm mesajlar anında SQLite'a yazılır,
"herkes için silinen" mesajların **orijinal içeriği korunur**, medya
**sıkıştırılarak** `/mnt/wparsiv` altında SHA-256 ile tek kopya olarak
saklanır, her şey **aranabilir**dir (FTS5 + web arayüzü).

## Mimari

```
/home/omer/wparchive/                # kod
├── config.toml                      # ayarlar (kök /mnt/wparsiv)
├── wparchive/
│   ├── config.py      ayar yükleyici
│   ├── client.py      neonize (whatsmeow) köprüsü, QR, yeniden bağlanma
│   ├── normalize.py   olay → kayıt dönüşümü (kütüphaneden bağımsız)
│   ├── store.py       SQLite şema + transaction + arama + yedek
│   ├── media.py       ThreadPool: indirme + sıkıştırma + dedup
│   ├── revoke.py      "herkes için silme" işleyicisi
│   ├── export.py      gecelik Markdown dökümleri
│   ├── web.py         FastAPI arama arayüzü (127.0.0.1:8080)
│   └── __main__.py    CLI: run|web|export|backup|init
└── tests/             birim + sahte-olay testleri

/mnt/wparsiv/                         # arşiv kökü (ext4, 700)
├── db/wparchive.sqlite               # ana veritabanı (WAL)
├── media/<sha[0:2]>/<sha>.<ext>      # sıkıştırılmış medya (tek kopya)
├── export/<grup-slug>/<YYYY-MM-DD>.md
├── backup/wparchive-*.sqlite         # gecelik yedek (14 gün)
└── session/                          # neonize oturumu + qr.png (700)
```

## Salt-okunur garantisi

Kod WhatsApp'a **asla** yazmaz: mesaj gönderilmez, grup değiştirilmez, profil
güncellenmez. Kullanılan tek "giden" işlem medya **indirme** (okuma) isteğidir.
Doğrulama:

```bash
grep -RnoE "\.(send|reply|revoke|edit|delete|leave|join|create|set|update|upload|mark_read|pin_message)[a-z_]*\(" wparchive/ | grep -v tests
# beklenen çıktı: boş (yalnızca tanım satırları/yorumlar)
```

Not: kaynakta geçen `send_`/`group`/`delete` dizgileri, yalnızca neonize
paketinin kendisindeki metot adlarının listelenmesinden (introspection) veya
alan adlarından (`is_deleted`, `deleted_at`, `'group'` sohbet-türü etiketi,
`mark_deleted` DB güncellemesi) ibarettir; hiçbiri çağrılmaz.

## Veri modeli (özet)

- `chats(id, jid UNIQUE, name, kind CHECK IN ('group','dm','status','other'), created_at)`
- `contacts(jid PK, phone, saved_name, push_name, updated_at)`
- `media(sha256 PK, path, mime, orig_size, stored_size, width, height, duration, compressed)`
- `messages(..., UNIQUE(chat_id, msg_id), is_deleted, deleted_at, deleted_by, deletion_note, raw_json)`
- `messages_fts` — FTS5 external-content (`content='messages'`), trigger'lı
- `events` — ham olay özeti + zaman

**KURAL:** silinen mesajın `text`/`caption`/`media_sha256` ASLA silinmez;
yalnızca `is_deleted=1, deleted_at, deleted_by, deletion_note` güncellenir.
Orijinal hiç arşivlenmemişse `deletion_note='original_missing'` ile bir
mezar taşı satırı tutulur; orijinal daha sonra history sync ile gelirse metin
doldurulur ve not `original_recovered_later` olur.

## Medya filtreleri

| tür | işlem |
|---|---|
| foto | Pillow → RGB, en uzun kenar ≤1600 px (LANCZOS), WebP q80 method4; GPS EXIF silinir, çekim tarihi korunur |
| video | ffmpeg → yükseklik ≤720 (`min(720,ih)`), libx264 crf28 preset medium, aac 96k, +faststart, metadata temizlenir |
| ses | Opus 24 kHz mono, bitrate 24k |
| sticker | WebP olduğu gibi |
| belge | **olduğu gibi** (hiç sıkıştırılmaz) |

Sıkıştırılmış sonuç orijinalden büyük/küçük eşitse **orijinal** saklanır
(`compressed=0`). Dedup: orijinal ham verinin SHA-256'sı → `media/<sha[0:2]>/`.
İndirme/sıkıştırma hatasında mesaj yine yazılır, `media_sha256` boş kalır,
`events` tablosuna `media_error` yazılır.

## Yeniden bağlanma

Bağlantı koptuğunda üstel geri çekilme: 5, 10, 20, 40, 80, 160, 300 sn (max
300). 60 sn'den uzun yaşayan bağlantı sonrası geri çekilme sıfırlanır.
Oturum geçersiz olursa (LoggedOut) oturum dosyası `.invalid-<zaman>` olarak
taşınır ve **QR akışı yeniden başlar**. Pairing tamamlanmadan 12+ QR yenilenir
ise istemci durur ve uyarı loglar (journal'da `qr_flood`).

## Kurulum (yapılmış)

1. `python3 -m venv /home/omer/wparchive/.venv` + `pip install neonize pillow fastapi uvicorn qrcode[pil]`
2. `pip install -e /home/omer/wparchive` (editable paket)
3. `python -m wparchive init` → dizinler + şema (700/600)
4. Kullanıcı systemd birimleri `~/.config/systemd/user/` içine kuruldu.

## QR eşleştirme — CANLI TEST (kullanıcı adımları)

1. Telefonda WhatsApp → **Ayarlar → Bağlı Cihazlar → Cihaz Bağla**.
2. Bilgisayarda servisi başlat (ilk kez):
   ```bash
   systemctl --user start wparchive.service
   ```
3. QR görüntüsünü aç:
   ```bash
   xdg-open /mnt/wparsiv/session/qr.png        # ya da
   base64 -d /mnt/wparsiv/session/qr.base64 > /tmp/qr.png
   ```
   QR ~20 saniyede bir yenilenir; dosya her tazelemede güncellenir.
   Terminale de basılmasını istersen: `systemctl --user stop wparchive.service
   && /home/omer/wparchive/.venv/bin/python -m wparchive run --show-qr`
4. QR'ı telefonla okut. Eşleşme tamamlanınca `qr.png`/`qr.base64` silinir ve
   oturum `/mnt/wparsiv/session/wparchive_neonize.db` içinde saklanır
   (artık tekrar QR gerekmez).
5. Kontrol: `journalctl --user -u wparchive.service -f` → `connected` satırı.
   `curl -s 127.0.0.1:8080/health` → mesaj sayısı artıyor mu bak.
6. Canlı test listesi:
   - [ ] Kendine başka bir telefondan mesaj → `curl 127.0.0.1:8080/search?q=...`
   - [ ] Foto gönder → `ls /mnt/wparsiv/media/<xx>/` (webp, ≤1600px)
   - [ ] Video gönder → ffprobe ile ≤720p kontrolü
   - [ ] Mesajı telefonda **herkes için sil** → arama arayüzünde metin +
         `[SİLİNDİ]` etiketi, `is_deleted=1`
   - [ ] `systemctl --user restart wparchive.service` → mesajlar **çift
         yazılmaz** (UNIQUE(chat_id,msg_id))
   - [ ] Gece 03:00 yedeği: `ls /mnt/wparsiv/backup/`

## Servis yönetimi

```bash
systemctl --user start wparchive.service        # arşivleyici (WhatsApp bağlantısı)
systemctl --user start wparchive-web.service    # arama arayüzü :8080
systemctl --user stop|restart|status wparchive.service
journalctl --user -u wparchive.service -f       # canlı log
systemctl --user list-timers                    # export 02:30 / backup 03:00
```

Arama arayüzü: <http://127.0.0.1:8080> — uç noktalar:
`GET /search?q=&chat=&sender=&from=&to=&deleted=0|1`,
`GET /chat/{id}?page=`, `GET /media/{sha256}` (yol yalnızca DB'den gelir;
sha hex64 doğrulanır → path traversal imkânsız), `GET /chats`, `GET /health`.

Manuel komutlar:

```bash
/home/omer/wparchive/.venv/bin/python -m wparchive export --days 2
/home/omer/wparchive/.venv/bin/python -m wparchive export --all
/home/omer/wparchive/.venv/bin/python -m wparchive backup
```

## Yedek + bekletme

`wparchive-backup.timer` her gece 03:00'te SQLite **backup API** ile tutarlı
anlık görüntü alır → `/mnt/wparsiv/backup/wparchive-<stamp>.sqlite`; en yeni
14 yedek korunur (config: `keep_backups_days`). `wparchive-export.timer`
02:30'da dün+bugün Markdown dökümünü üretir. Disk `%90`'ı aşarsa journal +
`events` tablosuna uyarı yazılır (isteminde 10 dk'da bir kontrol).

## Testler

```bash
cd /home/omer/wparchive && .venv/bin/python -m pytest tests/ -q
```

42 test: şema/FTS, tekrar eleme (UNIQUE), revoke (bulunan/bulunamayan/mezar
taşı kurtarma), transaction rollback, foto WebP+EXIF-GPS, video 720p (gerçek
ffmpeg), ses Opus, sticker/belge olduğu gibi, sıkıştırma işe yaramazsa
orijinali saklama, indirme hatası olayı, export Markdown + `[SİLİNDİ]`, web
uç noktaları + path-traversal, sahte-olay uçtan uca pipeline.

## Bilinen sınırlar

- XMP içindeki GPS etiketleri temizlenmez (foto EXIF GPS temizlenir; video
  metadata tamamen atılır).
- Telefon ↔ LID jid eşlemesi yapılmaz; jid'ler geldiği biçimiyle saklanır.
- Mesaj **düzenlemeleri** arşivlenmez (orijinal korunur; `events`'e
  `message_edit` yazılır).
- Medya indirme yalnızca 1 işte sıralanır (FFI güvenliği), sıkıştırma paralel.
- Durum (status) mesajları `status@broadcast` olarak `kind='status'` ile
  arşivlenir.
