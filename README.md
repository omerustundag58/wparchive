# wparchive — Salt-okunur WhatsApp Kişisel Arşivi

Ana WhatsApp hesabına **bağlı bir cihaz** olarak çalışan, **hiçbir yazma işlemi
yapmayan** arşiv sistemi: gelen tüm mesajlar anında SQLite'a yazılır,
"herkes için silinen" mesajların **orijinal içeriği korunur**, medya
**sıkıştırılarak** arşiv kökü altında SHA-256 ile tek kopya olarak saklanır,
her şey CLI, web arayüzü ve **MCP** üzerinden **salt-okunur** aranabilir.

Birincil arayüz artık `wparchive` komutudur. Web arayüzü ve MCP sunucusu aynı
salt-okunur sorgu katmanını (`ArchiveService`) kullanır.

## Mimari

```
/home/omer/wparchive/                # kod
├── pyproject.toml                   # bağımlılıklar + wparchive konsol betiği
├── wparchive/
│   ├── config.toml    ayarlar (kök: /home/omer/wparsiv; gitignored)
│   ├── config.py      ayar yükleyici (TOML + WPARSIV_ROOT)
│   ├── client.py      neonize (whatsmeow) köprüsü, QR, yeniden bağlanma
│   ├── normalize.py   olay → kayıt dönüşümü (kütüphaneden bağımsız)
│   ├── store.py       SQLite şema + transaction + arama + yedek
│   ├── media.py       ThreadPool: indirme + sıkıştırma + dedup + indirme limiti
│   ├── revoke.py      "herkes için silme" işleyicisi
│   ├── backup.py      katmanlı yedek saklama + gzip
│   ├── service.py     salt-okunur sorgu katmanı (CLI + MCP + web)
│   ├── doctor.py      salt-okunur sağlık/durum kontrolleri (doctor)
│   ├── mcp_server.py  MCP sunucusu (stdin/stdout veya streamable-http)
│   ├── export.py      gecelik Markdown dökümleri
│   ├── web.py         FastAPI arama arayüzü (127.0.0.1:8081)
│   └── __main__.py    CLI: run|web|export|backup|init|search|chats|messages|stats|doctor|mcp|...
└── tests/             birim + sahte-olay + CLI/MCP testleri

/home/omer/wparsiv/                   # arşiv kökü (700; config ile değişir)
├── db/wparchive.sqlite               # ana veritabanı (WAL)
├── media/<sha[0:2]>/<sha>.<ext>      # sıkıştırılmış medya (tek kopya)
├── export/<grup-slug>/<YYYY-MM-DD>.md
├── backup/wparchive-*.sqlite(.gz)    # saatlik anlık görüntüler, katmanlı saklama
└── session/                          # neonize oturumu + qr.png (700)
```

## Kurulum

```bash
python3 -m venv /home/omer/wparchive/.venv
/home/omer/wparchive/.venv/bin/pip install -e /home/omer/wparchive
/home/omer/wparchive/.venv/bin/wparchive --help
```

`pip install -e .` konsol betiğini `.venv/bin/wparchive` olarak kurar.
İsterseniz kabuğunuzda alias/symlink kullanabilirsiniz:

```bash
alias wparchive=/home/omer/wparchive/.venv/bin/wparchive
# veya: ln -s /home/omer/wparchive/.venv/bin/wparchive ~/.local/bin/wparchive
```

İlk kurulum / dizinler ve şema:

```bash
wparchive -c /home/omer/wparchive/wparchive/config.toml init
```

## CLI (birincil arayüz)

Tüm komutlar `-c PATH` ile farklı bir config dosyası kabul eder; varsayılan
`wparchive/config.toml`. Loglar her zaman `stderr`'e gider (özellikle MCP
stdio için `stdout` temiz kalır).

