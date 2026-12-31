# wparchive — Salt-okunur WhatsApp Kişisel Arşivi

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/SQLite-FTS5-003B57?logo=sqlite&logoColor=white" alt="SQLite FTS5">
  <img src="https://img.shields.io/badge/MCP-read--only-6E56CF" alt="MCP read-only">
  <img src="https://img.shields.io/badge/anlamsal%20arama-yerel%20Qwen3-0EA5E9" alt="Yerel anlamsal arama">
  <img src="https://img.shields.io/badge/testler-381%20ge%C3%A7ti-brightgreen" alt="381 test geçti">
  <img src="https://img.shields.io/badge/durum-aktif%20geli%C5%9Ftirme-blue" alt="Aktif geliştirme">
</p>

<p align="center"><b>WhatsApp kişisel arşivi: mesajlar, silinen orijinaller ve medya — yerel, salt-okunur ve aranabilir.</b></p>

> [!NOTE]
> Bu depo kişisel bir arşiv aracıdır; WhatsApp oturumu, mesaj veritabanı, medya dosyaları, yedekler ve API anahtarları repoya dahil değildir.

- **CLI (birincil arayüz):** arama, filtreleme, dışa aktarma, yedekleme, sağlık kontrolü, anlamsal indeks
- **MCP sunucusu:** 27 salt-okunur araç (FTS5 + anlamsal + hibrit arama + medya OCR/transkript + görevler + bağlam/ask/brifing/profil penceresi)
- **Anlamsal arama:** yerel Qwen3-Embedding + ayrı, yeniden üretilebilir vektör indeksi
- **Web arayüzü:** isteğe bağlı FastAPI arayüzü (`127.0.0.1:8081`)
- **Medya hattı:** SHA-256 tekilleştirme, WebP/video/ses sıkıştırma, EXIF GPS temizleme
- **Yedekler:** SQLite backup API + katmanlı saklama + gzip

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
│   ├── semantic.py    yerel embedding istemcisi + anlamsal arama/indeks
│   ├── auth.py        LAN API bearer-token doğrulaması (web + MCP HTTP)
│   ├── mcp_server.py  MCP sunucusu (stdin/stdout veya streamable-http)
│   ├── export.py      gecelik Markdown dökümleri
│   ├── web.py         FastAPI arama arayüzü (127.0.0.1:8081)
│   ├── extract.py     yerel OCR/PDF/Whisper çıkarımı (yan DB: extract/text.sqlite)
│   ├── tasks.py       kural tabanlı görev çıkarımı + hatırlatma yan DB'si (tasks/tasks.sqlite)
│   ├── ask.py         kural tabanlı, LLM'siz kanıt Q&A (wparchive ask)
│   ├── briefings.py   günlük/haftalık şablonlu brifing
│   ├── profiles.py    kişi/sohbet/konu profilleri + zaman çizelgesi
│   └── __main__.py    CLI: run|web|export|backup|init|search|semantic-index|chats|messages|stats|doctor|mcp|ask|briefing|profile|...
└── tests/             birim + sahte-olay + CLI/MCP testleri

