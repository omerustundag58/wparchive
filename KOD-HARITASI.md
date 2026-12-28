# wparchive — Ayrıntılı Kod Haritası

**İnceleme kapsamı:** `/home/omer/wparchive` çalışma ağacı, 28 Aralık 2026  
**HEAD:** `19434d8 add config.example.toml`  
**Çalışma ağacı durumu:**

- `M wparchive/client.py` — `_on_group_info`, `_on_joined_group`, `_on_push_name` düzeltmeleri
- `?? tests/test_handlers.py` — yeni handler testleri
- Diğer kaynak dosyalar temiz

Bu harita, değişiklik yapılmamış güncel çalışma ağacını anlatır. `client.py` satır numaraları commit edilmemiş düzeltmeleri içeren güncel hâle aittir.

---

## 1. Depo ve dosya haritası

Kısa yol `wparchive/...` = `/home/omer/wparchive/wparchive/...`; test yolları `/home/omer/wparchive/tests/...`.

| Dosya | Satır | Sorumluluk |
|---|---:|---|
| `/home/omer/wparchive/wparchive/__init__.py` | 8 | Paket sürümü; salt-okunur sözleşmesinin dokümantasyonu |
| `/home/omer/wparchive/wparchive/config.py` | 243 | `config.toml` yükleme, varsayılanlar, veri sınıfları, dizin yolları, izinler, sohbet filtresi |
| `/home/omer/wparchive/wparchive/normalize.py` | 236 | Neonize'dan bağımsız olay normalizasyonu, JID maskeleme, JID türü, slug, zaman yardımcıları |
| `/home/omer/wparchive/wparchive/store.py` | 745 | SQLite şema/init/migration, transaction'lar, mesaj/medya/kişi CRUD, revoke uygulama, FTS arama, backup |
| `/home/omer/wparchive/wparchive/revoke.py` | 30 | Silme olayı üst seviye işleyicisi; DB sonucu + `events` kaydı |
| `/home/omer/wparchive/wparchive/media.py` | 532 | ThreadPool medya hattı: indirme watchdog'u, hız sınırlama, sıkıştırma, dedup, dosya yazma |
| `/home/omer/wparchive/wparchive/namesync.py` | 190 | Neonize oturum DB'sini salt-okunur okuyup kişi/sohbet/gönderen adlarını arşiv DB'sine yazma |
| `/home/omer/wparchive/wparchive/export.py` | 121 | Yerel güne göre sohbet başına Markdown dökümü |
| `/home/omer/wparchive/wparchive/web.py` | 479 | FastAPI HTML/JSON arayüzü, medya servis endpoint'i |
| `/home/omer/wparchive/wparchive/client.py` | 708 | Neonize yaşam döngüsü, olay bağlama, mesaj/history/revoke dönüşümü, QR, yeniden bağlanma, disk izleme |
| `/home/omer/wparchive/wparchive/__main__.py` | 217 | CLI komutları, log redaksiyon filtresi, umask, servis giriş noktaları |
| `/home/omer/wparchive/tests/conftest.py` | 37 | `cfg` ve `store` fixture'ları |
| `/home/omer/wparchive/tests/test_*.py` | 7 dosya | 69 test (ayrıntı §9) |
| `/home/omer/wparchive/config.example.toml` | 45 | Örnek ayar dosyası |
| `/home/omer/wparchive/wparchive/config.toml` | 45 | Yerel ayar; `.gitignore` ile dışlanmış; kök `/home/omer/wparsiv`, port `8081` |
| `/home/omer/wparchive/pyproject.toml` | 19 | Setuptools, Python >=3.11, bağımlılıklar; console-script tanımı yok |
| `/home/omer/wparchive/README.md` | 177 | Kurulum, mimari, çalıştırma; bazı bölümleri kodla güncel değil |
| `/home/omer/wparchive/RISK-RAPORU.md` | 160 | 14 Aralık 2026 tarihli ban riski anlık görüntüsü; `.gitignore` kapsamında |

**Çalışma zamanı dizin düzeni (`StorageConfig`):**

```text
<root>/
├── db/wparchive.sqlite      # WAL modu
├── media/<sha[:2]>/<sha>.<ext>
├── export/<chat-slug>/<YYYY-MM-DD>.md
├── backup/wparchive-<UTC-stamp>.sqlite
├── session/                 # neonize DB + qr.png + qr.base64
└── tmp/                     # ffmpeg geçici dosyaları
```

`ensure_dirs()` tüm bu dizinleri `700` yapar; `__main__.py` modül yüklenirken `os.umask(0o077)` ayarlandığı için CLI süreçlerinde oluşturulan dosyalar normalde `600` olur.

---

## 2. Modül modül API haritası

### 2.1 `/home/omer/wparchive/wparchive/config.py`

| Satır | Öğe | Açıklama |
|---|---|---|
| 14-15 | `BASE_DIR`, `DEFAULT_CONFIG_PATH` | Paket yanındaki `config.toml`; başka bir varsayılan yol/env yok |
| 17-41 | `DEFAULTS` | Ayar dosyasındaki düz anahtar adlarından bazıları farklı: `workers` → `media_workers`, `download_timeout` → `media_download_timeout`, `min_interval*` → `media_min_interval*` |
| 44-48 | `_nested(d, section, key, fallback)` | `[section]` içinde anahtar arar |
| 52-78 | `StorageConfig` | `root: Path`, `keep_backups_days: int = 14`; `db_path`, `media_dir`, `export_dir`, `backup_dir`, `session_dir`, `tmp_dir` property'leri |
| 82-111 | `MediaConfig` | Görsel/video/ses parametreleri; `workers`; `min_interval`, `min_interval_live`, `min_interval_history`; `max_live_per_minute`, `max_history_per_minute`; `download_timeout`; `skip_history_media`; `history_media_max_age_days` |
| 115-117 | `WebConfig` | `host: str = "127.0.0.1"`, `port: int = 8080` |
| 121-123 | `ChatsConfig` | `include: list[str]`, `exclude: list[str]` |
| 127-137 | `Config` | Bileşenler + `session_db_name: str = "wparchive_neonize.db"`, `disk_warn_pct: int = 90`; `session_db_path` = `session_dir / session_db_name` |
| 140-212 | `load_config(path: str \| Path \| None = None) -> Config` | TOML yükler; bilinmeyen anahtarlar yok sayılır; eksik dosya varsayılanlara düşer; tipleri `int/float/bool/str` ile zorlar |
| 215-234 | `ensure_dirs(cfg: Config) -> None` | Alt dizinleri oluşturur, mevcut alt dizinleri ve kökü `0o700` yapar |
| 237-243 | `chat_allowed(jid: str, chats_cfg: ChatsConfig) -> bool` | Önce `exclude`, sonra `include`; tam JID eşleşmesi, joker yok |

Önemli yükleme davranışları:

- `root`: `WPARSIV_ROOT` ortam değişkeni varsa config'i ezer; yoksa `[storage].root`; yoksa `/mnt/wparsiv`.
- `[media].min_interval_live` yoksa eski `[media].min_interval`, o da yoksa `0.5` kullanılır. `min_interval_history` eski anahtara düşmez, doğrudan `3.0` varsayılanına düşer.
- `[media].min_interval` alanı `MediaConfig.min_interval` içine yüklenir fakat çalışma zamanında doğrudan kullanılmaz; yalnız legacy fallback kaynağıdır.
- `session_db_name` ve `disk_warn_pct` **üst düzey** TOML anahtarı olarak okunur (`data.get(...)`), `[storage]` veya `[chats]` altında değil.
- `image_format` yüklenir ama hiçbir kod yolunda kullanılmaz; görseller her zaman WebP yazılır.
- `config.example.toml` ve mevcut `wparchive/config.toml` içinde `session_db_name` ve `disk_warn_pct`, `[chats]` başlığından sonra geldiği için TOML semantiğinde `[chats]` altındadır; yükleyici bunları bulamaz ve varsayılanları kullanır. Varsayılanlar mevcut değerlerle aynı olduğu için fark şu an görünmez; kullanıcı bu iki değeri değiştirirse etkisiz kalır.

### 2.2 `/home/omer/wparchive/wparchive/normalize.py`

| Satır | Öğe | Açıklama |
|---|---|---|
| 21-35 | `KINDS` | `text,image,video,audio,sticker,document,location,contact,reaction,poll,system,revocation,other` |
| 37 | `CHAT_JID_RE` | `^[^@\s]+@[^@\s]+$` |
| 40-41 | `utcnow_iso() -> str` | UTC, saniye hassasiyetli ISO (`+00:00`) |
| 44-63 | `iso_from_epoch(seconds) -> str` | 0/None → şimdi; aralık dışıysa sırasıyla ms/us/ns bölmeyi dener; başarısızlıkta uyarı + şimdi |
| 66-75 | `parse_iso(value: str \| None) -> datetime \| None` | Naive zamanı UTC kabul eder |
| 78-90 | `mask_jid(jid) -> str` | Kullanıcı kısmının ortasını yıldızlar; `None` → `<none>` |
| 93-103 | `chat_kind_for_jid(jid) -> str` | `@g.us` → group; `status@broadcast` → status; `@broadcast`/`@newsletter` → channel; diğer `@` → dm; yoksa other |
| 106-115 | `slugify(name, fallback) -> str` | NFKD→ASCII, `[a-zA-Z0-9-]`, küçük harf, en fazla 60 karakter |
| 119-127 | `MediaRef` dataclass | `mime, filename, declared_size, width, height, duration` |
| 131-149 | `NormalizedMessage` dataclass | `msg_id, chat_jid, sent_at, received_at, kind, chat_name, sender_jid, sender_name, text, caption, media, quoted_msg_id, is_history, raw`; `chat_kind` property |
| 153-160 | `NormalizedDeletion` dataclass | `msg_id, chat_jid, deleted_by, deleted_at, raw` |
| 163-167 | `_clean_text(value) -> str \| None` | `strip`, boş → `None` |
| 170-213 | `normalize_message(raw) -> NormalizedMessage \| None` | `msg_id` + geçerli `chat_jid` zorunlu; geçersiz `sent_at` düzeltilir; bilinmeyen `kind` → `other`; medya sözlüğünü `MediaRef` yapar; `raw` sözlük değilse girdinin tamamını kopyalar |
| 216-228 | `normalize_deletion(raw) -> NormalizedDeletion \| None` | `msg_id` + `chat_jid` doğrulaması; `deleted_at` varsayılanı şimdi |
| 231-236 | `raw_json_of(obj) -> str \| None` | `json.dumps(... sort_keys=True, default=str)`, hata → `None` |

Normalizasyon `kind`'i `KINDS` içine kısıtlar; ancak DB şemasında `messages.kind` için CHECK yoktur.

### 2.3 `/home/omer/wparchive/wparchive/store.py`