```bash
W="wparchive -c /home/omer/wparchive/wparchive/config.toml"

$W run [--show-qr]        # arşivleyici (WhatsApp bağlantısı; systemd servisi)
$W web                    # FastAPI arama arayüzünü ön planda çalıştır (:8081)
$W web start              # web arayüzünü arka planda başlat (systemd user)
$W web stop               # web arayüzünü durdur (RAM/CPU serbest kalır)
$W web restart            # yeniden başlat
$W web status             # çalışıyor mu + otomatik başlangıç durumu
$W init                   # dizinler + veritabanı şeması
$W export --days 2        # son N gün Markdown
$W export --date 2026-12-14
$W export --all           # en eski mesajın gününden bugüne tüm günler
$W backup                 # SQLite backup API + katmanlı saklama/gzip
$W sync-names             # oturum DB'sinden isim/kişi geri doldurma
$W db-optimize            # FTS5 optimize + WAL checkpoint
$W search "kedi" [--chat ID|JID] [--sender ...] [--from YYYY-MM-DD]
                    [--to YYYY-MM-DD] [--deleted any|0|1] [--kind ...]
                    [--type text|audio|document|media|image|video|sticker|...]
                    [--with-media any|yes|no]
                    [--page N] [--page-size N] [--json]
$W chats [--kind group|dm|channel|status|other] [--json]
$W messages CHAT_ID [--type ...] [--with-media any|yes|no]
                    [--page N] [--page-size N] [--json]
$W stats [--json]         # özet istatistikler (--json ile JSON)
$W doctor [--json]        # salt-okunur sağlık kontrolü (exit 0 sağlıklı, 1 kritik)
$W mcp [--transport stdio|streamable-http] [--host H] [--port P]
```

`search` FTS5 kullanır, silinen orijinal metinleri de bulur (`--deleted 1`
yalnız silinenleri, `0` silinmeyenleri, `any` tümünü). `--type` mesaj türünü
filtreler: `text` mesajlar, `audio` sesli mesajlar, `document` belgeler,
`media` görsel medya (resim+video+sticker), ayrıca `image`, `video`, `sticker`,
`reaction`, `poll`, `location`, `contact`, `other`. `--with-media yes|no`
medya dosyası arşivde olan/olmayan mesajları seçer. `--kind` sohbet türünü
(`group` gruplar, `dm` kişiler, `channel`, `status`, `other`) filtreler;
gönderen/kişi için `--sender`, belirli sohbet için `--chat` kullanılır.
Web arayüzünde aynı filtreler (sohbet türü, mesaj türü, sohbet, gönderen,
medya dosyası, tarih, silinme) formda ve sohbet görünümünde bulunur.
`messages` sayfa 1'de sohbetin en yeni sayfasını kronolojik sırada döner. Tüm okuma komutları
`raw_json` ve medya dosya yollarını dışarıda bırakır; medya yolu yalnızca
`stats`/`get_media` meta verisinde yerel olarak görünür.

### Sağlık kontrolü (`doctor`)

`wparchive doctor [--json]` arşiv kökünü **tamamen salt-okunur** kontrol eder.
SQLite kontrolleri arşiv kökü dışındaki geçici bir kopya üzerinde `mode=ro` +
`PRAGMA query_only=ON` ile çalışır (temiz DB kopyalanır, canlı WAL için SQLite
backup API kullanılır); şema/migration/WAL/checkpoint yazmaz, arşiv kökünde
dosya oluşturmaz/değiştirmez/silmez. Kontroller: DB `quick_check` ve
`foreign_key_check`, tablo sayımları, FTS5 tutarlılığı (`messages_fts_docsize`
shadow tablosu ile), kayıtlı eksik medya dosyaları (legacy yol çözümlemesiyle),
sahipsiz medya dosyaları, disk/DB boyutu, en yeni yedek yaşı ve yedek sayısı,
oturum DB'si. Kritik sorun varsa çıkış kodu `1`, sağlıklıysa `0` döner; uyarılar
çıkış kodunu değiştirmez. Bir kontrol beklenmeyen bir ortam/izin hatasıyla
çalışamazsa fail-closed davranılarak kritik sayılır (asla sağlıklı raporlanmaz).
`--json` stdout'a tek JSON belgesi yazar; loglar stderr'e gider.

## MCP desteği

`wparchive mcp` Python MCP SDK v2 (`mcp.server.mcpserver.MCPServer`) ile
**salt-okunur** bir MCP sunucusu başlatır. Tüm araçlar `read_only_hint=true`,
`destructive_hint=false`, `open_world_hint=false` işaretlidir ve yalnızca
SELECT/okuma sorguları yapar.