/home/omer/wparsiv/                   # arşiv kökü (700; config ile değişir)
├── db/wparchive.sqlite               # ana veritabanı (WAL)
├── media/<sha[0:2]>/<sha>.<ext>      # sıkıştırılmış medya (tek kopya)
├── export/<grup-slug>/<YYYY-MM-DD>.md
├── backup/wparchive-*.sqlite(.gz)    # saatlik anlık görüntüler, katmanlı saklama
├── semantic/embeddings.sqlite        # anlamsal vektör indeksi (yeniden üretilebilir; yedek dışı)
└── session/                          # neonize oturumu + qr.png (700)
```

## Kurulum

Python **3.12+** gerekir (anlamsal arama `math.sumprod` kullanır).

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
                    [--type TYPE]... [--with-media any|yes|no]
                    [--semantic|--hybrid] [--min-score F]
                    [--view compact|full] [--include-reactions]
                    [--page N] [--page-size N] [--json]
$W semantic-index [--rebuild] [--batch-size N] [--json] [--quiet]
$W extract [--limit N] [--force] [--retry-errors] [--sha SHA] [--json] [--quiet]
$W search-media "kelime" [--page N] [--page-size N] [--json]
$W digest [--since ZAMAN] [--since-message-id ID] [--chat ...] [--kind ...]
                    [--max-chars N] [--json]
$W resolve-chat "isim" [--json]
$W ask "soru" [--chat ...] [--kind ...] [--type ...] [--sender ...]
                    [--max-evidence N] [--include-deleted] [--json]
$W briefing [daily|weekly] [--date YYYY-MM-DD] [--timezone TZ] [--save] [--json]
$W profile person|chat|topic ... [--json]
$W tasks extract|list|upcoming|due|add|done|dismiss|stats ...
$W chats [--kind group|dm|channel|status|other] [--json]
$W messages CHAT_ID [--type TYPE]... [--with-media any|yes|no]
                    [--view compact|full] [--include-reactions]
                    [--page N] [--page-size N] [--json]
$W stats [--json]         # özet istatistikler + anlamsal indeks durumu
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
medya dosyası, tarih, silinme) formda ve sohbet görünümünde bulunur; arama
modu seçicisinde **🧠 anlamsal** seçeneği de vardır.
`messages` sayfa 1'de sohbetin en yeni sayfasını kronolojik sırada döner. Tüm okuma komutları
`raw_json` ve medya dosya yollarını dışarıda bırakır; medya yolu yalnızca
`stats`/`get_media` meta verisinde yerel olarak görünür.

### Anlamsal arama (semantic search)

`wparchive search "..." --semantic` kelime eşleşmesi yerine **anlam** arar:
eşanlamlılar, farklı ifadeler ve Türkçe/İngilizce çapraz sorgular FTS5'in
kaçırdığı mesajları bulabilir. Aynı filtreler (`--chat`, `--sender`,
`--from/--to`, `--deleted`, `--kind`, `--type`, `--with-media`) ve sayfalama
geçerlidir; her sonuçta `score` (kosinüs benzerliği, yüksek=daha iyi) bulunur.
`--min-score` verilmezse config'teki `[semantic] min_score` (varsayılan 0.65)
kullanılır.

Yerel embedding modeli **Qwen3-Embedding-0.6B** (GGUF, q8_0, çok dilli),
llama.cpp `llama-server` üzerinden çalışır; bulut/API anahtarı gerekmez.
`[semantic] url` boşsa wparchive ilk aramada `127.0.0.1:8084` üzerinde özel
bir `llama-server` başlatır ve süreç çıkışında durdurur (Linux'ta üst süreç
SIGTERM/SIGKILL alsa bile `PDEATHSIG` ile alt süreç temizlenir). Harici çalışan
bir llama-server kullanmak için `url` ayarlanır. Portta zaten sağlıklı bir
sunucu varsa wparchive `/props` üzerinden model yolunu doğrular; farklı veya
doğrulanamayan bir modeli asla kullanmaz. Web arayüzü uygulama ömrü boyunca tek
bir embedding motoru paylaşır; her aramada model yeniden yüklenmez ve eşzamanlı
istekler birbirinin sunucusunu kapatmaz.

Model dosyası (bir kez):

```bash
mkdir -p ~/.local/share/wparchive/models
curl -L --fail -o ~/.local/share/wparchive/models/Qwen3-Embedding-0.6B-Q8_0.gguf \
  https://huggingface.co/Qwen/Qwen3-Embedding-0.6B-GGUF/resolve/main/Qwen3-Embedding-0.6B-Q8_0.gguf
