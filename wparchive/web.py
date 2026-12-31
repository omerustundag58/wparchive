"""Search web UI (FastAPI), bound to 127.0.0.1 by default.

HTML pages
- GET /                full UI: chat sidebar + search (q, chat, sender, from, to, deleted,
                       mode=semantic|hybrid) with pagination; no query -> recent messages
- GET /view/{chat_id}  chat bubble view (WhatsApp-like), ?page=

JSON API
- GET /search          q, chat, sender, from, to, deleted, mode (semantic|hybrid), min_score, page
- GET /chats           chat list
- GET /chat/{id}       chat page (JSON): ?page=&page_size=
- GET /ask             natural-language question (question, chat, sender, kind, msg_kind,
                       max_evidence, include_deleted) -> extractive answer + evidence
- GET /briefing        Turkish daily/weekly briefing (period, date, timezone)
- GET /profile/person  person profile + timeline (query, limit, timezone)
- GET /profile/chat    chat profile + timeline (query, limit, timezone)
- GET /profile/topic   chronological topic timeline (query, limit, timezone, chat)
- GET /media/{sha256}  serves an archived media file (path comes from the
                       database only; the sha must be hex64, so path
                       traversal is impossible)
- GET /health

Times: stored timestamps are UTC; the UI renders them in the archive's
configured local timezone (config `timezone`, default Europe/Istanbul) and
JSON responses carry both the UTC field and the matching *_local field.
"""

from __future__ import annotations

import html
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from .ask import ask as answer_question
from .auth import TokenAuthMiddleware, validate_api_binding
from .briefings import build_briefing
from .config import Config
from .normalize import mask_jid
from .profiles import chat_profile, person_profile, topic_timeline
from .semantic import SemanticUnavailable
from .service import ArchiveService, normalize_date_bound, to_local_iso
from .store import Store

log = logging.getLogger("wparchive.web")

SHA_RE = re.compile(r"^[0-9a-f]{64}$")
PAGE_SIZE = 50

# /media files are content-addressed by sha256 -> never change under a URL;
# dynamic endpoints must not be cached at all.
CACHE_HEADERS_MEDIA = {"Cache-Control": "public, max-age=3600, immutable"}
CACHE_HEADERS_NOSTORE = {"Cache-Control": "no-store"}