Araçlar:

- `wparchive_search_messages` — FTS5 arama; sohbet türü, mesaj türü (`text/audio/document/media/...`), medya dosyası, gönderen, tarih, silinme filtreleri + sayfalama
- `wparchive_recent_messages` — en yeni mesajlar (sohbet/mesaj türü ve medya filtresiyle)
- `wparchive_list_chats` — sohbetler + id/jid/kind/mesaj sayısı
- `wparchive_get_chat_messages` — bir sohbetin mesaj sayfası (mesaj türü/medya filtresiyle)
- `wparchive_get_message` — tek mesaj + medya meta verisi
- `wparchive_get_conversation_context` — bir mesajı öncesi/sonrasıyla kronolojik bağlam penceresi (hedef `is_target=true`, `before/after` 0–50 aralığına kırpılır)
- `wparchive_get_media` — sha256 ile medya kaydı (dosya var mı bilgisi)
- `wparchive_list_senders` — gönderenler + mesaj sayıları
- `wparchive_stats` — mesaj/sohbet/silinen/medya/disk istatistikleri

Varsayılan taşıma **stdio**'dur (istemci süreci başlatır). OpenCode / Claude
Desktop benzeri istemcilerde örnek yerel yapılandırma:

```json
{
  "mcpServers": {
    "wparchive": {
      "command": "/home/omer/wparchive/.venv/bin/wparchive",
      "args": [
        "-c", "/home/omer/wparchive/wparchive/config.toml",
        "mcp"
      ]
    }
  }
}
```

OpenCode'un `mcp` bölümünde yerel komut listesi olarak:

```json
{
  "mcp": {
    "wparchive": {
      "type": "local",
      "command": [
        "/home/omer/wparchive/.venv/bin/wparchive",
        "-c", "/home/omer/wparchive/wparchive/config.toml",
        "mcp"
      ],
      "enabled": true
    }
  }
}
```

HTTP taşıması (varsayılan `127.0.0.1:8082`, `[mcp]` bölümünden okunur):

```bash
wparchive -c /path/config.toml mcp --transport streamable-http
```

HTTP uç noktasında kimlik doğrulama yoktur; yalnızca yerel arayüze
(`127.0.0.1`) bağlayın, dışa açmayın. MCP sunucusu da `wparchive service`
katmanındaki gibi çalışırken otomatik yeniden başlamaz; systemd altında
çalıştırmak isterseniz ayrı bir servis birimi ekleyebilirsiniz.

## Salt-okunur garantisi

Kod WhatsApp'a **asla** yazmaz: mesaj gönderilmez, grup değiştirilmez, profil
güncellenmez. Kullanılan tek "giden" işlem canlı medya **indirme** (okuma)
isteğidir. `service.py`, `mcp_server.py`, `web.py`, `doctor.py` ve CLI okuma komutları
yalnızca SELECT/sorgu yapar; veritabanına yazan tek kod arşivleyicinin olay
işleyicileri ve bakım komutlarıdır (`init`, `backup`, `db-optimize`,
`export` dosya yazar).

## Veri modeli (özet)

- `chats(id, jid UNIQUE, name, kind CHECK IN ('group','dm','status','channel','other'), created_at)`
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

Fazlalık `idx_messages_deleted` indeksi kaldırıldı; silinmiş aramaları
`idx_messages_deleted_time(is_deleted, sent_at)` indeksi karşılıyor. Bu
değişiklik mevcut veritabanlarında `init_schema` sırasında otomatik uygulanır.

## Medya filtreleri

| tür | işlem |
|---|---|
| foto | Pillow → RGB, en uzun kenar ≤1600 px (LANCZOS), WebP q78 method4; GPS EXIF silinir, çekim tarihi korunur |
| video | ffmpeg → yükseklik ≤720, libx264 crf30 preset medium, aac 96k, +faststart, metadata temizlenir |
| ses | Opus 24 kHz mono, bitrate 24k |
| sticker | WebP olduğu gibi |
| belge | **olduğu gibi** (hiç sıkıştırılmaz) |