```

Config:

```toml
[semantic]
enabled = true
model = "qwen3-embedding-0.6b"
model_path = "~/.local/share/wparchive/models/Qwen3-Embedding-0.6B-Q8_0.gguf"
llama_server = "/path/to/llama.cpp/build/bin/llama-server"
url = ""                 # doluysa harici /v1/embeddings sunucusu kullanılır
host = "127.0.0.1"
port = 8084
pooling = "last"
dimensions = 512         # Matryoshka kırpma (Qwen3: 32-1024)
max_chars = 1200
batch_size = 32
threads = 8
min_score = 0.65
```

İndeks (bir kez tam, sonra artımlı):

```bash
W="wparchive -c /home/omer/wparchive/wparchive/config.toml"
$W semantic-index            # yalnızca yeni/değişen mesajları gömer
$W semantic-index --rebuild  # model/boyut değişince baştan kur
$W semantic-index --json
```

Vektörler `semantic/embeddings.sqlite` dosyasında (ana DB'den ayrı,
yeniden üretilebilir, yedeklere dahil değil) tutulur; yalnızca metni veya
altyazısı olan mesajlar gömülür, silinen orijinaller de aranabilir. İndeks
imzası model, boyut, `max_chars` ve `pooling` değerlerini kapsar; ayrıca model
dosyasının yolu/boyutu/değişim zamanı saklanıp doğrulanır. Bunlardan biri
değişince arama net bir hata verir ve `--rebuild` gerekir. Yeni indeks 8192
baytlık sayfalarla oluşturulur; rebuild sırasında eski 4096 baytlık indeks de
otomatik olarak sıkıştırılır. Yeni canlı mesajların indekse girmesi için
`wparchive-semantic.timer` 15 dakikada bir artımlı `semantic-index --quiet`
çalıştırır; değişiklik yoksa embedding sunucusu başlatılmaz. Sunucu yerel
`llama-server` olduğundan `--threads` CPU kullanımını, istenirse llama.cpp
Vulkan derlemesi GPU'yu kullanır.

### Sağlık kontrolü (`doctor`)

`wparchive doctor [--json]` arşiv kökünü **tamamen salt-okunur** kontrol eder.
SQLite kontrolleri arşiv kökü dışındaki geçici bir kopya üzerinde `mode=ro` +
`PRAGMA query_only=ON` ile çalışır (temiz DB kopyalanır, canlı WAL için SQLite
backup API kullanılır); şema/migration/WAL/checkpoint yazmaz, arşiv kökünde
dosya oluşturmaz/değiştirmez/silmez. Kontroller: DB `quick_check` ve
`foreign_key_check`, tablo sayımları, FTS5 tutarlılığı (`messages_fts_docsize`
shadow tablosu ile), kayıtlı eksik medya dosyaları (legacy yol çözümlemesiyle),
sahipsiz medya dosyaları, disk/DB boyutu, en yeni yedek yaşı ve yedek sayısı,
oturum DB'si ve anlamsal indeks durumu (etkinse: kurulu mu, yapılandırma/model
dosyası uyumlu mu, arşivden 50+ mesaj geride mi). Kritik sorun varsa çıkış
kodu `1`, sağlıklıysa `0` döner; uyarılar (semantik dahil) çıkış kodunu
değiştirmez. Bir kontrol beklenmeyen bir ortam/izin hatasıyla
çalışamazsa fail-closed davranılarak kritik sayılır (asla sağlıklı raporlanmaz).
`--json` stdout'a tek JSON belgesi yazar; loglar stderr'e gider.

## MCP desteği

`wparchive mcp` Python MCP SDK v2 (`mcp.server.mcpserver.MCPServer`) ile
**salt-okunur** bir MCP sunucusu başlatır. Tüm araçlar `read_only_hint=true`,
`destructive_hint=false`, `open_world_hint=false` işaretlidir ve yalnızca
SELECT/okuma sorguları yapar.

Araçlar:

- `wparchive_search_messages` — FTS5 arama; sohbet türü, mesaj türü (skaler veya `["image","text"]` dizi), medya dosyası, gönderen, tarih, silinme filtreleri + sayfalama; kompakt sonuçlarda eşleşen pasaj (`snippet`)
- `wparchive_semantic_search` — yerel embedding ile anlamsal arama (aynı filtreler + `min_score` + `score`); `semantic-index` gerektirir
- `wparchive_hybrid_search` — FTS5 + semantik sonuçları RRF (k=60) ile birleştirir; semantik indeks yoksa FTS5'e düşer
- `wparchive_recent_messages` — en yeni mesajlar (sohbet/mesaj türü ve medya filtresiyle)
- `wparchive_list_chats` — sohbetler + id/jid/kind/mesaj sayısı
- `wparchive_get_chat_messages` — bir sohbetin mesaj sayfası (mesaj türü/medya filtresiyle)
- `wparchive_get_message` — tek mesaj + medya meta verisi + OCR metni/çıkarım durumu + `linked_chats`
- `wparchive_get_messages` — birden çok mesajı sıralı getirir (`chat_id`, `msg_ids`; eksikler `missing`)
- `wparchive_get_conversation_context` — bir mesajı öncesi/sonrasıyla kronolojik bağlam penceresi (hedef `is_target=true`, `before/after` 0–50 aralığına kırpılır, `exclude_kinds` ile reaksiyonlar dışarıda bırakılabilir)
- `wparchive_resolve_chat` — sohbet adı/jid/id'den bulanık arama (Türkçe karakter katlama; adsız sohbetlerde jid + son gönderen)
- `wparchive_digest` — "yeni ne var?" özeti: `since`/`since_message_id` imleci, `next_cursor`, sohbet/jid/ad filtresi, mesaj türleri, karakter bütçesi; reaksiyon ve gürültüyü atlar
- `wparchive_ask` — kural tabanlı, LLM'siz doğal dil arşiv sorusu; sohbet/tarih/tür/medya/görev ipuçlarını çözer, çıkarımsal cevap + kanıt alıntıları döndürür (`chat`, `kind`, `msg_kind`, `sender`, `max_evidence`, `include_deleted`)
- `wparchive_briefing` — günlük/haftalık şablonlu brifing (mesaj/sohbet/gönderen/medya/görev/uyarılar; isteğe bağlı `date`/`timezone`; yalnızca üretir, kaydetmez)
- `wparchive_person_profile` — bulanık gönderen araması + kesin istatistik/sohbetler/zaman çizelgesi (`query`, `limit`, `timezone`)
- `wparchive_chat_profile` — bulanık sohbet araması + istatistik/katılımcılar/zaman çizelgesi (`query`, `limit`, `timezone`)
- `wparchive_topic_timeline` — anahtar kelime/konu zaman çizelgesi, tüm sohbetler veya sohbet filtresiyle (`keywords`, `limit`, `timezone`, `chat`)
- `wparchive_get_media` — sha256 ile medya kaydı (dosya var mı bilgisi + `ocr_text`/durum/`linked_chats`)
- `wparchive_get_media_text` — medya OCR/PDF/transkript metnini doğrudan döndürür (durum: ok/empty/error/skipped/not_extracted)
- `wparchive_get_media_content` — görseli MCP `image` içeriği olarak döndürür (`max_px`, varsayılan 1200; raster görseller; PDF için `get_media_text`)
- `wparchive_search_media_text` — OCR/PDF/transkript **ve altyazı** metinlerinde arama; eşleşme kaynağı (`match_sources`), pasaj, dosya bilgisi ve `linked_chats`
- `wparchive_extraction_status` — OCR/transkripsiyon indeksi durumu
- `wparchive_list_senders` — gönderenler + mesaj sayıları
- `wparchive_list_tasks`, `wparchive_upcoming_tasks`, `wparchive_due_tasks`, `wparchive_task_stats` — görev/hatırlatma sorguları (salt-okunur; `source_chat_kind/jid/name` ile DM riski işaretlenir)
- `wparchive_stats` — mesaj/sohbet/silinen/medya/disk/çıkarım/görev istatistikleri

MCP mesaj çıktıları varsayılan olarak **kompakt** görünümdedir (`view="compact"`: kısa alanlar, 500 karakter metin/altyazı + `truncated`, arama pasajı); tüm alanlar için `view="full"` verin. Reaksiyon mesajları varsayılan olarak hariç tutulur (`include_reactions=true` ile eklenebilir). Araç hataları `{error, code, fix}` JSON'u ile yapılandırılmış `ToolError` olarak döner (SDK başına `Error executing tool ...: ` ekleyebilir).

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

HTTP uç noktası varsayılan olarak `127.0.0.1`'e bağlıdır. LAN'a açmak için
`[mcp] host = "0.0.0.0"` (veya sunucu IP'si) yapılmalı ve **`[api] token`**
(veya `WPARCHIVE_API_TOKEN`) tanımlanmalıdır; token yoksa loopback dışına
bağlanma reddedilir. İstemciler `Authorization: Bearer <token>` /
`X-API-Token: <token>` başlığı gönderir (Basic auth da kabul edilir). Örnek
uzak MCP istemcisi girdisi:

```json
{
  "mcpServers": {
    "wparchive": {
      "url": "http://192.168.1.115:8082/mcp",
      "headers": {"Authorization": "Bearer <token>"}
    }
  }
}
```

Token yalnızca güvenilir LAN'da ve tercihen firewall ile kaynak IP kısıtlaması
yapılarak kullanılmalı; portu internete açmayın (HTTPS yoktur). Web arayüzü de
aynı token'ı kullanır: tarayıcıda bir kez `http://MACBOOK:8081/?token=<token>`
açmak `HttpOnly; SameSite=Strict` çerez oluşturur ve token'ı URL'den temizler;
API istemcileri `Authorization: Bearer <token>` kullanır. MCP sunucusu
`wparchive service` katmanındaki gibi çalışırken otomatik yeniden başlamaz;
systemd altında çalıştırmak isterseniz ayrı bir servis birimi ekleyebilirsiniz.