| Satır | Öğe | Açıklama |
|---|---|---|
| 23-102 | `SCHEMA` | Tablo, FTS, trigger ve indeks DDL'i (§4) |
| 104 | `SHA_RE` | Küçük harf 64 haneli hex |
| 107-112 | `_SearchClauses` | `conds`, `clause`, `params`, `fts_join` |
| 116-128 | `Store.__init__(db_path)` | Üst dizini `700` oluşturur; tek bağlantı, `check_same_thread=False`, `RLock`, timeout 30; WAL, `synchronous=NORMAL`, `foreign_keys=ON`, `busy_timeout=30000`; `init_schema()` |
| 131-134 | `init_schema()` | `executescript(SCHEMA)` + `_migrate_chat_kinds()` |
| 136-161 | `_migrate_chat_kinds()` | `chats.kind` CHECK'ine `channel` eklemek için tablo yeniden kurar; eski `other` + `@newsletter/@broadcast` → `channel` |
| 164-178 | `_tx()` contextmanager | `RLock`; dış transaction yoksa `BEGIN IMMEDIATE`; iç içe çağrı dış transaction'a katılır; istisnada ROLLBACK, normalde COMMIT |
| 180-186 | `close()` | WAL checkpoint TRUNCATE (hata yutulur), bağlantıyı kapatır |
| 189-192 / 195-209 | `ensure_chat` / `_ensure_chat(conn, jid, name=None, kind=None) -> int` | `ON CONFLICT(jid)`; yeni ad varsa mevcut adı değiştirir; kind yalnızca mevcut kind `NULL` ise doldurulur |
| 211-228 | `upsert_contact(jid, phone=None, saved_name=None, push_name=None)` | `COALESCE(excluded.x, contacts.x)`; yeni boş olmayan değer eskiyi güncelleyebilir |
| 231-240 / 242-295 | `store_message(msg, media_sha256=None) -> int` / `_store_message_tx` | Chat upsert; `sender_jid`+`sender_name` varsa contacts push_name upsert; mesaj upsert/merge; satır id döner |
| 297-314 | `_upsert_contact_tx` | Transaction içi kişi upsert |
| 316-324 | `set_media_sha256(chat_id, msg_id, sha256)` | Yalnızca `media_sha256 IS NULL` ise bağlar |
| 327-355 | `upsert_media(rec: dict)` | `sha256` PK; path ve compressed yeni değerle değişir; diğer alanlar COALESCE |
| 357-363 | `get_media(sha256) -> Row \| None` | SHA format doğrulaması |
| 366-382 | `add_event(kind, chat_jid=None, msg_id=None, summary=None, detail=None)` | Ayrı transaction; `sqlite3.Error` yutulur |
| 385-398 | `mark_deleted(...) -> bool` | **Kullanılmayan** eski yardımcı |
| 400-416 | `record_missing_deletion(...)` | **Kullanılmayan** eski yardımcı |
| 418-450 | `apply_deletion(deletion) -> str` | Tek transaction; `"deleted"` veya `"tombstone"` |
| 452-457 | `get_message_row(chat_id, msg_id) -> Row \| None` | Test/yardımcı erişim |
| 461-520 | `_compile_search_clauses(q, chat, sender, date_from, date_to, deleted, kind) -> _SearchClauses` | `search` ve `search_count` için ortak WHERE/JOIN/param üretimi |
| 522-568 | `search(... page=1, page_size=50) -> list[Row]` | Filtreli arama; FTS varsa `bm25` sıralaması, yoksa `sent_at DESC`; FTS hatasında LIKE fallback |
| 570-572 | `count_messages() -> int` | Tüm mesaj sayısı |
| 574-608 | `search_count(...) -> int` | `search` ile aynı filtreleri sayar; FTS hatasında aynı LIKE fallback |
| 610-622 | `list_senders(limit=300) -> list[Row]` | `sender_jid` başına `MAX(sender_name)` ve mesaj sayısı |
| 624-645 | `recent(limit=60, kind=None) -> list[Row]` | `sent_at DESC, id DESC`; chat türü filtresi opsiyonel |
| 647-651 | `get_chat(chat_id) -> Row \| None` | |
| 653-668 | `list_chats(kind=None) -> list[Row]` | Mesaj sayısı ve `MAX(sent_at)` alt sorgularıyla |
| 670-694 | `chat_messages(chat_id, page=1, page_size=50) -> list[Row]` | Sayfa 1 = en yeni blok; blok içinde kronolojik artan; `DESC` tarama + Python `reverse()` |
| 696-708 | `messages_between(date_from, date_to) -> list[Row]` | Export için tarih aralığı; chat_id, sent_at, id sıralı |
| 711-722 | `optimize_db()` | FTS `optimize` + WAL checkpoint |
| 724-738 | `backup_to(dest: Path)` | SQLite backup API; geçici dosya + `journal_mode=DELETE` + atomik rename; sonra PASSIVE checkpoint |
| 741-745 | `disk_usage_pct(path) -> float` | `shutil.disk_usage` |

`search` filtre semantiği:

- `q`: boşlukla bölünmüş her kelime çift tırnak içine alınır (`"a" "b"` → FTS implicit AND). Sorguda gömülü `"` varsa FTS sözdizimi hatası oluşabilir ve LIKE fallback'e düşer. Fallback yalnızca `messages.text` arar, `caption` aramaz; fallback'te `%`/`_` kaçışı yapılmaz.
- `chat`: tam sayı veya rakam string ise `messages.chat_id`, değilse `chats.jid` eşleşmesi.
- `sender`: `sender_jid = ? OR sender_name LIKE ?`.
- `date_from/date_to`: ISO metin karşılaştırması.
- `deleted`: 0/1.
- `kind`: **mesaj türü değil**, `chats.kind` filtresi.
- FTS'te sıralama `bm25`; normalde `sent_at DESC` (id tie-breaker yok).

### 2.4 `/home/omer/wparchive/wparchive/revoke.py`

| Satır | Öğe | Açıklama |
|---|---|---|
| 19-30 | `handle_deletion(store, deletion) -> str` | `store.apply_deletion`; sonra `events`: `deleted` → `revoke`, aksi hâlde `revoke_missing`; dönen sonuç `"deleted"` veya `"tombstone"` |

DB güncellemesi atomik, `events` kaydı ayrı ve hata yutulan bir işlemdir.

### 2.5 `/home/omer/wparchive/wparchive/media.py`

| Satır | Öğe | Açıklama |
|---|---|---|
| 45 | `HISTORY_SKIP_LOG_EVERY = 250` | Atlama log seyreltme |
| 48-49 | `TAG_GPS_POINTER`, `TAG_EXIF_IFD` | EXIF sabitleri |
| 51-71 | `MIME_EXT_OVERRIDES` | MIME → uzantı haritası |
| 74-75 | `sha256_of(data) -> str` | Ham verinin SHA-256'sı |
| 78-90 | `ext_for_mime(mime, filename=None, default="bin") -> str` | Önce dosya adı uzantısı (1-5 karakter), sonra MIME haritası, sonra `mimetypes`, sonra varsayılan |
| 93-106 | `_sanitize_exif(im, strip_gps) -> bytes` | EXIF sub-IFD'yi yükler; GPS pointer'ı kaldırır; tarih diğer etiketler kalır; hata → boş |
| 109-133 | `compress_image(data, cfg) -> tuple[bytes, str, int, int]` | Pillow; RGB; en uzun kenar sınırı; WebP; `method=4`; EXIF ekleme |
| 136-143 | `_run(cmd) -> None` | `subprocess.run`, timeout yok; sıfır dışı rc → son 400 karakter stderr ile `RuntimeError` |
| 146-167 | `ffprobe(path) -> dict` | ffprobe JSON; hata → `{}` |
| 170-188 | `_probe_dims_duration(info)` | İlk video stream genişlik/yükseklik; format/audio süresi |
| 191-220 | `compress_video(data, cfg, tmp_dir) -> tuple[bytes, str, int \| None, int \| None, float \| None]` | Geçici dosyalar; ffmpeg ölçekleme/kodlama; metadata atma; temizlik |
| 223-250 | `compress_audio(data, cfg, tmp_dir) -> tuple[bytes, str, float \| None]` | Geçici dosyalar; Opus 24 kHz mono; metadata atma; temizlik |
| 253-255 | `_is_history_key(is_history) -> str` | `"history"` / `"live"` |
| 258-528 | `MediaProcessor` | Aşağıdaki metotlar |
| 262-276 | `__init__(cfg, store, logger=None)` | İki kilit; iki token kovası; `_last_call`; ThreadPool `max_workers=max(1, cfg.media.workers)` |
| 278-279 | `close()` | Executor shutdown, beklemeyen, bekleyen future'ları iptal |
| 281-296 | `submit(chat_id, msg_id, media, msg_kind, raw_bytes=None, downloader=None, is_history=False, sent_at=None) -> None` | Executor'a `_process_safe` gönderir |
| 299-313 | `_history_media_allowed(sent_at) -> bool` | `skip_history_media` ise daima False; değilse bilinmeyen yaş False; yaş ≤ ayar |
| 315-322 | `_record_history_skip(msg_id)` | Sayaç; 1. ve her 250.'de log |
| 325-380 | `_download(downloader, media, is_history=False) -> bytes \| None` | Sınıf bazlı aralık + token kovası; global indirme kilidi; watchdog çağrısı |
| 382-411 | `_download_with_timeout(downloader) -> bytes \| None` | Daemon thread + `Event.wait(download_timeout)`; süre aşımı `TimeoutError` |
| 413-431 | `_process_safe(...) -> None` | `process_job` sarmalayıcısı; hata → `media_error` event'i + log |
| 433-516 | `process_job(...) -> str \| None` | Tek medya işinin tamamı; SHA veya None |
| 518-528 | `_write_media_file(digest, ext, data) -> Path` | `media/<ilk2>/<sha>.<ext>`; `.part` + chmod 600 + atomik replace |
| 531-532 | `check_tool_available() -> bool` | **Kullanılmayan** ffmpeg/ffprobe kontrolü |

### 2.6 `/home/omer/wparchive/wparchive/namesync.py`

| Satır | Öğe | Açıklama |
|---|---|---|
| 24-29 | `_open_ro(path) -> sqlite3.Connection` | `file:<path>?mode=ro` URI; timeout 10 |
| 32-43 | `_lid_to_pn(session) -> dict[str,str]` | `whatsmeow_lid_map(lid, pn)`; PN'ye gerekirse `@s.whatsapp.net` ekler; tablo yoksa boş |
| 46-112 | `_load_session(session_path) -> dict[str, dict]` | `whatsmeow_contacts` + LID haritası; küçük harf anahtarlar; PN ve LID biçimlerini birlikte yayınlar |
| 115-190 | `sync_names(store, session_path) -> dict` | Kontroller; tek `store._tx`; kişileri upsert; eksik `messages.sender_name` doldur; boş `chats.name` doldur; sadece sayısal istatistik döner |

### 2.7 `/home/omer/wparchive/wparchive/export.py`

| Satır | Öğe | Açıklama |
|---|---|---|
| 21-29 | `_local(dt_iso, day) -> datetime \| None` | UTC ISO'yu sistemin yerel saat dilimine çevirir; gün tutmuyorsa None |
| 32-39 | `day_bounds(day) -> tuple[str, str]` | Yerel günü UTC ISO aralığına çevirir (bitiş gün sonu, 1 saniye dahil) |
| 42-48 | `_media_markdown(row, storage_root) -> str` | `../../media/...` göreli bağlantısı |
| 51-112 | `export_day(store, cfg, day) -> list[Path]` | O günün satırlarını sohbet bazında `.md` dosyalarına yazar |
| 115-121 | `export_recent(store, cfg, days=2) -> list[Path]` | Yerel bugüne göre son `days` gün |

### 2.8 `/home/omer/wparchive/wparchive/web.py`

Yardımcılar:

| Satır | Öğe |
|---|---|
| 37-43 | `SHA_RE`, `PAGE_SIZE=50`, cache header sabitleri |
| 46-47 | `_esc(value) -> str` |
| 50-55 | `_date_range_from_to(date_from, date_to) -> tuple[...]` |
| 58-60 | `_qs(**params) -> str` |
| 63-66 | `_fmt_when(ts) -> str` |
| 69-76 | `_fmt_day(ts) -> str` |
| 79-86 | `_row_json(row, storage_root) -> dict` (`storage_root` kullanılmıyor; `raw_json` ve `media_path` çıkarılır, `media_url` eklenir) |
| 89-97 | `_is_from_me(row) -> bool` (`raw_json.from_me`) |
| 100-103 | `_sender_label(row) -> str` |
| 106-118 | `_media_preview(row) -> str` |
| 121-177 | `CSS` |
| 183-185 | `_kind_label(kind) -> str` — **kullanılmıyor** |
| 188-217 | `_chat_sidebar(store, active_chat=None, tab="", q="") -> str` |
| 220-233 | `_page(title, content, active_chat, sidebar) -> HTMLResponse` |
| 236-265 | `_filters_form(q, chat, sender, date_from, date_to, deleted, chats, senders, tab="") -> str` |
| 268-290 | `_result_item(row) -> str` |
| 293-298 | `_pager(base, page, pages) -> str` |
| 301-471 | `create_app(store, cfg) -> FastAPI` |
| 474-479 | `run_web(cfg, store) -> None` (uvicorn) |