Sıkıştırılmış sonuç orijinalden büyük/küçük eşitse **orijinal** saklanır
(`compressed=0`). Dedup: orijinal ham verinin SHA-256'sı → `media/<sha[0:2]>/`.
İndirme/sıkıştırma hatasında mesaj yine yazılır, `media_sha256` boş kalır,
`events` tablosuna `media_error` yazılır.

## İndirme limiti, zaman aşımı ve history sync

- Canlı ve history-sync indirmeleri ayrı bütçelere sahiptir
  (`min_interval_live/history`, `max_live_per_minute/max_history_per_minute`).
  Tüm `download_any()` çağrıları **tek bir indirme kilidiyle** sıralanır
  (FFI güvenliği); sıkıştırma thread pool'da paralel çalışır.
- Limiter yeniden bağlanmalarda **paylaşılır**; indirme kilidi ve bütçe
  durumu sıfırlanmaz. Her bağlantıda yeni bir `MediaProcessor` oluşturulur,
  böylece eski neonize istemcisine bağlı kapanışlar yeni bağlantıda kullanılmaz.
- `download_timeout` süresi aşan indirme arka planda çalışmaya devam eder ve
  indirme kilidini bırakmaz; bu süre boyunca yeni indirmeler hemen hata verir.
  Arka plandaki çağrı bitince limiter otomatik toparlanır.
- History sync mesajları en fazla 200'lük gruplar hâlinde tek transaction'da
  yazılır; bir revoke olayından önce bekleyen grup commit edilir. Medya
  indirmeleri ancak grup commit edildikten sonra kuyruğa verilir.
- `skip_history_media=true` (varsayılan) iken history medyası worker
  kuyruğuna hiç girmeden `submit()` aşamasında reddedilir. `false` ise yalnızca
  `history_media_max_age_days` gününden yeni mesajlar denenir.

## Yeniden bağlanma ve QR

Bağlantı koptuğunda üstel geri çekilme: 5, 10, 20, 40, 80, 160, 300 sn (max
300). 60 sn'den uzun yaşayan bağlantı sonrası geri çekilme sıfırlanır.
Oturum geçersiz olursa (LoggedOut) oturum dosyası `.invalid-<zaman>` olarak
taşınır ve **servis durur; otomatik QR/yeniden eşleştirme yapılmaz**. Kullanıcı
Bağlı Cihazlar'ı kontrol ettikten sonra elle yeniden eşleştirmelidir:

```bash
systemctl --user stop wparchive.service
# gerekirse eski .invalid-* dosyalarını arşivleyin
/home/omer/wparchive/.venv/bin/wparchive -c /home/omer/wparchive/wparchive/config.toml run --show-qr
```

QR `session/qr.png` ve `session/qr.base64` olarak yazılır (~20 sn'de yenilenir).
Pairing tamamlanmadan 12+ QR yenilenirse istemci durur (`qr_flood`) ve
60, 120 ... en fazla 600 sn bekler. QR'ı telefonla okutun; eşleşme sonrası
`qr.png`/`qr.base64` silinir.

## Servis yönetimi

```bash
systemctl --user start wparchive.service        # arşivleyici (WhatsApp bağlantısı)
wparchive web start                             # arama arayüzü :8081 (talep üzerine)
wparchive web stop                              # arama arayüzünü kapat
wparchive web status
systemctl --user restart wparchive.service
systemctl --user status wparchive.service
journalctl --user -u wparchive.service -f       # canlı log
systemctl --user list-timers --all              # backup/export/optimize zamanlayıcıları
```

`wparchive web start/stop/restart/status` komutları `wparchive-web.service`
systemd user birimini yönetir. Web arayüzü varsayılan olarak **talep üzerine**
çalıştırılır; otomatik başlaması istenirse:
`systemctl --user enable wparchive-web.service` (kapatmak için `disable`).

Servis birimleri `ExecStart=/home/omer/wparchive/.venv/bin/wparchive ...`
kullanır. Zamanlayıcılar:

- `wparchive-backup.timer` — **saatlik** SQLite backup (`wparchive backup`)
- `wparchive-export.timer` — her gün **02:30** dün+bugün Markdown dışa aktarımı
- `wparchive-optimize.timer` — her gün **03:30** `wparchive db-optimize`
  (FTS5 optimize + WAL checkpoint)

Web arayüzü: <http://127.0.0.1:8081> — uç noktalar:
`GET /search?q=&chat=&sender=&from=&to=&deleted=0|1`,
`GET /chat/{id}?page=`, `GET /media/{sha256}` (yol yalnızca DB'den gelir;
sha hex64 doğrulanır → path traversal imkânsız), `GET /chats`, `GET /health`.
Arayüz auth'suz ve yalnızca `127.0.0.1`'e bağlıdır.

## Yedek + katmanlı saklama

`wparchive backup` SQLite **backup API** ile tutarlı anlık görüntü alır →
`backup/wparchive-<UTC stamp>.sqlite`, ardından `backup.py` politikasını
uygular:

- en yeni yedek her zaman düz `.sqlite` olarak kalır;
- son `backup_keep_last` (varsayılan 24) saat için saat başına en yeni yedek;
- son `backup_keep_daily` (14) gün için gün başına en yeni yedek;
- son `backup_keep_weekly` (8) ISO haftası için hafta başına en yeni yedek;
- seçilen diğer yedekler atomik olarak `.sqlite.gz`'ye sıkıştırılır (`mtime=0`,
  mod 600) ve ham dosya silinir; seçilmeyenler temizlenir.