def _esc(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _date_range_from_to(
    date_from: str | None, date_to: str | None, tz=None,
) -> tuple[str | None, str | None]:
    """Normalize the UI 'from'/'to' bounds: date-only = local calendar day."""
    return (
        normalize_date_bound(date_from, tz, end=False),
        normalize_date_bound(date_to, tz, end=True),
    )


def _qs(**params) -> str:
    clean = {k: v for k, v in params.items() if v not in (None, "", 0)}
    return urlencode(clean)


def _fmt_when(ts: str | None, tz=None) -> str:
    if not ts:
        return "?"
    if tz is not None:
        ts = to_local_iso(ts, tz) or ts
    return (ts or "")[:19].replace("T", " ")


def _fmt_day(ts: str | None, tz=None) -> str:
    if not ts or len(ts) < 10:
        return "?"
    try:
        if tz is not None:
            ts = to_local_iso(ts, tz) or ts
        d = datetime.fromisoformat(ts[:19])
        return d.strftime("%d.%m.%Y %A")
    except ValueError:
        return ts[:10]


def _row_json(row, storage_root: Path, tz=None) -> dict:
    data = dict(row)
    sha = data.get("media_sha256")
    if sha:
        data["media_url"] = f"/media/{sha}"
    data.pop("media_path", None)
    data.pop("raw_json", None)
    if tz is not None:
        for field_name in ("sent_at", "received_at", "deleted_at"):
            if field_name in data:
                data[f"{field_name}_local"] = to_local_iso(data.get(field_name), tz)
    return data


def _is_from_me(row) -> bool:
    raw = row["raw_json"] if "raw_json" in row.keys() else None
    if not raw:
        return False
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return False
    return bool(data.get("from_me"))


def _sender_label(row) -> str:
    name = row["sender_name"] if "sender_name" in row.keys() else None
    jid = row["sender_jid"] if "sender_jid" in row.keys() else None
    return name or (mask_jid(jid) if jid else "?")


def _media_preview(row) -> str:
    sha = row["media_sha256"] if "media_sha256" in row.keys() else None
    mime = (row["media_mime"] if "media_mime" in row.keys() else None) or ""
    if not sha:
        return ""
    url = f"/media/{sha}"
    if mime.startswith("image/"):
        return f'<a href="{url}" target="_blank"><img class="prev" src="{url}" alt="medya" loading="lazy"></a>'
    if mime.startswith("video/"):
        return f'<video class="prev" src="{url}" controls preload="metadata"></video>'
    if mime.startswith("audio/"):
        return f'<audio src="{url}" controls preload="metadata"></audio>'
    return f'<a class="file" href="{url}" target="_blank">📎 dosya indir</a>'


CSS = """
*{box-sizing:border-box}
body{font-family:system-ui,-apple-system,sans-serif;margin:0;background:#0b141a;color:#e9edef}
a{color:#53bdeb;text-decoration:none} a:hover{text-decoration:underline}
.layout{display:flex;min-height:100vh}
.side{width:320px;max-width:38vw;background:#111b21;border-right:1px solid #222d34;display:flex;flex-direction:column;position:sticky;top:0;height:100vh}
.side-h{padding:14px 14px 10px;border-bottom:1px solid #222d34}
.side-h h1{font-size:1.05rem;margin:0;color:#00a884}
.side-h small{color:#8696a0}
.chats{overflow-y:auto;flex:1;padding:6px}
.chat{display:block;padding:9px 10px;border-radius:8px;margin:2px 0;color:inherit}
.chat:hover{background:#182229;text-decoration:none}
.chat.active{background:#202c33}
.chat-name{font-size:.92rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.chat-meta{font-size:.75rem;color:#8696a0;display:flex;justify-content:space-between;gap:8px}
.tabs{display:flex;gap:4px;flex-wrap:wrap;margin-bottom:8px}
.tab{padding:6px 10px;border-radius:18px;border:1px solid #2a3942;background:#182229;color:#8696a0;font-size:.82rem}
.tab:hover{color:#e9edef;text-decoration:none}
.tab.active{background:#00a884;border-color:#008069;color:#081c15;font-weight:700}
.main{flex:1;min-width:0}
.top{padding:12px 18px;background:#111b21;border-bottom:1px solid #222d34;position:sticky;top:0;z-index:5}
.top h2{font-size:1rem;margin:0 0 8px;color:#e9edef}
form.filters{display:flex;flex-wrap:wrap;gap:6px}
input,select,button{padding:7px 9px;border-radius:6px;border:1px solid #2a3942;background:#202c33;color:#e9edef;font-size:.9rem}
button{cursor:pointer;background:#00a884;border-color:#008069;color:#081c15;font-weight:700}
button:hover{background:#06cf9c}
select{max-width:170px}
.content{max-width:880px;margin:0 auto;padding:16px}
.count{color:#8696a0;font-size:.85rem;margin:6px 0 10px}
.msg{background:#202c33;border-radius:10px;padding:10px 12px;margin:8px 0;border:1px solid #2a3942}
.msg .meta{font-size:.8rem;color:#8696a0;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.msg .sender{color:#e9edef;font-weight:600}
.msg .chatlnk{color:#53bdeb}
.badge{border-radius:5px;padding:1px 7px;font-size:.72rem;font-weight:600}
.del{background:#5c1d24;color:#ffb3bc}
.kind{border:1px solid #2a3942;color:#8696a0}
.body{margin-top:6px;white-space:pre-wrap;word-break:break-word;line-height:1.35}
.cap{color:#a8b6c4;font-size:.9rem;margin-top:4px}
.prev{max-width:320px;max-height:260px;display:block;margin-top:8px;border-radius:8px}
.file{display:inline-block;margin-top:8px;padding:6px 10px;border:1px solid #2a3942;border-radius:8px}
.pager{display:flex;justify-content:space-between;align-items:center;margin:14px 0}
.pager a{padding:8px 14px;border:1px solid #2a3942;border-radius:8px;color:#e9edef}
.pager a:hover{background:#202c33;text-decoration:none}
.empty{color:#8696a0;text-align:center;margin:40px 0}
.hint{font-size:.8rem;color:#8696a0;margin-top:6px}
/* chat view */
.day{text-align:center;color:#8696a0;font-size:.8rem;margin:14px 0 6px}
.bubble-row{display:flex;margin:6px 0}
.bubble-row.mine{justify-content:flex-end}
.bubble{max-width:75%;background:#202c33;border-radius:10px;padding:8px 10px;border:1px solid #2a3942}
.bubble.mine{background:#005c4b;border-color:#0b6b52}
.bubble .meta{font-size:.72rem;color:#8696a0;display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-bottom:3px}
.bubble .sender{color:#00a884;font-weight:600}
.deleted-bubble{border-color:#5c1d24;background:#2a1d20}
.bubble.mine.deleted-bubble{background:#123230;border-color:#5c1d24}
@media (max-width:900px){.side{display:none}.layout{display:block}}
"""


_TAB_KINDS = [("", "Tümü", "💬"), ("group", "Gruplar", "👥"),
              ("dm", "Kişiler", "👤"), ("channel", "Kanallar", "📢")]

_MSG_KINDS = [
    ("", "tüm türler"),
    ("text", "💬 Mesaj"),
    ("audio", "🎤 Sesli mesaj"),
    ("document", "📄 Belge"),
    ("media", "🖼️ Medya (resim/video/sticker)"),
    ("image", "🖼️ Resim"),
    ("video", "🎬 Video"),
    ("sticker", "🩷 Sticker"),
    ("reaction", "👍 Tepki"),
    ("poll", "📊 Anket"),
    ("location", "📍 Konum"),
    ("contact", "👤 Kişi kartı"),
    ("other", "📦 Diğer"),
]
_MSG_KIND_PATTERN = "^(?:" + "|".join(v for v, _ in _MSG_KINDS if v) + ")?$"
_HAS_MEDIA_OPTS = [("", "medya: tümü"), ("yes", "medya dosyası var"), ("no", "medya dosyası yok")]


def _msg_kind_options(selected: str = "") -> str:
    return "".join(
        f'<option value="{v}"{" selected" if (selected or "") == v else ""}>{label}</option>'
        for v, label in _MSG_KINDS
    )


def _has_media_options(selected: str = "") -> str:
    return "".join(
        f'<option value="{v}"{" selected" if (selected or "") == v else ""}>{label}</option>'
        for v, label in _HAS_MEDIA_OPTS
    )

def _kind_label(kind: str) -> str:
    return {"group": "👥 Grup", "dm": "👤 Kişi", "channel": "📢 Kanal",
            "status": "📢 Durum", "other": "💬 Diğer"}.get(kind, kind or "?")


def _chat_sidebar(store: Store, active_chat: int | None = None,
                  tab: str = "", q: str = "", tz=None) -> str:
    chats = store.list_chats(kind=tab or None)
    parts = ['<div class="chats">']
    # Tabs: filter by kind
    parts.append('<div class="tabs">')
    for kind, label, icon in _TAB_KINDS:
        cls = "tab active" if (tab or "") == kind else "tab"
        parts.append(f'<a class="{cls}" href="/?tab={kind}">{icon} {label}</a>')
    parts.append('</div>')
    parts.append(
        f'<a class="chat{" active" if active_chat is None else ""}" href="/?tab={tab}">'
        '<div class="chat-name">🔎 Arama</div></a>'
    )
    if not chats:
        parts.append('<div class="empty" style="margin:20px 8px;font-size:.85rem">Bu sekmede sohbet yok.</div>')
    for c in chats:
        name = c["name"] or c["jid"]
        last = _fmt_when(c["last_at"], tz)
        n = c["n_messages"] or 0
        kind_icon = {"group": "👥", "dm": "👤", "status": "📢", "channel": "📢"}.get(c["kind"], "💬")
        active = " active" if active_chat == c["id"] else ""
        parts.append(
            f'<a class="chat{active}" href="/view/{c["id"]}">'
            f'<div class="chat-name">{kind_icon} {_esc(name)}</div>'
            f'<div class="chat-meta"><span>{n} mesaj</span><span>{_esc(last)}</span></div>'
            f'</a>'
        )
    parts.append('</div>')
    return "".join(parts)


def _page(title: str, content: str, active_chat: int | None, sidebar: str) -> HTMLResponse:
    html_doc = f"""<!doctype html>
<html lang="tr"><head><meta charset="utf-8">
<title>{_esc(title)} — wparchive</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>{CSS}</style></head><body>
<div class="layout">
 <aside class="side">
  <div class="side-h"><h1>wparchive</h1><small>WhatsApp arşivi · salt okunur</small></div>
  {sidebar}
 </aside>
 <main class="main">{content}</main>
</div></body></html>"""
    return HTMLResponse(html_doc)


def _filters_form(q: str, chat: str, sender: str, date_from: str, date_to: str,
                  deleted: str, chats, senders, tab: str = "",
                  msg_kind: str = "", has_media: str = "", mode: str = "") -> str:
    chat_opts = ['<option value="">tüm sohbetler</option>']
    for c in chats:
        sel = " selected" if str(c["id"]) == str(chat) else ""
        chat_opts.append(f'<option value="{c["id"]}"{sel}>{_esc(c["name"] or c["jid"])}</option>')
    sender_opts = ['<option value="">tüm gönderenler</option>']
    for s in senders:
        label = s["sender_name"] or mask_jid(s["sender_jid"])
        value = s["sender_jid"]
        sel = " selected" if value == sender else ""
        sender_opts.append(f'<option value="{_esc(value)}"{sel}>{_esc(label)} ({s["n_messages"]})</option>')
    opts = [("", "tümü"), ("0", "silinmemişler"), ("1", "sadece silinenler")]
    deleted_sel = "".join(
        f'<option value="{v}"{" selected" if (deleted or "") == v else ""}>{label}</option>'
        for v, label in opts
    )
    tab_opts = "".join(
        f'<option value="{k}"{" selected" if (tab or "") == k else ""}>{label}</option>'
        for k, label, _ in _TAB_KINDS
    )
    mode_sel = "".join(
        f'<option value="{v}"{" selected" if (mode or "") == v else ""}>{label}</option>'
        for v, label in (("", "tam metin"), ("semantic", "🧠 anlamsal"), ("hybrid", "🔀 hibrit"))
    )
    return f"""
<form class="filters" method="get" action="/">
 <input name="q" placeholder="ara..." value="{_esc(q)}" autofocus size="24">
 <select name="mode" title="arama yöntemi">{mode_sel}</select>
 <select name="tab" title="sohbet türü">{tab_opts}</select>
 <select name="msg_kind" title="mesaj türü">{_msg_kind_options(msg_kind)}</select>
 <select name="chat">{''.join(chat_opts)}</select>
 <select name="sender">{''.join(sender_opts)}</select>
 <select name="has_media" title="medya dosyası">{_has_media_options(has_media)}</select>
 <input name="from" type="date" value="{_esc(date_from)}" title="başlangıç">
 <input name="to" type="date" value="{_esc(date_to)}" title="bitiş">
 <select name="deleted">{deleted_sel}</select>
 <button type="submit">Ara</button>
</form>
<div class="hint">İpucu: mesaj türü, sohbet türü, gönderen/kişi, tarih, silinme ve arşivde medya dosyası olup olmadığına göre filtreleyin. 🧠 anlamsal modda kelime eşleşmesi değil anlam aranır; 🔀 hibrit mod tam metin ile anlamsal sıralamayı birleştirir. Tarihler yerel saat dilimindeki gün olarak yorumlanır.</div>
"""


def _result_item(row, score: float | None = None, tz=None,
                 badge: str = "benzerlik") -> str:
    sender = _sender_label(row)
    when = _fmt_when(row["sent_at"], tz)
    chat = row["chat_name"] or row["chat_jid"]
    body = row["text"] or ""
    caption = row["caption"] or ""
    if row["kind"] == "image" and (body or caption):
        body = body or caption
    elif not body and caption:
        body = caption
    deleted_tag = ""
    if row["is_deleted"]:
        deleted_tag = f'<span class="badge del">SİLİNDİ {_fmt_when(row["deleted_at"], tz)}</span>'
    media_html = _media_preview(row)
    cap_html = f'<div class="cap">{_esc(caption)}</div>' if caption and body != caption else ""
    return (
        f'<div class="msg">'
        f'<div class="meta"><span class="sender">{_esc(sender)}</span>'
        f'<a class="chatlnk" href="/view/{row["chat_id"]}">{_esc(chat)}</a>'
        f'<span>{_esc(when)}</span>'
        f'<span class="badge kind">{_esc(row["kind"])}</span>{deleted_tag}'
        + (f'<span class="badge kind">{_esc(badge)} {score:.2f}</span>' if score is not None else "")
        + f'</div>'
        f'<div class="body">{_esc(body)}</div>{cap_html}{media_html}</div>'
    )


def _pager(base: dict, page: int, pages: int) -> str:
    if pages <= 1:
        return ""
    prev_link = f'<a href="/?{_qs(**{**base, "page": page - 1})}">← Önceki</a>' if page > 1 else "<span></span>"
    next_link = f'<a href="/?{_qs(**{**base, "page": page + 1})}">Sonraki →</a>' if page < pages else "<span></span>"
    return f'<div class="pager">{prev_link}<span class="count">sayfa {page}/{pages}</span>{next_link}</div>'


def create_app(store: Store, cfg: Config) -> FastAPI:
    service = ArchiveService(store, cfg)

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            service.close()

    app = FastAPI(title="wparchive", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.archive_service = service
    if cfg.api.token:
        app.add_middleware(
            TokenAuthMiddleware, token=cfg.api.token, allow_query_cookie=True
        )

    @app.get("/", response_class=HTMLResponse)
    def ui(
        q: str = "",
        chat: str = "",
        sender: str = "",
        from_: str = Query("", alias="from"),
        to: str = Query("", alias="to"),
        deleted: str = Query("", pattern="^[01]?$"),
        tab: str = Query("", pattern="^(group|dm|channel|status|other)?$"),
        msg_kind: str = Query("", pattern=_MSG_KIND_PATTERN),
        has_media: str = Query("", pattern="^(yes|no)?$"),
        mode: str = Query("", pattern="^(semantic|hybrid)?$"),
        page: int = Query(1, ge=1),
    ):
        deleted_flag = {"1": True, "0": False, "": None}[deleted]
        has_media_flag = {"yes": True, "no": False, "": None}[has_media]
        tz = service.tz
        f, t = _date_range_from_to(from_ or None, to or None, tz)
        chats = store.list_chats()
        chats_tab = store.list_chats(kind=tab or None)
        senders = store.list_senders()
        has_filter = any([q, chat, sender, from_, to, deleted, tab, msg_kind,
                          has_media, mode])

        if has_filter and mode == "semantic":
            try:
                data = service.semantic_search(
                    q=q or "", chat=chat or None, sender=sender or None,
                    date_from=f, date_to=t, deleted=deleted_flag,
                    kind=tab or None, msg_kind=msg_kind or None,
                    has_media=has_media_flag, page=page, page_size=PAGE_SIZE,
                )
                total = data["total"]
                pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
                pager = _pager({"q": q, "chat": chat, "sender": sender, "from": from_,
                                "to": to, "deleted": deleted, "tab": tab,
                                "msg_kind": msg_kind, "has_media": has_media,
                                "mode": mode}, page, pages)
                items = "".join(
                    _result_item(r, r.get("score"), tz=tz) for r in data["results"]
                ) or '<div class="empty">Anlamsal olarak eşleşen mesaj yok.</div>'
                body = (f'<div class="count">🧠 {total} anlamsal sonuç · '
                        f'sayfa {page}/{pages} · {_esc(data["model"])}</div>'
                        + items + pager)
            except (SemanticUnavailable, ValueError) as exc:
                body = (f'<div class="empty">Anlamsal arama kullanılamıyor: '
                        f'{_esc(str(exc))}</div>')
        elif has_filter and mode == "hybrid":
            try:
                data = service.hybrid_search(
                    q=q or "", chat=chat or None, sender=sender or None,
                    date_from=f, date_to=t, deleted=deleted_flag,
                    kind=tab or None, msg_kind=msg_kind or None,
                    has_media=has_media_flag, page=page, page_size=PAGE_SIZE,
                )
                total = data["total"]
                pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
                pager = _pager({"q": q, "chat": chat, "sender": sender, "from": from_,
                                "to": to, "deleted": deleted, "tab": tab,
                                "msg_kind": msg_kind, "has_media": has_media,
                                "mode": mode}, page, pages)
                items = "".join(
                    _result_item(r, r.get("hybrid_score"), tz=tz, badge="hibrit")
                    for r in data["results"]
                ) or '<div class="empty">Sonuç yok.</div>'
                note = "" if data.get("semantic_available") else \
                    " · anlamsal indeks yok (tam metin)"
                body = (f'<div class="count">🔀 {total} hibrit sonuç · '
                        f'sayfa {page}/{pages} · {_esc(data["model"])}{note}</div>'
                        + items + pager)
            except (SemanticUnavailable, ValueError) as exc:
                body = (f'<div class="empty">Hibrit arama kullanılamıyor: '
                        f'{_esc(str(exc))}</div>')
        elif has_filter:
            rows = store.search(q=q or None, chat=chat or None, sender=sender or None,
                                date_from=f, date_to=t, deleted=deleted_flag,
                                kind=tab or None, msg_kind=msg_kind or None,
                                has_media=has_media_flag, page=page, page_size=PAGE_SIZE)
            total = store.search_count(q=q or None, chat=chat or None, sender=sender or None,
                                       date_from=f, date_to=t, deleted=deleted_flag,
                                       kind=tab or None, msg_kind=msg_kind or None,
                                       has_media=has_media_flag)
            pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
            pager = _pager({"q": q, "chat": chat, "sender": sender, "from": from_,
                            "to": to, "deleted": deleted, "tab": tab,
                            "msg_kind": msg_kind, "has_media": has_media}, page, pages)
            items = "".join(_result_item(r, tz=tz) for r in rows) or '<div class="empty">Sonuç yok.</div>'
            body = (f'<div class="count">{total} sonuç · sayfa {page}/{pages}</div>'
                    + items + pager)
        else:
            rows = store.recent(PAGE_SIZE, kind=tab or None)
            items = "".join(_result_item(r, tz=tz) for r in rows) or (
                '<div class="empty">Henüz mesaj arşivlenmedi.<br>'
                'WhatsApp’a bağlanıp mesajlar gelmeye başlayınca burada görünecek.</div>')
            tab_label = dict((k, lbl) for k, lbl, _ in _TAB_KINDS).get(tab, "Son mesajlar")
            body = (f'<div class="count">{_esc(tab_label)} — son mesajlar</div>' + items)

        content = (
            '<div class="top"><h2>🔎 Arama</h2>'
            + _filters_form(q, chat, sender, from_, to, deleted, chats_tab, senders, tab,
                            msg_kind, has_media, mode)
            + '</div><div class="content">' + body + '</div>'
        )
        active_chat = int(chat) if str(chat).isdigit() else None
        return _page("Arama", content, active_chat,
                     _chat_sidebar(store, active_chat, tab=tab, tz=tz))

    @app.get("/view/{chat_id}", response_class=HTMLResponse)
    def view_chat(
        chat_id: int,
        page: int = Query(1, ge=1),
        msg_kind: str = Query("", pattern=_MSG_KIND_PATTERN),
        has_media: str = Query("", pattern="^(yes|no)?$"),
    ):
        chat = store.get_chat(chat_id)
        if not chat:
            raise HTTPException(404, "chat not found")
        has_media_flag = {"yes": True, "no": False, "": None}[has_media]
        rows = store.chat_messages(
            chat_id, page, PAGE_SIZE, msg_kind=msg_kind or None,
            has_media=has_media_flag,
        )
        name = chat["name"] or chat["jid"]
        tz = service.tz
        bubbles: list[str] = []
        last_day = None
        for r in rows:
            local_ts = to_local_iso(r["sent_at"], tz) or r["sent_at"]
            day = (local_ts or "")[:10]
            if day != last_day:
                bubbles.append(f'<div class="day">{_esc(_fmt_day(r["sent_at"], tz))}</div>')
                last_day = day
            mine = _is_from_me(r)
            sender = "Sen" if mine else _sender_label(r)
            when = _fmt_when(r["sent_at"], tz)[11:16]
            deleted = bool(r["is_deleted"])
            cls = "bubble mine deleted-bubble" if (mine and deleted) else (
                "bubble deleted-bubble" if deleted else ("bubble mine" if mine else "bubble")
            )
            body = r["text"] or r["caption"] or ""
            caption_extra = ""
            if r["text"] and r["caption"] and r["text"] != r["caption"]:
                caption_extra = f'<div class="cap">{_esc(r["caption"])}</div>'
            del_tag = '<span class="badge del">SİLİNDİ</span>' if deleted else ""
            row_cls = "bubble-row mine" if mine else "bubble-row"
            bubbles.append(
                f'<div class="{row_cls}"><div class="{cls}">'
                f'<div class="meta"><span class="sender">{_esc(sender)}</span>'
                f'<span>{_esc(when)}</span>{del_tag}</div>'
                f'<div class="body">{_esc(body)}</div>{caption_extra}'
                f'{_media_preview(r)}'
                f'</div></div>'
            )
        next_qs = _qs(page=page + 1, msg_kind=msg_kind, has_media=has_media)
        more = (f'<div class="pager"><span></span>'
                f'<a href="/view/{chat_id}?{next_qs}">Daha eski mesajlar →</a></div>'
                if len(rows) == PAGE_SIZE else "")
        if page > 1:
            prev_qs = _qs(page=page - 1, msg_kind=msg_kind, has_media=has_media)
            newer = f'<a href="/view/{chat_id}?{prev_qs}">← Yeni mesajlar</a>'
            more = (f'<div class="pager">{newer}<a href="/view/{chat_id}?{next_qs}">Eski mesajlar →</a></div>'
                    if len(rows) == PAGE_SIZE else f'<div class="pager">{newer}<span></span></div>')
        view_form = (
            f'<form class="filters" method="get" action="/view/{chat_id}">'
            f'<select name="msg_kind" title="mesaj türü">{_msg_kind_options(msg_kind)}</select>'
            f'<select name="has_media" title="medya dosyası">{_has_media_options(has_media)}</select>'
            f'<button type="submit">Filtrele</button></form>'
        )
        body_html = (
            f'<div class="top"><h2>{"👥" if chat["kind"] == "group" else "👤"} {_esc(name)}</h2>'
            f'<div class="hint">{_esc(chat["jid"])}</div>{view_form}</div>'
            f'<div class="content">'
            + ("".join(bubbles) or '<div class="empty">Bu sohbette henüz mesaj yok.</div>')
            + more
            + '</div>'
        )
        return _page(name, body_html, chat_id,
                     _chat_sidebar(store, chat_id, tz=service.tz))

    @app.get("/search")
    def search(
        q: str = "",
        chat: str = "",
        sender: str = "",
        from_: str = Query("", alias="from"),
        to: str = Query("", alias="to"),
        deleted: int = Query(-1, ge=-1, le=1),
        kind: str = Query("", pattern="^(group|dm|channel|other|status)?$"),
        msg_kind: str = Query("", pattern=_MSG_KIND_PATTERN),
        has_media: int = Query(-1, ge=-1, le=1),
        mode: str = Query("", pattern="^(semantic|hybrid)?$"),
        min_score: float | None = Query(None),
        page: int = Query(1, ge=1),
        page_size: int = Query(50, ge=1, le=200),
    ):
        deleted_flag = None if deleted < 0 else bool(deleted)
        has_media_flag = None if has_media < 0 else bool(has_media)
        tz = service.tz
        f, t = _date_range_from_to(from_ or None, to or None, tz)
        if mode == "semantic":
            try:
                data = service.semantic_search(
                    q=q or "", chat=chat or None, sender=sender or None,
                    date_from=f, date_to=t, deleted=deleted_flag,
                    kind=kind or None, msg_kind=msg_kind or None,
                    has_media=has_media_flag, page=page, page_size=page_size,
                    min_score=min_score,
                )
            except (SemanticUnavailable, ValueError) as exc:
                raise HTTPException(400, str(exc)) from exc
            data["results"] = [
                _row_json(r, cfg.storage.root, tz) for r in data["results"]
            ]
            return JSONResponse(data, headers=CACHE_HEADERS_NOSTORE)
        if mode == "hybrid":
            try:
                data = service.hybrid_search(
                    q=q or "", chat=chat or None, sender=sender or None,
                    date_from=f, date_to=t, deleted=deleted_flag,
                    kind=kind or None, msg_kind=msg_kind or None,
                    has_media=has_media_flag, page=page, page_size=page_size,
                    min_score=min_score,
                )
            except (SemanticUnavailable, ValueError) as exc:
                raise HTTPException(400, str(exc)) from exc
            data["results"] = [
                _row_json(r, cfg.storage.root, tz) for r in data["results"]
            ]
            return JSONResponse(data, headers=CACHE_HEADERS_NOSTORE)
        rows = store.search(
            q=q or None, chat=chat or None, sender=sender or None,
            date_from=f, date_to=t, deleted=deleted_flag,
            kind=kind or None, msg_kind=msg_kind or None,
            has_media=has_media_flag, page=page, page_size=page_size,
        )
        total = store.search_count(
            q=q or None, chat=chat or None, sender=sender or None,
            date_from=f, date_to=t, deleted=deleted_flag,
            kind=kind or None, msg_kind=msg_kind or None,
            has_media=has_media_flag,
        )
        return JSONResponse(
            {"page": page, "count": len(rows), "total": total,
             "results": [_row_json(r, cfg.storage.root, tz) for r in rows]},
            headers=CACHE_HEADERS_NOSTORE,
        )

    @app.get("/chats")
    def chats(kind: str = Query("", pattern="^(group|dm|channel|other|status)?$")):
        return JSONResponse(
            {"chats": [dict(r) for r in store.list_chats(kind=kind or None)]}
        )

    @app.get("/ask")
    def ask_endpoint(
        question: str = Query("", description="Natural-language question (Turkish or English)."),
        chat: str = "",
        sender: str = "",
        kind: str = Query("", pattern="^(group|dm|channel|status|other)?$"),
        msg_kind: str = Query("", pattern=_MSG_KIND_PATTERN),
        max_evidence: int = Query(8, ge=1, le=20),
        include_deleted: bool = False,
    ):
        if not question.strip():
            raise HTTPException(400, "question must not be empty")
        try:
            data = answer_question(
                service, question, chat=chat or None, kind=kind or None,
                msg_kind=msg_kind or None, sender=sender or None,
                max_evidence=max_evidence, include_deleted=include_deleted,
            )
        except (LookupError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(data, headers=CACHE_HEADERS_NOSTORE)

    @app.get("/briefing")
    def briefing_endpoint(
        period: str = Query("daily", description="'daily' or 'weekly'."),
        date: str = Query("", description="Anchor date YYYY-MM-DD (default today)."),
        timezone: str = Query("", description="IANA timezone override."),
    ):
        try:
            data = build_briefing(
                service, period, date=date or None, timezone=timezone or None,
            )
        except (LookupError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(data, headers=CACHE_HEADERS_NOSTORE)

    @app.get("/profile/person")
    def profile_person(
        query: str = Query("", description="Person name (full or part) or jid."),
        limit: int = Query(50, ge=1, le=200),
        timezone: str = Query("", description="IANA timezone override."),
    ):
        if not query.strip():
            raise HTTPException(400, "sender query must not be empty")
        try:
            data = person_profile(
                service, query, limit=limit, timezone=timezone or None,
            )
        except (LookupError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(data, headers=CACHE_HEADERS_NOSTORE)

    @app.get("/profile/chat")
    def profile_chat(
        query: str = Query("", description="Chat name, jid or numeric id."),
        limit: int = Query(50, ge=1, le=200),
        timezone: str = Query("", description="IANA timezone override."),
    ):
        if not query.strip():
            raise HTTPException(400, "chat query must not be empty")
        try:
            data = chat_profile(
                service, query, limit=limit, timezone=timezone or None,
            )
        except (LookupError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(data, headers=CACHE_HEADERS_NOSTORE)

    @app.get("/profile/topic")
    def profile_topic(
        query: str = Query("", description="Topic words (AND-combined)."),
        limit: int = Query(50, ge=1, le=200),
        timezone: str = Query("", description="IANA timezone override."),
        chat: str = Query("", description="Optional chat id or exact jid."),
    ):
        if not query.strip():
            raise HTTPException(400, "topic keywords must not be empty")
        try:
            data = topic_timeline(
                service, query, limit=limit, timezone=timezone or None,
                chat=chat or None,
            )
        except (LookupError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(data, headers=CACHE_HEADERS_NOSTORE)

    @app.get("/chat/{chat_id}")
    def chat_page(
        chat_id: int,
        page: int = Query(1, ge=1),
        page_size: int = Query(50, ge=1, le=200),
        msg_kind: str = Query("", pattern=_MSG_KIND_PATTERN),
        has_media: int = Query(-1, ge=-1, le=1),
    ):
        chat = store.get_chat(chat_id)
        if not chat:
            raise HTTPException(404, "chat not found")
        has_media_flag = None if has_media < 0 else bool(has_media)
        rows = store.chat_messages(
            chat_id, page, page_size, msg_kind=msg_kind or None,
            has_media=has_media_flag,
        )
        return JSONResponse(
            {"chat": dict(chat), "page": page,
             "messages": [_row_json(r, cfg.storage.root, service.tz) for r in rows]}
        )

    @app.get("/media/{sha256}")
    def media(sha256: str):
        if not SHA_RE.match(sha256):
            raise HTTPException(404, "invalid sha256")
        rec = store.get_media(sha256)
        if not rec:
            raise HTTPException(404, "media not found")
        path = cfg.storage.resolve_media_path(rec["path"])
        if not path.is_file():
            raise HTTPException(404, "media file missing")
        return FileResponse(path, media_type=rec["mime"] or "application/octet-stream",
                            headers=CACHE_HEADERS_MEDIA)

    @app.get("/health")
    def health():
        return JSONResponse(
            {"status": "ok", "messages": store.count_messages(),
             "time": datetime.now(UTC).isoformat(timespec="seconds")},
            headers=CACHE_HEADERS_NOSTORE,
        )

    return app


def run_web(cfg: Config, store: Store) -> None:
    import uvicorn

    validate_api_binding(cfg.web.host, cfg.api.token, "web UI")
    app = create_app(store, cfg)
    log.info("web ui starting on http://%s:%s", cfg.web.host, cfg.web.port)
    uvicorn.run(app, host=cfg.web.host, port=cfg.web.port, log_level="warning")