Endpoint'ler §7'de.

### 2.9 `/home/omer/wparchive/wparchive/client.py`

Üst düzey yardımcılar:

| Satır | Öğe | Açıklama |
|---|---|---|
| 50-51 | `QR_REFRESH_LIMIT=12`, `QR_CYCLE_MAX_SLEEP=600` | QR ve tekrar deneme sınırları |
| 53-58 | `WRAPPER_FIELDS` | ephemeral/viewOnce zarf alanları |
| 61-65 | `_present(obj)` | Proto alanı dolu mu (`ListFields`) |
| 68-79 | `_jid_str(j) -> str \| None` | Proto/scalar JID → string |
| 82-86 | `_quoted_id(m) -> str \| None` | `contextInfo.stanzaId` |
| 89-209 | `extract_payload(wa)` | Mesaj protobuf'unu `(kind, text, caption, MediaRef\|None, quoted_id)` yapar |
| 212-262 | `DiskWatch(threading.Thread)` | Daemon; 600 sn periyot; disk eşiği ve günlük medya boyutu özeti; temizlik yok |
| 227-241 | `DiskWatch._media_dir_stats() -> tuple[int,int]` | Salt-okunur `rglob` |
| 243-262 | `DiskWatch.run() -> None` | Eşik aşılırsa log; saatte en çok bir `disk_warning` event'i; günde bir medya boyutu logu |
| 265-708 | `ArchiveClient` | Aşağıdaki metotlar |

`extract_payload` desteklediği içerikler:

- En fazla 6 kat zarf açma (`ephemeralMessage`, `viewOnceMessage`, `viewOnceMessageV2`, `viewOnceMessageV2Extension`).
- `conversation`, `extendedTextMessage` (quoted), `imageMessage` (caption, mime, boyut), `videoMessage`/`ptvMessage`, `audioMessage`, `documentMessage`, `documentWithCaptionMessage`, `stickerMessage`, `locationMessage`/`liveLocationMessage` (ad/adres + koordinat), `contactMessage`, `contactsArrayMessage`, `reactionMessage` (emoji `text`, hedef `key.ID` quoted olarak), `pollCreationMessage` V1-V3 (yalnız ad), `groupInviteMessage` → other.
- Desteklenmeyen payload → `("other", None, None, None, None)`.

`ArchiveClient` metotları:

| Satır | İmza / davranış |
|---|---|
| 268-279 | `__init__(cfg, store, show_qr=False)` |
| 282-284 | `stop()` — bayrak + `media.close()` |
| 286-351 | `run()` — DiskWatch başlat; her döngüde yeni `NewClient`; reconnect/QR/session invalid akışı (§3h) |
| 353-367 | `_invalidate_session()` — session DB + wal/shm dosyalarını `.invalid-<UTC stamp>` olarak yeniden adlandırır; QR temizler |
| 370-410 | `_on_qr(client, qr_data)` — PNG/base64 yazar; `show_qr` ise ASCII; `qr` event'i; 12'de `qr_flood` + `client.stop()` |
| 412-418 | `_clear_qr()` |
| 421-435 | `_safe(fn)` — tüm handler istisnalarını yakalar, `handler_error` event'i yazar, tam traceback loglar |
| 437-453 | `_wire_events(client)` — tüm callback kayıtları |
| 455-476 | `_on_connected(client, ev)` — self JID, QR temizliği, `connected`, `sync_names` + `name_sync` event'i |
| 478-480 | `_on_disconnected` |
| 482-489 | `_on_logged_out` — `_session_invalid=True`, `client.stop()` |
| 491-493 | `_on_pair_status` — platform/error logu + event |
| 495-501 | `_on_group_info` — güncel: `ev.Name.Name` stringini `chats`'a yazar |
| 503-509 | `_on_joined_group` — güncel: `ev.GroupInfo.JID` / `ev.GroupInfo.GroupName.Name` |
| 511-518 | `_on_push_name` — güncel: `ev.NewPushName` string öncelikli, boşsa `ev.Message.Pushname`; `contacts.push_name` upsert |
| 520-527 | `_on_undecryptable` |
| 529-531 | `_on_keepalive_timeout` |
| 533-535 | `_on_keepalive_restored` |
| 537-539 | `_on_stream_replaced` |
| 541-543 | `_on_offline_sync_done` |
| 546-590 | `_on_message(client, ev)` — canlı mesaj hattı |
| 592-613 | `_handle_revoke(chat_jid, actor_jid, pm, sent_at, raw)` — `raw` parametresi kullanılmaz |
| 615-624 | `_maybe_queue_media(client, chat_id, msg, media, wa)` |
| 627-647 | `_on_history(client, ev)` — history chunk |
| 649-708 | `_handle_history_item(client, chat_jid, chat_name, w) -> int` |

Olay bağlama (`_wire_events`):

- `MessageEv` → `_on_message`
- `HistorySyncEv` → `_on_history`
- `ConnectedEv` → `_on_connected`
- `DisconnectedEv` → `_on_disconnected`
- `LoggedOutEv` → `_on_logged_out`
- `PairStatusEv` → `_on_pair_status`
- `GroupInfoEv` → `_on_group_info`
- `JoinedGroupEv` → `_on_joined_group`
- `PushNameEv` → `_on_push_name`
- `UndecryptableMessageEv` → `_on_undecryptable`
- `QREv` → no-op handler; gerçek QR `client.qr(self._on_qr)` ile
- `KeepAliveTimeoutEv`, `KeepAliveRestoredEv`, `StreamReplacedEv`, `OfflineSyncCompletedEv` → ilgili `_on_*`

### 2.10 `/home/omer/wparchive/wparchive/__main__.py`

| Satır | Öğe |
|---|---|
| 20 | `os.umask(0o077)` |
| 22 | `_FULL_JID_RE` |
| 25-42 | `RedactFilter(logging.Filter)`; `_mask`; `filter` |
| 45-53 | `_setup_logging()` — INFO, stderr, tüm root handler'lara filtre; httpx WARNING |
| 56-59 | `_open_store(cfg)` |
| 62-66 | `cmd_init(cfg) -> int` |
| 69-79 | `cmd_run(cfg, show_qr) -> int` |
| 82-91 | `cmd_web(cfg) -> int` |
| 94-120 | `cmd_export(cfg, days, date_str, all_days) -> int` |
| 123-133 | `cmd_sync_names(cfg) -> int` |
| 136-160 | `cmd_backup(cfg) -> int` |
| 163-173 | `cmd_db_optimize(cfg) -> int` |
| 176-213 | `main(argv=None) -> int` |

---

## 3. Uçtan uca veri akışları

### (a) Canlı WhatsApp olayı → normalize → store → medya → DB

```text
neonize MessageEv
  → _safe → ArchiveClient._on_message
      chat_jid = _jid_str(info.MessageSource.Chat)
      chat_allowed? değilse dur
      sender_jid, sent_at = iso_from_epoch(info.Timestamp)
      protocolMessage REVOKE? → _handle_revoke
      extract_payload(ev.Message)
      protocolMessage MESSAGE_EDIT? → yalnız events("message_edit")
      normalize_message({...})
      ensure_chat(chat_jid, None, msg.chat_kind)
      store.store_message(msg)
      _maybe_queue_media(...)
```

Adım ayrıntıları:

1. `_safe` sarmalayıcısı tüm handler'ları korur; hata olursa `events.kind='handler_error'` yazar, akış ölmez.
2. `chat_allowed` yalnızca canlı mesajın `MessageSource.Chat` JID'ine uygulanır.
3. Revoke kontrolü diğer içerik çıkarımından önce yapılır.
4. `extract_payload` zarf açar ve türe özgü metin/caption/medya referansını çıkarır.
5. `_on_message`'ın `normalize_message` girdisi `chat_name` içermez; `raw` alanı yalnızca `{from_me, is_group, server_id}` küçük sözlüğüdür. Tam protobuf olayı DB'ye yazılmaz.
6. `normalize_message` zorunlu alanları kontrol eder; başarısızsa `normalize_error` event'i yazılır.
7. `ensure_chat` mesajdan önce chat satırını oluşturur/döndürür; `store_message` içinde de aynı `_ensure_chat` çağrısı vardır (idempotent).
8. `store_message` **tek transaction** içinde:
   - `chats` upsert (ad yalnızca yeni değer varsa değişir, kind yalnızca NULL'dan doldurulur),
   - `sender_jid` + `sender_name` varsa `contacts.push_name` upsert,
   - `messages` `ON CONFLICT(chat_id,msg_id)` upsert/merge,
   - FTS trigger'ları (INSERT veya text/caption UPDATE) çalışır.
9. Mesaj, medya indirmesinden **önce ve senkron olarak** commit edilir; medya hatası mesajı kaybetmez.
10. `_maybe_queue_media`: tür `image/video/audio/sticker/document` ve `MediaRef` varsa `MediaProcessor.submit(...)` çağrılır. `downloader` kapanışı `client.download_any(wa)` çağırır.
11. Worker (`_process_safe` → `process_job`):
    - history politikası (canlıda uygulanmaz),
    - `raw_bytes` yoksa `_download` (hız sınırı + watchdog) → boşsa hata,
    - `digest = sha256(ham veri)`,
    - `store.get_media(digest)` varsa **dosyayı yeniden yazmadan** `set_media_sha256` ile bağlar ve döner,
    - türe göre sıkıştırır; sonuç orijinalden küçük değilse orijinali ve orijinal MIME/uzantıyı korur,
    - `_write_media_file(digest, ext, stored)` → atomik `.part` dosyası,
    - `upsert_media(...)` (ayrı transaction),
    - `set_media_sha256(chat_id, msg_id, digest)` (ayrı transaction; yalnızca NULL ise).
12. Worker istisnaları `_process_safe`'te yakalanır: `media_error` event'i + log; mesaj `media_sha256=NULL` kalır. Timeout, boş indirme, ffmpeg/Pillow hataları bu yola girer.
13. History medya atlaması `media_error` üretmez; yalnız sayaç/log.

### (b) Revoke / silinen mesaj kurtarma

Canlı:

```text
_on_message
  pm = ev.Message.protocolMessage
  pm dolu ve pm.type == REVOKE
  → _handle_revoke(chat_jid, sender_jid, pm, sent_at, raw=ev)
```

History:

```text
_handle_history_item
  wa = w.message
  wa.protocolMessage dolu ve type == REVOKE
  → _handle_revoke(item_chat, key.participant, pm, sent_at, raw=None)
```

`_handle_revoke`:

- Hedef: `key.remoteJID or chat_jid`, `key.ID`.
- `NormalizedDeletion`: `deleted_by=actor_jid`, `deleted_at=sent_at`, `raw={"type":"revoke"}`.
- `handle_deletion` → `store.apply_deletion`.

`apply_deletion` durum geçişleri:

| Mevcut durum | Sonuç | DB değişikliği |
|---|---|---|
| Mesaj var, `is_deleted=0` | `"deleted"` | `is_deleted=1`; `deleted_at`, `deleted_by`, `deletion_note='revoked'` COALESCE ile; **text/caption/media_sha256/korunur** |
| Mesaj var, zaten `is_deleted=1` | `"tombstone"` döner | UPDATE 0 satır; takip eden `INSERT ... ON CONFLICT` mevcut satırı korur; içerik değişmez |
| Mesaj hiç yok | `"tombstone"` | Yeni satır: `kind='other'`, `sent_at=deleted_at`, `received_at=şimdi`, `is_deleted=1`, `deleted_at`, `deleted_by`, `deletion_note='original_missing'`; metin/caption/medya NULL |

Sonra `events`: `"deleted"` → `revoke`, `"tombstone"` → `revoke_missing`.

History ile geç gelen orijinal:

- `store.store_message` aynı `(chat_id,msg_id)` mezar taşına çarpar.
- `kind`: mevcut `other` ise gelen türle değiştirilir.
- `text`, `caption`, `media_sha256`, `quoted_msg_id`, `raw_json`: mevcut değer NULL ise gelenle doldurulur.
- `is_deleted` ve diğer silme kolonları **hiç güncellenmez**.
- `deletion_note`, mevcut `original_missing` ve gelen `text/caption/media_sha256` alanlarından en az biri doluysa `original_recovered_later` olur.
- `sent_at`: mevcut değer korunur → mezar taşının `deleted_at` zamanı kalır; orijinal gönderim zamanı geri gelmez.
- `received_at`: `COALESCE(excluded.received_at, messages.received_at)` nedeniyle gelen (şimdi) değerle ezilir.
- Medya pipeline daha sonra `set_media_sha256` ile medyayı bağlasa da `deletion_note` güncellenmez; yalnızca medya ile kurtarılan görsel/video ve caption'ı olmayan mesaj `original_missing` kalabilir.

Kritik kurallar:

- Metin/caption/medya referansı silinmez, boşaltılmaz, DELETE edilmez.
- Revoke hedefi `chat_allowed` ile tekrar filtrelenmez; yalnızca dış olayın `chat_jid`'i kontrol edilmişti. `key.remoteJID` farklı bir sohbeti gösterirse dışlanmış sohbete chat/mezar taşı yazılabilir.

### (c) History sync

```text
HistorySyncEv
  → _on_history
    for conv in ev.Data.conversations:
      conv.ID (chat_jid), chat_allowed, conv.name
      for item in conv.messages:
        w = item.message
        w.HasField("message") değilse atla
        try _handle_history_item(...) except → log, kalanlara devam
    log + events("history_sync", summary="{n} messages stored")
```

`_handle_history_item`:

- `msg_id = w.key.ID`; yoksa 0.
- `item_chat = w.key.remoteJID or conv.ID`; `from_me = w.key.fromMe`; `sent_at = iso_from_epoch(w.messageTimestamp)`.
- Revoke ise `_handle_revoke(item_chat, key.participant, ...)` ve 1 döner.
- `extract_payload(w.message)`.
- `w.messageStubType` doluysa `kind="system"` ve metin `messageStubParameters` birleşimi.
- Gönderen:
  - `from_me` → `self.self_jid` veya `"me@s.whatsapp.net"`.
  - değilse `key.participant` veya `item_chat` (`@` içeriyorsa).
- `chat_name=conv.name`, `sender_name=w.pushName`, `is_history=True`, `raw={from_me,status}`.
- `ensure_chat`, `store_message`.
- Medya varsa `MediaProcessor.submit(..., is_history=True, sent_at=msg.sent_at)`; **her medya öğesi için iş kuyruğa girer**, atlama kararı worker içinde verilir.

Özellikler/sınırlar:

- Her history mesajı kendi transaction'ındadır; chunk toplu transaction değildir.
- Aynı mesaj canlıdan sonra history'de tekrar gelirse `(chat_id,msg_id)` birleştirmesi çalışır; satır çoğalmaz, orijinal içerik korunur.
- History'de edit protocol mesajı için ayrı işlem yoktur; `_on_message`'daki `message_edit` event'i burada yazılmaz.
- `is_history=True` olsa bile medya atlaması kuyrukta değil worker'da yapılır; 38k mesajlık senkron on binlerce hızlı-return işi kuyruğa ekleyebilir.
- Medya politikası:
  - `skip_history_media=true` (varsayılan): indirme yok.
  - `false`: yalnız `sent_at` bilinen ve yaşı `history_media_max_age_days` içinde olanlar; bilinmeyen yaş eski sayılır.
  - `raw_bytes` önceden verilmişse politika uygulanmaz (client bu yolu kullanmaz; testler kullanır).
- Varsayılan atlama yalnızca logda görülür (`HISTORY_SKIP_LOG_EVERY=250`), event tablosuna yazılmaz.
- `history_sync` event'i chunk başına bir tane ve yalnız depolanan sayıyı içerir.

### (d) Name sync

Tetikleyiciler:

1. `_on_connected`: `sync_names(self.store, self.cfg.session_db_path)` + `name_sync` event'i; hata bağlantıyı öldürmez.
2. CLI: `python -m wparchive sync-names`.

Akış:

```text
session_db_path = <root>/session/<session_db_name>
  → _open_ro (SQLite URI mode=ro)
  → whatsmeow_contacts: their_jid, first_name, full_name, push_name, business_name
  → whatsmeow_lid_map: lid → pn
  → _load_session:
       saved_name = full_name or first_name
       their_jid anahtarı + PN/LID eş anahtarları; küçük harf
       LID-PN çift yönlü erişilebilir anahtarlar
  → store._tx:
       contacts upsert (saved = saved_name or business_name, push_name, phone yalnız PN)
       messages.sender_name: yalnız NULL olanlar, saved/business/push önceliği
       chats.name: yalnız NULL/boş olanlar, aynı isim önceliği
  → log yalnız sayaçlar; istatistik sözlüğü
```

Davranışlar:

- Neonize oturum DB'sine hiç yazılmaz; test mtime/boyut değişmemesini doğrular.
- `whatsmeow_contacts` tablosu yoksa uyarı + boş sonuç.
- Kişi upsert'i mevcut dolu ad alanlarını yeni boş değerle ezmez; yeni dolu değerle güncelleyebilir.
- `contacts_updated`, eşleşen kişi bilgisi olan her anahtar için artar (gerçek değişiklik sayısı değildir).
- Mesajlarda yalnız `sender_name IS NULL` doldurulur; boş string veya eski ad güncellenmez.
- Sohbet adı doluysa dokunulmaz; grup adları normalde contact anahtarıyla eşleşmez.
- Aynı işlem idempotenttir: ikinci çalıştırmada `senders_filled`/`chats_filled` 0 olur.

Push/group olayları:

- `_on_push_name` güncel kodda `contacts.push_name` günceller; mevcut mesaj/sohbet adlarına geri yayılmaz.
- `_on_group_info` / `_on_joined_group` güncel kodda proto sarmalayıcılarından string ad çıkarıp `chats` upsert eder.
- Bu üç handler `chat_allowed` uygulamaz; dışlanmış sohbet/kişi kaydı oluşturabilir.
- Düzeltmeler commit edilmemiş çalışma ağacındadır ve `tests/test_handlers.py` ile doğrulanır.

### (e) Web arama → DB / medya

```text
GET / veya /search
  → query parametreleri
  → date-only değerler UTC gün başı/sonu ISO'ya çevrilir
  → Store.search(...) [+ Store.search_count(...)]
      _compile_search_clauses
      - q varsa FTS MATCH; sıralama bm25
      - yoksa sent_at DESC
      - OperationalError → messages.text LIKE fallback (caption yok)
      - SELECT messages.* + chat + media.path/mime
  → HTML: _result_item / _media_preview
  → JSON: _row_json (raw_json/media_path çıkar, media_url ekle)
```

Medya:

```text
GET /media/{sha256}
  → SHA_RE (küçük hex 64)
  → Store.get_media(sha)
  → DB'deki path'in is_file kontrolü
  → FileResponse(path, media_type=rec.mime or octet-stream,
                 Cache-Control: public, max-age=3600, immutable)
```

- Yol istemciden değil DB'den gelir; SHA formatı zorunludur.
- `_media_preview`: MIME `image/` → `<img>`, `video/` → `<video>`, `audio/` → `<audio>`, diğer → dosya bağlantısı.
- HTML çıktısındaki metin/adlar `_esc` ile kaçırılır.
- Arama tarih parametreleri date-only ise UTC kabul edilir; HTML listede zaman damgası olduğu gibi (UTC metnin ilk 19 karakteri) gösterilir; export ise yerel saate çevirir. Gösterim/tarih tutarlılığı için dikkat.
- `/view/{id}` mesaj günlerini `sent_at[:10]` (UTC tarih) üzerinden gruplar; `_fmt_day` saat dilimi dönüşümü yapmaz.

### (f) Export

```text
CLI export
  öncelik: --date varsa > --all > --days (varsayılan 2)
  ensure_dirs; Store aç
  export_day:
    day_bounds(day) → [yerel 00:00, yerel 23:59:59] UTC ISO
    Store.messages_between(start,end)
    mesajları chat_id'ye göre grupla; slug + çakışma çözümü
    her sohbet için export/<slug>/<YYYY-MM-DD>.md
      başlık, mesaj satırları
      metin/caption; yoksa tür yer tutucusu
      medya bağlantısı ../../media/...
      silinmişse ** [SİLİNDİ HH:MM] **
      .md.tmp yaz, chmod 600, atomik replace
  export_recent(days): yerel bugün - (days-1) ... bugün
```

Satır biçimi: `- [HH:MM] Sender: body [📎 dosya](../../media/...)` ve silinmişse `**[SİLİNDİ HH:MM]**`.

Önemli davranışlar/riskler:

- `--all` uygulaması `store.search(page=1, page_size=1)` çağırır; bu varsayılan sıralamada **en yeni** mesajı döndürür. Döngü bu tarihten bugüne gider; adı ve README iddiası "tüm günler" olsa da arşivin eski kısmı atlanır.
- Dosya başlığındaki `chat_name` ve gönderen adı Markdown kaçışından geçmez; çok satırlı içerik/liste biçimini bozabilir.
- Aynı gün yeniden export eski dosyaları üzerine yazar; artık satırı olmayan eski dosyaları silmez; sohbet adı slug'ı değişince eski dizin kalır.
- Slug çakışması çözümü ilk çakışan sohbet için düz slug, sonrakiler için `<slug>-<chat_id>` üretir; doğal olarak bu biçimde adı olan başka bir sohbetle ikincil çakışma teorik olarak mümkündür.
- Medya yolu depolama kökü dışında kalırsa `relative_to` `ValueError` fırlatır.
- `--days` için alt sınır doğrulaması yok; `--date` geçersizse `fromisoformat` hatası CLI'da yakalanmaz.
- Dış zamanlayıcı (README'deki systemd timer'ları) depoda yoktur.

### (g) Backup ve disk uyarısı

Backup:

```text
CLI backup
  ensure_dirs; Store aç
  backup başlangıç logu: disk yüzdesi + mesaj sayısı
  stamp = UTC YYYYMMDD-HHMMSS
  dest = backup/wparchive-<stamp>.sqlite
  Store.backup_to:
    RLock altında
    dest.sqlite.tmp varsa sil
    sqlite3.connect(tmp)
    self._conn.backup(dst)
    dst PRAGMA journal_mode=DELETE
    close; tmp.replace(dest)
    kaynak bağlantıda PRAGMA wal_checkpoint(PASSIVE)
  dest.chmod(600)
  retention: glob wparchive-*.sqlite sırala
             en yeni keep_backups_days adedini tut, kalanları sil
```

- `keep_backups_days` adına rağmen **gün değil, dosya adedi** olarak uygulanır.
- Retention sıralaması dosya adı/stamp leksikografiktir; aynı saniyede iki backup aynı ada çakışabilir.
- Yalnızca SQLite DB yedeklenir; medya dosyaları, export ve session DB kapsam dışıdır (session'ın yedeklenmemesi güvenlik açısından bilinçli görünüyor).
- Backup sırasında ana Store kilidi tutulduğu için aynı süreçteki arşiv yazımları bekler.
- Yedek sonrası otomatik doğrulama (`integrity_check`) yoktur.

Disk uyarısı (`DiskWatch`):

- `ArchiveClient.run()` başında daemon thread olarak başlar.
- Her 600 saniyede `disk_usage_pct(cfg.storage.root)` kontrol eder.
- `pct >= cfg.disk_warn_pct` ise her turda warning loglar; `time.time()` farkı > 3600 ise `events(kind='disk_warning', summary='xx.x% used')`.
- İlk çalıştırmada ve sonra her 86400 saniyede bir medya dizinini salt-okunur tarayıp toplam boyut/dosya sayısı loglar.
- Hiçbir temizlik/silme/taşıma yapmaz.
- Hata yalnız `disk watch failed: <ExceptionType>` loglanır; döngü devam eder.
- Thread durdurma mekanizması yoktur; daemon, süreç kapanınca biter.

### (h) QR / yeniden bağlanma / session invalid

`ArchiveClient.run()` döngüsü:

```text
DiskWatch.start
backoff = 5
while not stop_requested:
    client = NewClient(str(cfg.session_db_path))      # try bloğunun DIŞINDA
    started = time.monotonic()
    try:
        _wire_events(client)
        client.connect()                              # bloklayan çağrı
        if stop_requested: break
        log "connection closed, reconnecting"; events("disconnected")
        if _qr_flood:
            _qr_cycles += 1
            sleep = min(600, 60 * _qr_cycles)
            reset _qr_flood, _qr_count
            sleep(sleep); continue
        raise ConnectionError("connect returned unexpectedly")
    except KeyboardInterrupt:
        stop_requested=True; client.stop(); break
    except Exception as exc:
        client.stop()
        if _session_invalid:
            _invalidate_session()
            _session_invalid=False
            stop_requested=True
            log error; events("logged_out_stop")
            continue
        if time.monotonic() - started > 60: backoff = 5
        events("connection_error", type(exc).__name__)
        sleep(backoff)
        backoff = min(backoff * 2, 300)
events("stopped")
```

- Backoff: ilk hata sonrası 5, 10, 20, 40, 80, 160, 300; üst sınır 300. Bağlantı 60 saniyeden uzun yaşadıysa hata sonrası 5'e sıfırlanır.
- QR:
  - `_on_qr`: `session/qr.png` ve `session/qr.base64` dosyalarını 600 izinle yazar; `--show-qr` ise terminale ASCII basar.
  - Her QR'da `qr` event'i.
  - Sayaç 12'ye ulaşınca `qr_flood` event'i, `_qr_flood=True`, `client.stop()`.
  - `connect` dönüşünde `_qr_flood` ise 60, 120, 180 ... en çok 600 saniye bekleyip yeni istemci dener.
- `_on_connected`: QR sayaçlarını sıfırlar, QR dosyalarını temizler, JID'yi maskeli loglar, `connected` event'i, ardından `sync_names`.
- `_on_logged_out`: `_session_invalid=True` + `client.stop()`.
- Session invalid yakalandığında:
  1. session DB, `-wal`, `-shm` dosyaları `.invalid-<UTC stamp>` olarak yeniden adlandırılır,
  2. QR dosyaları silinir, `self_jid=None`,
  3. servis **durdurulur** ve manuel müdahale loglanır (`logged_out_stop`).
- Güncel kod otomatik QR'ı yeniden başlatmaz; sonraki manuel başlatma oturum dosyası olmadığı için QR akışına girer. `_invalidate_session` içindeki "QR pairing will restart" logu ve README'nin otomatik yeniden eşleştirme anlatımı güncel davranışla çelişir.
- `NewClient(...)` çağrısı `try` dışında olduğu için kurucu hata fırlatırsa döngü yakalamaz, süreç sonlanır.
- `bitişte stop()` `media.close()` çağırmaz; `cmd_run` da yalnız `store.close()` yapar. Media executor'da bekleyen işler süreç kapanışını geciktirebilir.

---

## 4. SQLite şeması

Kaynak: `/home/omer/wparchive/wparchive/store.py:23-102`.

### 4.1 Tablolar

```sql
CREATE TABLE IF NOT EXISTS chats(
    id INTEGER PRIMARY KEY,
    jid TEXT UNIQUE NOT NULL,
    name TEXT,
    kind TEXT CHECK(kind IN ('group','dm','status','channel','other')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contacts(
    jid TEXT PRIMARY KEY,
    phone TEXT,
    saved_name TEXT,
    push_name TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media(
    sha256 TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    mime TEXT,
    orig_size INTEGER,
    stored_size INTEGER,
    width INTEGER,
    height INTEGER,
    duration REAL,
    compressed INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages(
    id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL REFERENCES chats(id),
    msg_id TEXT NOT NULL,
    sender_jid TEXT,
    sender_name TEXT,
    sent_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT,
    caption TEXT,
    media_sha256 TEXT REFERENCES media(sha256),
    quoted_msg_id TEXT,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    deleted_at TEXT,
    deleted_by TEXT,
    deletion_note TEXT,
    raw_json TEXT,
    UNIQUE(chat_id, msg_id)
);

CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    chat_jid TEXT,
    msg_id TEXT,
    summary TEXT,
    detail TEXT
);
```

Notlar:

- `chats.kind` CHECK'i `NULL` değerine izin verir; `kind` tanımsız `ensure_chat` çağrılarında (ör. doğrudan revoke) NULL kalabilir.
- `messages.kind` için CHECK yoktur; uygulama `KINDS` dışında değer yazmamaya çalışır.
- `messages` FK'ları `ON DELETE/UPDATE` içermez; `foreign_keys=ON` bağlantı bazında açıktır.
- `messages.msg_id` tek başına indeksli değildir; `UNIQUE(chat_id,msg_id)` otomatik indeksi vardır.
- Tarih/saat alanları TEXT ISO-8601 UTC (`+00:00`) beklentisiyle tutulur; SQLite CHECK kısıtı yoktur.
- `media.path` mutlak olarak yazılır; kök taşınırsa eski kayıtlar yeni kökle uyumsuz olabilir.

### 4.2 FTS5 ve trigger'lar

```sql
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text, caption, content='messages', content_rowid='id'
);

CREATE TRIGGER IF NOT EXISTS messages_fts_insert AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, text, caption)
    VALUES (new.id, new.text, new.caption);
END;

CREATE TRIGGER IF NOT EXISTS messages_fts_delete AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text, caption)
    VALUES ('delete', old.id, old.text, old.caption);
END;

CREATE TRIGGER IF NOT EXISTS messages_fts_update AFTER UPDATE OF text, caption ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, text, caption)
    VALUES ('delete', old.id, old.text, old.caption);
    INSERT INTO messages_fts(rowid, text, caption)
    VALUES (new.id, new.text, new.caption);
END;
```

- External-content FTS5; `text` ve `caption` aranır.
- FTS indeks `optimize` yalnızca `db-optimize` komutuyla yapılır; otomatik çalışmaz.
- Şema oluşturma mevcut DB'de FTS tablosunu geri doldurmaz/rebuild etmez; yeni eklenen FTS senaryosunda migration yoktur.
- `messages` üzerinde `text/caption` güncelleyen her ifade bu trigger alanlarına dahil olduğu için eski değer silinip yeni değer eklenir.

### 4.3 İndeksler

```sql
idx_messages_chat_time      ON messages(chat_id, sent_at);
idx_messages_time           ON messages(sent_at);
idx_messages_sender         ON messages(sender_jid);
idx_messages_media          ON messages(media_sha256);
idx_messages_deleted        ON messages(is_deleted);
idx_messages_deleted_time   ON messages(is_deleted, sent_at);
```

- `idx_messages_deleted_time`, silinmiş/silinmemiş filtre + zamana göre sıralamada geçici sıralamayı engellemek için eklenmiştir ve testlidir.
- `events` için zaman/tür indeksi yoktur.
- `chats.kind` için ayrı indeks yoktur.

### 4.4 Init ve migration mantığı

- `Store.__init__` bağlantı pragma'larını ayarlar ve `init_schema()` çağırır.
- `init_schema()` `executescript(SCHEMA)` ile tüm `IF NOT EXISTS` DDL'ini uygular, ardından `_migrate_chat_kinds()`.
- Tek migration `_migrate_chat_kinds`:
  - `sqlite_master`'tan `chats` DDL'ine bakar; `'channel'` geçmiyorsa tablo yeniden kurar.
  - `PRAGMA foreign_keys=OFF`, `chats__mig` oluştur, veriyi kopyala (`other` + `@newsletter/@broadcast` → `channel`), `chats` DROP, rename, finally `foreign_keys=ON`.
- Sürüm tablosu/`PRAGMA user_version` yoktur; başka kolon/tablo değişiklikleri için genel migration altyapısı yoktur.
- Mevcut DB'de yeni bir kolon eklemek `CREATE TABLE IF NOT EXISTS` ile olmaz; elle migration yazılması gerekir.
- `_migrate_chat_kinds` FK kapatmayı transaction içinde çağırma riski taşır (SQLite'da bu pragma transaction içinde etkisiz olabilir); gerçek eski DB ile test kapsamı yoktur.

### 4.5 Kritik veri değişmezleri

1. **Silinen mesajın orijinali asla silinmez/boşaltılmaz.** Yalnız `is_deleted`, `deleted_at`, `deleted_by`, `deletion_note` değişir.
2. **Tekrar teslim birleştirilir, çoğaltılmaz.** `UNIQUE(chat_id,msg_id)` + `ON CONFLICT`; mevcut metin/caption/medya/sent_at/quoted/raw korunur.
3. **Silme kolonları `store_message` tarafından ezilmez.** History geç gelirse içerik tamamlanır, silme durumu korunur.
4. **Mezar taşı kuralı:** Orijinali olmayan revoke için `is_deleted=1`, `deletion_note='original_missing'` satırı tutulur.
5. **Kurtarma notu:** Yalnız sonradan gelen `text/caption/media_sha256` doluysa `original_recovered_later`; medya sonradan `set_media_sha256` ile gelirse not değişmez.
6. **Medya dedup'ı ham veri SHA-256'sıdır.** Aynı ham bayt tek dosya/tek `media` satırı; sıkıştırılmış çıktı farklı olsa bile dedup ham SHA üzerindendir.
7. **`set_media_sha256` yalnız NULL'ı doldurur.** Mevcut medya bağlantısı değiştirilemez.
8. **`ensure_chat` adı yeni dolu değerle günceller; türü yalnız NULL'dan doldurur.** Yanlış tür bir kez yazıldıysa normal yoldan düzeltilmez.
9. **Bir mesaj olayı bir transaction'dır** (`store_message`); chat+contact+message+FTS aynı anda commit/rollback olur. Medya DB kayıtları ayrı transaction'lardadır.
10. **Her yazma `Store._lock` altındadır**; tek SQLite bağlantısı thread'ler arasında paylaşılır (`check_same_thread=False`).
11. **`received_at` mevcut satırda korunmaz:** çakışmada `excluded.received_at` önceliklidir ve normalizasyon her çağrıda şimdiyi üretir; tekrar teslimlerde ilk görülme zamanı ezilir.
12. **Geç kurtarılan mezar taşının `sent_at` değeri düzeltilmez:** ilk değer `deleted_at` olduğu için kronoloji/export günü silinme zamanına göre kalır.

---

## 5. Config eşlemesi ve ortam değişkenleri

### 5.1 Anahtar → alan → kullanım

| TOML anahtarı | Config alanı | Yükleme | Kodda kullanım |
|---|---|---|---|
| `[storage].root` | `StorageConfig.root` | `WPARSIV_ROOT` öncelikli; yoksa `/mnt/wparsiv` | Tüm yollar `db_path/media_dir/export_dir/backup_dir/session_dir/tmp_dir`; DiskWatch; export |
| `[storage].keep_backups_days` | `StorageConfig.keep_backups_days` | varsayılan 14 | `cmd_backup` retention **adet** |
| `[media].image_max_side` | `MediaConfig.image_max_side` | 1600 | `compress_image` en uzun kenar |
| `[media].image_format` | `MediaConfig.image_format` | `"webp"` | **Hiç kullanılmıyor**; çıktı daima WebP |
| `[media].image_quality` | `MediaConfig.image_quality` | 78 | `compress_image` |
| `[media].video_max_height` | `MediaConfig.video_max_height` | 720 | `compress_video` filtre |
| `[media].video_crf` | `MediaConfig.video_crf` | 30 | `compress_video` |
| `[media].audio_bitrate` | `MediaConfig.audio_bitrate` | `"24k"` | `compress_audio` |
| `[media].strip_gps` | `MediaConfig.strip_gps` | true | `_sanitize_exif` |
| `[media].workers` | `MediaConfig.workers` | 2 | `ThreadPoolExecutor(max_workers=max(1, workers))`; init'te sabitlenir |
| `[media].min_interval` | `MediaConfig.min_interval` | 1.0 | Yalnız `min_interval_live` yoksa onun fallback değeri; doğrudan kullanılmaz |
| `[media].min_interval_live` | `MediaConfig.min_interval_live` | 0.5 (yoksa legacy) | `_download` canlı aralık |
| `[media].min_interval_history` | `MediaConfig.min_interval_history` | 3.0 | `_download` history aralık |
| `[media].max_live_per_minute` | `MediaConfig.max_live_per_minute` | 60 | Token bucket başlangıç kapasitesi (init'te) + refill |
| `[media].max_history_per_minute` | `MediaConfig.max_history_per_minute` | 10 | Token bucket başlangıç kapasitesi (init'te) + refill |
| `[media].download_timeout` | `MediaConfig.download_timeout` | 30.0 | `_download_with_timeout` `Event.wait` |
| `[media].skip_history_media` | `MediaConfig.skip_history_media` | true | `_history_media_allowed` |
| `[media].history_media_max_age_days` | `MediaConfig.history_media_max_age_days` | 14 | `_history_media_allowed` |
| `[web].host` | `WebConfig.host` | `"127.0.0.1"` | `run_web` |
| `[web].port` | `WebConfig.port` | 8080 | `run_web`; README/örnek dosya 8080/8081 farkına dikkat |
| `[chats].include` | `ChatsConfig.include` | `[]` | `chat_allowed`: doluysa yalnız listelenenler |
| `[chats].exclude` | `ChatsConfig.exclude` | `[]` | `chat_allowed`: öncelikli dışlama |
| `session_db_name` (üst düzey) | `Config.session_db_name` | `"wparchive_neonize.db"` | `session_db_path` → `NewClient`, `sync_names` |
| `disk_warn_pct` (üst düzey) | `Config.disk_warn_pct` | 90 | `DiskWatch` eşiği |

### 5.2 Ortam değişkenleri

Kodda okunan tek ortam değişkeni:

- `WPARSIV_ROOT`: `[storage].root` değerini ezer, diğer ayarları etkilemez.

Başka `WP*` değişkeni, config yolu env'i, proxy env'i veya uygulama tarafından okunan başka env yoktur. Config yolu CLI `-c/--config` ile verilir; verilmezse `/home/omer/wparchive/wparchive/config.toml` (paket yanı) kullanılır. `os.umask(0o077)` bir ortam değişkeni değildir, süreç umask'ıdır.

### 5.3 Yerel ve örnek config farkları

- Yerel `wparchive/config.toml`: `root="/home/omer/wparsiv"`, `port=8081`, `keep_backups_days=336`.
- `config.example.toml`: `root="/mnt/wparsiv"`, `port=8081`, `keep_backups_days=336`.
- `DEFAULTS`/`WebConfig`: `port=8080`, `keep_backups_days=14`.
- README: `/mnt/wparsiv`, port 8080, 14 gün yedeği, 42 test; bunlar güncel kod/yerel config ile tam örtüşmüyor.
- `session_db_name` ve `disk_warn_pct` her iki TOML dosyasında `[chats]` altında kalmıştır; yükleyici üst düzeyde aradığı için etkisizdir (varsayılanlar aynı olduğundan şu an gözlemlenmez).

---

## 6. CLI komutları

Giriş: `python -m wparchive [-c CONFIG] <komut> ...`

| Komut | Argümanlar | Davranış |
|---|---|---|
| `init` | — | `ensure_dirs`, DB aç/kapat (şema + migration); yolu yazdırır |
| `run` | `--show-qr` | `ensure_dirs`, Store, `ArchiveClient.run()`; QR'ı terminale de basar; bitişte Store kapatır |
| `web` | — | `ensure_dirs`, Store, `run_web` (uvicorn) |
| `export` | `--days N` (varsayılan 2), `--date YYYY-MM-DD`, `--all` | `--date` > `--all` > `--days`; dosya sayısı ve ilk 10 yol yazdırılır |
| `backup` | — | DB backup + retention; hedef yol ve toplam/tutulan sayı yazdırılır |
| `sync-names` | — | Oturum DB'sinden isim senkronu; sayaçları yazdırır |
| `db-optimize` | — | FTS optimize + WAL checkpoint; tek seferlik bakım |

- `main` bilinmeyen komut için 2 döndürür; başarılı komutlar 0.
- `-c/--config` global argümandır; argparse'da alt komuttan önce verilmesi gerekir.
- Komut istisnaları yakalanmaz; geçersiz tarih, bozuk TOML vb. traceback ile sonlanır.
- Systemd unit/timer dosyaları depoda yoktur; zamanlanmış export/backup dış ortama bırakılmıştır.
- `pyproject.toml` console-script tanımlamaz; giriş noktası `python -m wparchive`.

---

## 7. Web endpoint'leri

Kaynak: `/home/omer/wparchive/wparchive/web.py:301-479`.

| Metot / Yol | Parametreler | Dönüş | Notlar |
|---|---|---|---|
| `GET /` | `q`, `chat`, `sender`, `from` (alias `from_`), `to`, `deleted` `^[01]?$`, `tab` `^(group\|dm\|channel\|other)?$`, `page` ≥1 | `HTMLResponse` | Herhangi bir filtre doluysa `search`+`search_count`; hiç yoksa `recent(50)`; sidebar sekmeleri, filtre formu, sayfalama; `tab` tek başına filtre sayılır |
| `GET /view/{chat_id}` | path int; `page` ≥1 | `HTMLResponse` | Chat yoksa 404; sayfa başına 50; en yeni blok kronolojik; gün ayırıcı; kendi mesajları sağda (`raw_json.from_me`); silinen bubble kırmızı; önceki/sonraki sayfa |
| `GET /search` | `q`, `chat`, `sender`, `from`, `to`, `deleted` int -1..1 (varsayılan -1 = tümü), `kind` `group\|dm\|channel\|other\|status`, `page` ≥1, `page_size` 1..200 (varsayılan 50) | `JSONResponse` | `{"page","count","total","results":[...]}`; `Cache-Control: no-store`; sonuçlarda `raw_json` yok, `media_url` var |
| `GET /chats` | `kind` aynı regex | `JSONResponse` | `{"chats":[dict]}`; mesaj sayısı/`last_at` dahil; cache başlığı ayarlanmıyor |
| `GET /chat/{chat_id}` | path int; `page` ≥1; `page_size` 1..200 | `JSONResponse` | `{"chat":{...},"page":...,"messages":[...]}`; 404 chat yok; cache başlığı yok |
| `GET /media/{sha256}` | lowercase hex64 | `FileResponse` | DB'deki yol; yoksa 404; `Cache-Control: public, max-age=3600, immutable`; MIME DB'den |
| `GET /health` | — | `JSONResponse` | `{"status":"ok","messages":N,"time":UTC}`; `no-store` |

Genel:

- FastAPI docs/redoc kapalıdır.
- Kimlik doğrulama/yetkilendirme yoktur; varsayılan bağlama `127.0.0.1`'dir. `host` değiştirilirse arşiv doğrudan ağa açılır.
- HTML tarafında kullanıcı metinleri `_esc` ile kaçırılır.
- Sidebar sekmeleri sadece `group/dm/channel` + tümü gösterir; `status`/`other` için sekme yoktur, ancak API `status` kabul eder.
- Sidebar sekme linkleri mevcut arama/tarih filtrelerini taşımaz; linke basınca filtreler kaybolur.
- `GET /` ve `/chat/{id}` gibi HTML/JSON uçlarının çoğunda `no-store` yok; yalnız `/search` ve `/health` açıkça `no-store` döndürür.
- `/media` yolu yalnız DB'den geldiği ve SHA formatı zorunlu olduğu için istemci kaynaklı path traversal engellenir; DB'nin güvenilirliği varsayılır.

---

## 8. Medya pipeline'ı

### 8.1 Tür bazlı işleme

| `msg_kind` | İşlem | Çıktı | Not |
|---|---|---|---|
| `image` | Pillow; RGB'ye çevir; uzun kenar ≤ `image_max_side`; LANCZOS; WebP q `image_quality`, method 4; GPS EXIF temizliği; çekim tarihi EXIF'te kalır | `.webp`, MIME `image/webp`, `compressed=1` (küçültme başarılıysa) | Animasyonlu görsellerde ilk kare; alfa kanalı RGB'ye çevrilirken kaybolur; XMP GPS temizlenmez |
| `video` | ffmpeg: `scale=-2:'min(max_h,ih)'`, libx264, CRF ayarı, preset medium, AAC 96k, `+faststart`, metadata `-map_metadata -1` | `.mp4`, MIME `video/mp4`, boyut/süre ffprobe | ffprobe başarısızsa boyut/süre `None`; ffmpeg için timeout yok |
| `audio` | ffmpeg: libopus, ayarlanan bitrate, 24 kHz, mono, video yok, metadata atılır | `.opus`, MIME `audio/ogg` | MIME ile uzantı farklı görünür (OGG konteyner/Opus codec); web `audio/` olarak servis eder |
| `sticker` | Ham veri olduğu gibi | orijinal uzantı/MIME, `compressed=0` | `image/webp` olsa da image sıkıştırması uygulanmaz |
| `document` | Ham veri olduğu gibi | dosya adı uzantısı veya MIME uzantısı, `compressed=0` | Belge asla yeniden kodlanmaz |
| diğer | Ham veri | uzantı/MIME | `_maybe_queue_media` yalnız beş türü kuyruğa alır; doğrudan `process_job` çağrısında diğer türler de ham saklanır |

Ortak:

- Orijinal boyut `orig_size`, saklanan boyut `stored_size`.
- Sıkıştırma sonrası uzunluk orijinalden **küçük değilse** orijinal baytlar, orijinal uzantı ve MIME geri alınır; boyut/süre ilan edilen `MediaRef` değerlerine döner; `compressed=0`.
- Uzantı seçimi `ext_for_mime`: dosya adındaki son noktadan sonra 1-5 karakter varsa onu kullanır; bu string özel karakter/`/` içerebilir (güvenlik/uyumluluk riski; dosya yolu `<sha>.<ext>` olduğu için ana dizin dışına çıkmak normalde mümkün değil ama alt dizin oluşmaması nedeniyle yazma hatası verebilir).
- `MIME_EXT_OVERRIDES` yaygın türleri kapsar; `mimetypes.guess_extension` fallback'i platforma bağlıdır.
- `compress_image` `image_format` ayarını yok sayar.
- Dosya adı: `media/<sha[:2]>/<sha>.<ext>`; `.part` + `chmod 600` + `replace` atomik.
- `_write_media_file` aynı SHA için eşzamanlı iki worker'da aynı `.part` yolunu kullanabilir (dedup kontrolünden önce yarış); test kapsamı yok.
- DB'de medya kaydı varken dosya diskten silinmişse `process_job` mevcut kaydı görür, dosyayı yeniden üretmez; `/media` 404 verir.
- Medya DB kaydı ile mesaj bağlantısı iki ayrı transaction'dır; arada çökme olursa dosya+`media` satırı yetim kalabilir, mesaj medyasız kalır. Otomatik temizlik/GC yoktur.
- `events.detail` medya hatalarında `"<ExceptionType>: <mesaj>"` ilk 300 karakter olarak saklanır; ffmpeg stderr'in son 400 karakteri bu mesajın içinde olabilir.

### 8.2 Hata yönetimi

- İndirme yok/boşsa: `RuntimeError("empty download")`; worker yakalar, `media_error` event'i; mesaj korunur.
- İndirme/FFmpeg/Pillow/DB hatası: `_process_safe` yakalar, log + `media_error`; thread pool ölmez.
- `raw_bytes` yok ve `downloader` yok: `media_error` (`summary="no_source"`), mesaj medyasız.
- `downloader` `None` döndürebilir; `if not raw_bytes` ile hata sayılır.
- Otomatik yeniden deneme yoktur; aynı mesaj tekrar teslim edilirse (history/canlı) yeni iş oluşabilir. Başarısız indirmelerin "bir kez denendi" kaydı yoktur.
- `ffmpeg`/`ffprobe` varlığı başlangıçta kontrol edilmez (`check_tool_available` kullanılmaz); eksikse her video/ses işi ayrı ayrı hata verir.

### 8.3 Eşzamanlılık, hız sınırlama, timeout

- ThreadPool: `workers` (varsayılan 2) ile paralel indirme/sıkıştırma işi. Kuyruk sınırsızdır.
- İndirme çağrıları `_download_lock` ile serileştirilir (FFI güvenliği); sıkıştırma worker'larda paraleldir.
- Sınıf bazlı iki ayrı politika:
  - canlı: `min_interval_live` + `max_live_per_minute` token kovası,
  - history: `min_interval_history` + `max_history_per_minute`.
- Token kovası başlangıçta tam kapasitedir; saniyede `cap/60` dolum; her indirme bir token harcar.
- `_download` sırası:
  1. `_bucket_lock` al,
  2. son çağrıdan bu yana `min_interval_*` kadar bekle (uyursa kilit tutulur),
  3. token kovasını doldur; token < 1 ise `(1-token)*60/cap` kadar uyu (yine `_bucket_lock` tutulur),
  4. tokenı düş,
  5. `_bucket_lock` bırak,
  6. `_download_lock` al,
  7. watchdog ile indir,
  8. `finally` ile `_last_call[key] = time.monotonic()`,
  9. `_download_lock` bırak.
- `max_*_per_minute < 1` ise `ValueError` fırlatılır; worker bunu `media_error` yapar.
- Timeout: `download_timeout` saniye beklenir; süre aşımında `TimeoutError`; indirme thread'i daemon olarak arka planda bırakılır, sonucu yok sayılır.

Kod incelemesinde görülen eşzamanlılık riskleri:

1. **Aralık hesabı indirme kilidinden önce yapılıyor.** İkinci worker, ilk indirme sürerken `_last_call` eski değerine göre bekleme süresini hesaplayıp token harcayabilir, sonra `_download_lock`'ta bekler; ilk indirme bitince aralık beklemeden hemen indirmeye başlar. Amaçlanan "önceki `download_any()` dönüşünden sonra en az `min_interval`" garantisi eşzamanlı kuyrukta zayıflar.
2. **Token kovası kilidi iki sınıf tarafından paylaşılıyor.** Token tükendiğinde uyku `_bucket_lock` altında tutulduğundan, bir sınıfın bütçesi beklerken diğer sınıf da kova kilidini alamaz; "bağımsız bütçeler" pratikte birbirini geciktirebilir. Mevcut test bu durumu eşzamanlı iki bekleme ile sınamaz.
3. **Timeout sonrası terk edilen indirme kilidi bırakır.** `_download_with_timeout` hata fırlatınca `finally` `_download_lock`'ı serbest bırakır; arka plandaki eski indirme hâlâ çalışırken yeni indirme başlayabilir. Bu, FFI serileştirme varsayımını ihlal eder.
4. **MediaProcessor reconnect'ler arasında tek örnektir.** `ArchiveClient.run()` yeni `NewClient` oluştursa da `self.media` aynı kalır; kuyruktaki `downloader` kapanışları eski/ durdurulmuş istemciyi çağırabilir. Bağlantı kesildiğinde bekleyen işler iptal edilmez.
5. **Kuyruk sınırsızdır ve history atlaması worker içinde yapılır.** Büyük history sync'te atlanacak medya için de on binlerce future kuyruğa girebilir.
6. `_process_safe` yalnız `Exception` yakalar; `BaseException` (ör. SystemExit) worker'ı beklenmedik biçimde sonlandırabilir.

---

## 9. Test envanteri

**Toplam:** 69 test (README'deki "42" güncel değil). Testler statik olarak incelendi; bu görevde çalıştırılmadı; testler geçici DB/dosya oluşturur.

### Fixture'lar — `/home/omer/wparchive/tests/conftest.py`

| Satır | Fixture | İçerik |
|---|---|---|
| 8 | sys.path | Depo kökünü ekler |
| 21-30 | `cfg(tmp_path) -> Config` | Geçici kök altında varsayılan `Config`; `ensure_dirs` çağrılır |
| 33-37 | `store(cfg)` | `Store(cfg.storage.db_path)`; teardown `close()` |

Diğer test dosyalarındaki yerel yardımcılar: `test_web.client`, `test_web.seed`, `test_media.jpeg_bytes`, `test_media._ffmpeg_run`, `test_media._probe`, `test_namesync._make_session`, `test_handlers._client`, `test_store.msg`.

### Dosya bazında kapsam

| Dosya | Test | Kapsam |
|---|---:|---|
| `/home/omer/wparchive/tests/test_normalize.py` | 8 | `chat_kind_for_jid`; `mask_jid`; geçerli/geçersiz mesaj normalizasyonu; bilinmeyen kind→other; deletion normalizasyonu; UTC ISO yardımcıları; `slugify` |
| `/home/omer/wparchive/tests/test_store.py` | 20 | Şema+FTS arama; tekrar birleştirme (text blanklenmez); bulunan revoke orijinali korur; eksik→mezar taşı→history kurtarma; revoke idempotency; transaction rollback; iç içe transaction; medya upsert/get + SHA doğrulama; arama filtreleri; backup; events + disk yüzdesi; chat list/mesaj sayfası; `search` vs `search_count` eşleşmesi (genişletilmiş); sender listesi; recent sırası; chat sayfası en yeni blok; eski OFFSET matematiğiyle eşdeğerlik; sayfaların kesişmemesi/tie-break; silinme indeksi query planı |
| `/home/omer/wparchive/tests/test_media.py` | 20 | Görsel ölçekleme + GPS EXIF silme + tarih koruma; küçük görsel boyutu; görsel iş akışı + dedup; sticker/belge ham; sıkıştırma büyürse orijinal; indirme hatası event; ffmpeg video 720p; küçük video; ses Opus; history varsayılan atlama; canlı etkilenmez; skip=false genç/eski/bilinmeyen yaş; canlı/history pacing ayrımı; timeout + media_error; token bucket tükenmesi; 60 sn sonra dolum; sınıf bütçelerinin ayrı olması |
| `/home/omer/wparchive/tests/test_namesync.py` | 3 | PN + LID ad senkronu, kişi/sohbet/gönderen doldurma, idempotency; eksik session; session DB'ye yazmama (boyut/mtime) |
| `/home/omer/wparchive/tests/test_export.py` | 3 | Silinmiş + medya bağlantılı günlük Markdown; boş gün; slug çakışması |
| `/home/omer/wparchive/tests/test_pipeline.py` | 2 | Sahte olaylarla uçtan uca: mesaj→DB, görsel→medya, history tekrarı, revoke, mezar taşı, senkron kayıt, arama, export; exclude filtresi |
| `/home/omer/wparchive/tests/test_web.py` | 10 | `/search` JSON; silinmiş filtresi; sender/tarih; HTML arama; medya preview; `/chat/{id}` + 404; `/media` + path traversal; `/health`; cache header'ları; `/view` kendi mesajı sağda |
| `/home/omer/wparchive/tests/test_handlers.py` | 3 | **Yeni/untracked:** `PushName` olayında `NewPushName` stringinin proto yerine saklanması; `GroupInfoEvent.Name.Name`; `JoinedGroup.GroupInfo.GroupName.Name` |

### Çalışma koşulları ve bilinen boşluklar

- `test_media` içindeki üç video/ses testi ffmpeg/ffprobe yoksa `skipif` ile atlanır; `pytestmark_ffmpeg` değişkeni tanımlı ama kullanılmıyor. Görsel testleri her zaman çalışır.
- Bazı testler `MediaProcessor` oluşturup `close()` çağırmaz; executor thread'leri test sonuna kadar kalabilir.
- `test_media.test_download_timeout_abandons_and_reports` 0.5 sn uyuyan thread'e karşı 0.45 sn üst sınır kullanır; yavaş ortamda teorik flakiness.
- `test_normalize.test_iso_helpers` içinde `or True` nedeniyle bir iddia etkisizdir.
- `test_handlers` handler'ları doğrudan çağırır; `_safe`, `chat_allowed`, boş ad fallback'i, düz string ad durumu test edilmez.
- Kapsam dışı kalan önemli alanlar: `load_config`/TOML, `ArchiveClient.run` reconnect/QR/session-invalid akışı, `extract_payload` proto varyantları, gerçek `_on_message`/`_on_history`, `export --all` semantiği, backup retention, rate limiter eşzamanlılık yarışları, `MediaProcessor` reconnect sonrası eski client, migration, ffmpeg olmayan ortam, Windows/ASCII dışı dosya adları.

---

## 10. Riskli/dağınık noktalar, eksikler ve geliştirme kuralları

### 10.1 Yüksek öncelikli davranış riskleri

1. **`export --all` bütün arşivi dışa aktarmıyor.** En yeni mesajın tarihinden bugüne döngü kuruyor; en eski mesajdan başlaması için `sent_at ASC`/`MIN(sent_at)` gerekiyor. Komut adı, yardım metni ve README ile çelişiyor.
2. **Config'in iki anahtarı mevcut/örnek TOML'de yanlış kapsamda.** `session_db_name` ve `disk_warn_pct` `[chats]` altında; yükleyici üst düzey okuyor. Kullanıcı değiştirirse sessizce yok sayılır.
3. **Rate limiter eşzamanlılık yarışı.** Aralık beklemesi `_download_lock` alınmadan önce hesaplanıyor; eşzamanlı ikinci iş beklemeden başlayabilir. `_bucket_lock` uyku sırasında tutulduğundan sınıflar birbirini bloke edebilir. Bu, ban riskini azaltmak için eklenen throttle'ın amaçlanan davranışıyla doğrudan ilgilidir.
4. **Watchdog timeout'u indirme kilidini bırakıyor.** Arka planda çalışmaya devam eden indirme ile yeni indirme paralel olabilir; FFI serileştirme varsayımı bozulur. Ayrıca daemon thread'ler birikebilir.
5. **Medya processor'ı reconnect boyunca yaşıyor.** Eski neonize client'a bağlı downloader kapanışları kuyrukta kalabilir; bağlantı kesilince iptal yok. `NewClient` çağrısı `try` dışında; kurucu hatası süreci düşürebilir.
6. **Revoke hedefi chat filtresinden geçmiyor.** `key.remoteJID` dışlanmış bir sohbetse mezar taşı/chat satırı yazılabilir.
7. **Revoke tekrarı yanlış sınıflandırılıyor.** Zaten silinmiş mevcut mesaj için `apply_deletion` `"tombstone"` döner ve `revoke_missing` event'i yazılır; içerik korunur ama olay anlamı/telemetri yanlış.
8. **Kurtarılan mezar taşının zamanı ve notu eksik güncelleniyor.** `sent_at` silinme zamanı olarak kalıyor; yalnız medya sonradan gelirse `deletion_note` `original_missing` kalıyor.
9. **`received_at` tekrarlarda eziliyor.** Aynı mesajın history kopyası `received_at`'ı şimdiyle değiştirebilir; "ilk görülme" bilgisi kaybolur.
10. **`raw_json` tam olay değil.** Canlı/history akışında yalnız birkaç alan saklanıyor; `extract_payload` docstring'indeki "raw event keeps everything" iddiası ve `normalize.raw_json_of` genel kullanımı gerçeği yansıtmıyor. Bu, ileride yeni alan çıkarma/yeniden işleme imkânını sınırlar.
11. **Mesaj düzenlemeleri arşivlenmiyor.** Yalnız `message_edit` event'i yazılıyor; editlenmiş yeni içerik ayrı sürüm olarak tutulmuyor. Orijinali koruma kuralı gereği bu bilinçli olabilir; ancak edit payload'ı kaybolur.
12. **`image_format` ayarı ölü.** Config'te var, kod her zaman WebP üretiyor; kullanıcı ayarı yanıltıcı.
13. **Migration altyapısı kırılgan.** Sürüm yok, yalnız `channel` özel migration'ı var, FK kapatma transaction içinde yapılıyor, eski DB'de FTS rebuild yok. Şema değişikliği yapan geliştirici elle migration ve test yazmalı.
14. **Medya hattı sağlamlık açıkları:** aynı SHA için `.part` yarışı; DB kaydı varken dosya yoksa onarılmaması; DB kaydı ile mesaj bağlantısı arasındaki yetim kayıtlar; otomatik GC yok; ffmpeg için timeout yok; başarısız indirme tekrar politikası yok; `check_tool_available` kullanılmıyor.
15. **Web/export zaman tutarsızlığı.** Web UTC metin gösteriyor ve date-only filtreleri UTC'ye çeviriyor; export yerel güne göre sınırları çeviriyor. Bu, gece yarısı civarındaki mesajların listede/export'ta farklı güne düşmesine yol açabilir.
16. **Arama fallback farkı.** FTS hata verdiğinde yalnız `messages.text` LIKE aranıyor; `caption` araması kayboluyor; fallback'te `%`/`_` kaçırılmıyor; FTS sorgusundaki gömülü tırnak sözdizimi hatasına yol açabiliyor.
17. **Web güvenlik varsayımları:** kimlik doğrulama yok; `host` değiştirilirse tüm içerik açılır. `/chats` ve `/chat/{id}` `no-store` döndürmüyor. HTML kaçışı büyük ölçüde doğru, ancak silinme zamanı gibi birkaç DB metni `_esc`'siz birleştiriliyor; DB'ye güveniliyor.
18. **Log/privacy sınırları:** `_safe` `exc_info` ile traceback loglar; `RedactFilter` yalnız `record.msg` ve string `args` üzerinde çalışır, traceback içindeki istisna metnini/JID'leri maskelemeyebilir. `media_error` detail'ında ffmpeg stderr olabilir. CLI `print` çıktıları log filtresinden geçmez; export yolları sohbet slug'ı (adı) içerir. `mask_jid` yalnız log/UI etiketlerinde kullanılır; UI'da bazı yerlerde tam JID gösterilir.
19. **Dokümantasyon kodu geçmişten anlatıyor:**
   - README 42 test, güncel 69.
   - README port 8080; yerel/örnek config 8081; varsayılan 8080.
   - README `chats.kind` listesinde `channel` yok; migration var.
   - README foto q80/video crf28; kod 78/30.
   - README yedek 14 gün; yerel config 336; kod adet tutuyor.
   - README session invalid sonrası otomatik QR yeniden başlatma anlatıyor; güncel kod manuel müdahale için duruyor.
   - RISK-RAPORU tarihli bir öneri raporu; bazı öneriler (history skip, pacing, timeout, manuel re-pair) sonradan koda girmiş, bazıları (DeviceProps, WAM) yok. Güncel durum için tek başına kullanılmamalı.
20. **Ölü/dağınık kod:** `Store.mark_deleted`, `Store.record_missing_deletion`, `check_tool_available`, `web._kind_label`, `pytestmark_ffmpeg`, `MediaConfig.image_format`, `_row_json(storage_root)` argümanı, `_handle_revoke(raw)` argümanı, `DiskWatch` thread'i için durdurma yolu yok. Bunlar drift/yanlış kullanım riski taşır.
21. **Test boşlukları:** yukarıdaki davranışların çoğu (reconnect/QR, config kapsamı, export --all, throttle yarışı, eski client, web tarih dilimi, migration) test edilmiyor.

### 10.2 Geliştirme yaparken uyulması gereken kurallar

1. **Salt-okunur sözleşmesi:** WhatsApp'a yazan hiçbir neonize API'si çağrılmamalı: mesaj gönderme, revoke, edit, delete, grup oluşturma/katılma/ayrılma, profil değiştirme, okundu işaretleme, pin, upload vb. İzin verilen dış etkileşimler: olay callback'leri, `get_me()`, `client.download_any()` (medya okuma), `connect()/stop()`, QR callback'i. `request_history_sync()` gibi ek on-demand istekler kullanıcı onayı olmadan eklenmemeli. Değişiklikten sonra README'deki grep doğrulaması tekrarlanmalı.
2. **Silinen mesaj kuralı dokunulmazdır:** `text`, `caption`, `media_sha256` silinmez/boşaltılmaz; `messages` satırı DELETE edilmez. Merge mantığı COALESCE ile tamamlar, mevcut değeri ezmez; silme kolonlarını `store_message` güncellemez. Bu kuralı gevşeten bir refactor kabul edilmemeli.
3. **Transaction disiplini:** Tüm DB yazmaları `Store._tx()` içinde yapılmalı; dışarıdan doğrudan `_conn` kullanılmamalı (mevcut `namesync` ve testler bunun istisnası; yeni kod eklemeyin). İç içe çağrı dış transaction'a katılır; hata dışarıda rollback etmelidir. `events` yazımı arşiv akışını bozmamalıdır.
4. **DB değişiklikleri:** Şema değişikliğinde `SCHEMA` + idempotent migration + mevcut DB testi birlikte eklenmeli; FTS trigger'ları ve `msg_id/chat_id` unique kuralı korunmalı. Sürüm mekanizması yoksa eklemek için ayrı tasarım gerekir.
5. **JID/gizlilik/log:** Kullanıcı içeriği, tam telefon/JID, kişi adı loglanmamalı; `mask_jid` kullanılmalı; exception loglarında traceback'in kullanıcı verisi taşıyabileceği unutulmamalı. Yeni `print` eklenmemeli; export dosya adları dahi kişisel veri içerebilir. Hata `detail` alanına ham içerik/istisna metni koyarken sınırla.
6. **Dosya sistemi:** Kalıcı veri dosyaları `600`, dizinler `700`; atomik yazma için `.tmp`/`.part` + `replace`; `os.umask(0o077)` yalnız CLI girişinde ayarlanır, doğrudan kütüphane kullanımında izinlerin umask'a bağlı olacağı unutulmamalı.
7. **Oturum DB'si:** `session/` altındaki neonize DB tam yetki içerir; uygulama kodu onu yalnız `mode=ro` okumalı, backup'a dahil etmemeli, loglamamalı. `namesync` bu kuralı uygular.
8. **Medya işleme:** Dedup anahtarı ham veri SHA-256'sı korunmalı; yeni türlerde `compress_*` çıktısı orijinalden küçük değilse orijinali koruma kuralı uygulanmalı; MIME/uzantı kullanıcı girdisinden gelen dosya adına güvenmeden güvenli seçilmeli; hız sınırı değişiklikleri eşzamanlılık ve ban riski açısından test edilmeli; indirme timeout'u ve hata event'i korunmalı; kuyruk taşmasına karşı history atlaması submit öncesine alınabilir.
9. **Config:** Yeni anahtar için doğru TOML kapsamı, `DEFAULTS`, dataclass alanı, `load_config` eşlemesi, kullanım yeri ve örnek config birlikte güncellenmeli; kullanılmayan ayar eklenmemeli. Sır/kişisel yol koda hard-code edilmemeli; kök `cfg.storage.root`'tan türetilmeli. `session_db_name`/`disk_warn_pct` düzeltilirken mevcut yanlış kapsamlı dosyalar geriye dönük uyum/uyarı açısından düşünülmeli.
10. **Olay handler'ları:** Yeni/ değiştirilen handler `_wire_events`'e `_safe(...)` ile bağlanmalı; `chat_allowed` kararı olayın girdiği her yolda uygulanmalı (revoke hedefi ve group/push dahil); protobuf alanlarının wrapper olup olmadığı testli proto örnekleriyle doğrulanmalı; istisna stream'i öldürmemeli.
11. **Web:** Tüm kullanıcı DB metinleri HTML'e kaçırılarak basılmalı; medya yolu istemciden alınmamalı, SHA regex korunmalı; yeni endpoint'te auth varsayımı yapılmamalı (uygulama localhost'a tasarlandı); cache başlıkları dinamik içerikte `no-store`, içerik-adresli medyada immutable kalmalı; arama ve sayım `_compile_search_clauses` paylaşımı korunmalı.
12. **Test:** Her davranış değişikliği için mevcut fixture'larla test eklenmeli; ffmpeg gerektiren testler skip koşulunu korumalı; testlerin geçici root dışına yazmamasına dikkat edilmeli. Değişiklikten sonra `.venv/bin/python -m pytest tests/ -q` çalıştırılmalı; yeni `test_handlers.py` gibi untracked dosyaların commit kapsamına alınması unutulmamalı.
13. **Dokümantasyon:** README/RISK/config.example koddaki gerçek değerlerle senkron tutulmalı; özellikle port, test sayısı, medya parametreleri, yedek retention semantiği, QR/session-invalid davranışı ve config kapsamı düzeltilmeli.

---

### Kapanış özeti

wparchive, tek süreçte olay-tabanlı bir neonize istemcisi (`client.py`), tek SQLite dosyasında mesaj/medya/kişi/olay arşivi (`store.py`), içerik-adresli medya hattı (`media.py`), salt-okunur isim senkronu (`namesync.py`), Markdown export (`export.py`) ve FastAPI arayüzünden (`web.py`) oluşur. En hassas değişmez silinen mesajın orijinalini korumaktır; en hassas operasyonel risk ise medya indirme hız sınırının eşzamanlılık altında amaçlandığı gibi çalışmaması ve büyük history sync sırasında oluşan indirme patlamasıdır. Yeni geliştirmelerde önce `export --all`, TOML anahtar kapsamı, revoke filtre/tekrar sonucu ve throttle yarışı ele alınmalı; ardından test boşlukları kapatılmalıdır.