Eski `keep_backups_days` anahtarı yalnızca geriye dönük uyumluluk için okunur,
yeni saklama politikasını etkilemez. Config'te `session_db_name` ve
`disk_warn_pct` **üst düzeyde** (ilk `[section]` başlığından önce) olmalıdır;
eski `[chats]`/`[storage]` altındaki yerleşim uyarı loguyla desteklenir.

## Yapılandırma

`wparchive/config.toml` (ve örnek `config.example.toml`) bölümleri:
`[storage]` (kök, yedek saklama), `[media]` (sıkıştırma, indirme limitleri,
history politikası), `[web]` (host/port 8081), `[mcp]` (host/port 8082),
`[chats]` (include/exclude). Kök ortam değişkeni `WPARSIV_ROOT` ile geçersiz
kılınabilir. Pacing değerleri çalışan süreçte ancak servis yeniden başlatılınca
etkinleşir.

## Testler

```bash
cd /home/omer/wparchive && .venv/bin/python -m pytest tests/ -q
```

133 test: şema/FTS + indeks planı, tekrar eleme (UNIQUE), revoke
(bulunan/bulunamayan/mezar taşı kurtarma), toplu transaction/rollback, geçiş
migration'ı, foto WebP+EXIF-GPS, video 720p (gerçek ffmpeg), ses Opus,
sticker/belge olduğu gibi, sıkıştırma işe yaramazsa orijinali saklama,
indirme limiti/pacing/zaman aşımı/kurtarma, history medya ön eleme ve
batch/revoke sıralaması, yedek katmanlı saklama + gzip, config geriye uyumluluk,
export Markdown + `[SİLİNDİ]` + `--all`, web uç noktaları + path-traversal,
CLI JSON/insan çıktısı, çoklu filtreler (mesaj türü/medya/sohbet/gönderen),
MCP araçları/işaretleri/salt-okunurluk + bağlam aracı ve `doctor` kontrolleri
(sağlıklı arşiv, eksik medya, eski yedek, bozuk/okunamayan DB, kapatılmış arşivde yan dosya oluşturmama, salt-okunurluk).

## Bilinen sınırlar

- XMP içindeki GPS etiketleri temizlenmez (foto EXIF GPS temizlenir; video
  metadata tamamen atılır).
- Telefon ↔ LID jid eşlemesi yapılmaz; jid'ler geldiği biçimiyle saklanır.
- Mesaj **düzenlemeleri** arşivlenmez (orijinal korunur; `events`'e
  `message_edit` yazılır).
- Medya indirme yalnızca tek işte sıralanır (FFI güvenliği), sıkıştırma paralel.
- MCP HTTP taşımasında auth yoktur; yalnızca localhost'ta kullanılmalıdır.
- Durum (status) mesajları `status@broadcast` olarak `kind='status'` ile
  arşivlenir.