## Salt-okunur garantisi

Kod WhatsApp'a **asla** yazmaz: mesaj gönderilmez, grup değiştirilmez, profil
güncellenmez. Kullanılan tek "giden" işlem canlı medya **indirme** (okuma)
isteğidir. `service.py`, `mcp_server.py`, `web.py`, `doctor.py` ve CLI okuma komutları
(SQLite tarafında) yalnızca SELECT/sorgu yapar; anlamsal arama ana DB'ye ve
indeks DB'sine yazmaz, yalnızca yerel embedding sunucusuna sorgu metnini
gönderir. Veritabanına/dosyaya yazan tek kod arşivleyicinin olay işleyicileri
ve bakım komutlarıdır (`init`, `backup`, `db-optimize`, `semantic-index`,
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
- `wparchive-semantic.timer` — **15 dakikada bir** artımlı anlamsal indeks
  güncellemesi (`wparchive semantic-index --quiet`)

Web arayüzü: <http://127.0.0.1:8081> — uç noktalar:
`GET /search?q=&chat=&sender=&from=&to=&deleted=0|1&mode=semantic&min_score=`,
`GET /chat/{id}?page=`, `GET /media/{sha256}` (yol yalnızca DB'den gelir;
sha hex64 doğrulanır → path traversal imkânsız), `GET /chats`, `GET /health`.
Arayüz varsayılan olarak auth'suz ve yalnızca `127.0.0.1`'e bağlıdır; LAN'a
açıldığında `[api] token` zorunludur (Bearer/Basic başlığı veya `?token=` ile
kurulan çerez).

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
`[api]` (LAN token'ı; `WPARCHIVE_API_TOKEN` ortam değişkeni geçersiz kılar),
`[semantic]` (model, llama-server, vektör boyutu, eşik), `[chats]`
(include/exclude). Kök ortam değişkeni `WPARSIV_ROOT` ile geçersiz
kılınabilir. Pacing değerleri çalışan süreçte ancak servis yeniden başlatılınca
etkinleşir.

## Testler

```bash
cd /home/omer/wparchive && .venv/bin/python -m pytest tests/ -q
```

381 test: şema/FTS + indeks planı, tekrar eleme (UNIQUE), revoke
(bulunan/bulunamayan/mezar taşı kurtarma), toplu transaction/rollback, geçiş
migration'ı, foto WebP+EXIF-GPS, video 720p (gerçek ffmpeg), ses Opus,
sticker/belge olduğu gibi, sıkıştırma işe yaramazsa orijinali saklama,
indirme limiti/pacing/zaman aşımı/kurtarma, history medya ön eleme ve
batch/revoke sıralaması, yedek katmanlı saklama + gzip, config geriye uyumluluk,
export Markdown + `[SİLİNDİ]` + `--all`, web uç noktaları + path-traversal,
CLI JSON/insan çıktısı, çoklu filtreler (mesaj türü/medya/sohbet/gönderen),
MCP araçları/işaretleri/salt-okunurluk (27 araç) + bağlam aracı, kompakt görünüm, reaksiyon filtresi, digest/imleç, medya içerik/metin araçları, ask/brifing/profil, medya semantik indeksi, video transkripsiyonu, yapılandırılmış hatalar, anlamsal indeks
(artımlı/rebuild/eski kayıt temizleme, sahte embedding motoru ile sıralama +
tüm filtreler + sayfalama, indeks yoksa/uyumsuzsa hata), CLI/MCP/web anlamsal
arama ve `doctor` kontrolleri (sağlıklı arşiv, eksik medya, eski yedek,
bozuk/okunamayan DB, kapatılmış arşivde yan dosya oluşturmama, salt-okunurluk,
anlamsal indeks durumu/uyarıları), anlamsal indeks imzası (pooling/model dosyası
değişimi), bozuk vektör/geçersiz vektör hataları, 8192 bayt sayfa boyutu, web
başına tek embedding motoru ve yanlış/doğrulanamayan sunucuyu reddetme.

## Bilinen sınırlar

- XMP içindeki GPS etiketleri temizlenmez (foto EXIF GPS temizlenir; video
  metadata tamamen atılır).
- Telefon ↔ LID jid eşlemesi yapılmaz; jid'ler geldiği biçimiyle saklanır.
- Mesaj **düzenlemeleri** arşivlenmez (orijinal korunur; `events`'e
  `message_edit` yazılır).
- Medya indirme yalnızca tek işte sıralanır (FFI güvenliği), sıkıştırma paralel.
- MCP HTTP/web LAN için `[api] token` bearer auth zorunludur; token yoksa loopback dışına bağlanmaz. Firewall ile 8081/8082 portlarını LAN'a kısıtlayın; HTTPS yoktur.
- `wparchive_get_media_content` yalnızca raster görselleri döndürür; PDF için `unsupported_media` hatası verir, `wparchive_get_media_text` kullanın.
- Semantik indekse mesaj metni/altyazı ve OCR/Whisper transkriptleri (chunk bazlı `media_embeddings`) gömülür; video sesleri de transkribe edilir.
- Anlamsal arama harici `llama-server` + GGUF model gerektirir (varsayılan
  Qwen3-Embedding-0.6B q8_0 ~610 MB); indeks dosyası `semantic/embeddings.sqlite`
  ana yedeğe dahil değildir ve `semantic-index` ile yeniden üretilebilir. OCR/transkript (`extract/text.sqlite`), görev (`tasks/tasks.sqlite`) ve brifing (`briefings/briefings.sqlite`) yan DB'leri de yedek dışındadır, yeniden üretilebilir. Zaman dilimi `timezone` ayarı (varsayılan `Europe/Istanbul`); gün filtreleri yerel gündür, MCP yanıtları UTC + `*_local` alanları içerir. `search --hybrid` / `search-media` / `tasks` komutları CLI'da kullanılabilir.
  OCR/Whisper çıkarımı olmayan medya için yalnızca mesaj metni/altyazı
  gömülür. Arama sırasında yalnızca filtrelenen adayların vektörleri
  okunur; filtre yoksa tüm indeks vektörleri belleğe alınır.
- Durum (status) mesajları `status@broadcast` olarak `kind='status'` ile
  arşivlenir.
