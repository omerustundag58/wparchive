"""Deterministic, LLM-free natural-language question answering.

:func:`ask` answers a Turkish/English natural-language question over the
read-only archive with plain rules — no local LLM, no network calls. It

1. parses the question deterministically: relative/absolute date expressions
   (``bugün``, ``dün``, ``bu hafta``, ``geçen ay``, ``3 gün önce``,
   ``2026-12-14``, ``14 Aralık 2026`` ...), topic keywords (stopword and
   question-word removal), the question type (who/what/when/which ...),
   media/document hints (``fotoğraf``, ``video``, ``ses``, ``belge`` ...),
   OCR/transcript hints (``ne yazıyor`` ...) and task hints (``görev``,
   ``hatırlatma`` ...);
2. picks the right read-only :class:`~wparchive.service.ArchiveService`
   query — tasks, media text (OCR/transcript/caption), hybrid search or a
   plain date-window listing — and falls back across methods when one yields
   nothing (no semantic index, empty date window, empty kind filter, empty
   task list ...);
3. returns a JSON-friendly dict with the parsed ``interpretation`` (local
   date bounds plus their UTC instants in the archive timezone), the
   retrieval ``mode``/``methods``/``notes``, a short extractive ``answer``
   built ONLY from the returned evidence, and ranked ``evidence`` citations
   (messages, media or tasks) capped at ``max_evidence``.

The answer never invents facts: it restates/quotes what the queries returned
and degrades to "top matching evidence" phrasing. Read-only like every
service query: no DB writes, no semantic index creation, no media decoding.

Known deterministic-parsing limits (by design, documented for callers):
- chat names are matched as folded substrings, so agglutinated forms such as
  ``grubunda`` do NOT match a chat named ``Grup`` — pass ``chat=`` for those;
- month names must appear verbatim (``14 aralık``), suffixes like
  ``aralıkta`` are treated as ordinary keywords;
- a month/day without a year resolves to the most recent past occurrence.
"""

from __future__ import annotations

import re
from calendar import monthrange
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from .semantic import SemanticUnavailable
from .service import (
    ArchiveValueError,
    local_day_bounds,
    to_local_iso,
    turkish_fold,
    validate_msg_kinds,
)

DEFAULT_MAX_EVIDENCE = 8
MAX_EVIDENCE_CAP = 20
# Citation text fallback length when the query row carries no snippet.
CITATION_TEXT_CHARS = 300

_TOKEN_RE = re.compile(r"[\w']+", re.UNICODE)
# Raw numeric/ISO date candidates scanned straight from the text (the word
# tokenizer splits at '.', '-' and '/', so dates must be found separately).
_RAW_DATE_SPANS = (
    re.compile(r"(?<![\d.\-/])(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})(?![\d.\-/])"),
    re.compile(r"(?<![\d.\-/])(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{4})(?![\d.\-/])"),
    re.compile(r"(?<![\d.\-/])(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{2})(?![\d.\-/])"),
    re.compile(r"(?<![\d.\-/])(\d{1,2})[.\-/](\d{1,2})(?![\d.\-/])"),
)
_DAY_TOKEN_RE = re.compile(r"^(\d{1,2})(?:['’][\w]*)?$")

_MONTHS = {
    # folded keys (turkish_fold only remaps I/İ/ı)
    "ocak": 1, "şubat": 2, "subat": 2, "mart": 3, "nisan": 4, "mayıs": 5,
    "mayis": 5, "haziran": 6, "temmuz": 7, "ağustos": 8, "agustos": 8,
    "eylül": 9, "eylul": 9, "ekim": 10, "kasım": 11, "kasim": 11,
    "aralık": 12, "aralik": 12,
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5,
    "june": 6, "july": 7, "august": 8, "september": 9, "october": 10,
    "november": 11, "december": 12,
}

# Folded stopwords: question words, function words, particles and common
# "search command" verbs that carry no topical meaning for retrieval.
_STOPWORDS = frozenset("""
ve veya ile için ama fakat daha çok az bir bu şu o ben sen biz siz onlar
de da ki mi mı mu mü nerede nereye nasıl nasil neden niçin nicin kaç kac
hangi hangisi var yok vardır yoktur değil acaba lütfen bana sana bize size
bende sende hakkında dair karşı gibi kadar sonra önce şimdi simdi en diye
yani zaten hem ya hepsi hepsini hepsinin tümü tumu tüm tum yoksa ise sadece
bile birlikte neler neyi neyse ne nedir kim kimdir zaman geçti geçen geçmiş
grupu grubun grubum grubumuz sohbetim sohbetimiz mesajım mesajlarım bul bak göster getir arat
ara listele çıkar ver söyle oldum oldu olur olmuş gerçekleşti konuşuldu
yazıldı atıldı gönderildi geldi
today tomorrow yesterday now new old
the a an of in on at to for and or is are was were am be been being do does
did done doing has have had having i you he she it we they me my your his
her its our their this that these those there here what which who whom
whose when where why how many much any some all both each every no not nor
so than too very can will just should would could shall may might must show
find tell say says said get got give given about with from into over under
please
""".split())

# Token prefixes that mark a "chat/topic framing" word rather than a topic
# (grubunda, sohbetinde, chats ...); they are dropped from keywords.
_CHATWORD_STEMS = ("grup", "grub", "sohbet", "chat", "mesaj")

# Media-word stems -> message-kind filter (MESSAGE_KIND_FILTERS vocabulary).
_MEDIA_STEMS: tuple[tuple[str, str], ...] = (
    ("fotoğraf", "image"), ("fotograf", "image"), ("foto", "image"),
    ("resim", "image"), ("screenshot", "image"), ("image", "image"),
    ("photo", "image"), ("picture", "image"), ("pic", "image"),
    ("video", "video"),
    ("ses", "audio"), ("voice", "audio"), ("audio", "audio"),
    ("kayıt", "audio"), ("kayit", "audio"),
    ("sticker", "sticker"), ("çıkartma", "sticker"),
    ("medya", "media"), ("media", "media"),
    ("belge", "document"), ("pdf", "document"), ("doküman", "document"),
    ("document", "document"), ("dosya", "document"),
)

# OCR/transcript-intent stems ("ne yazıyor", "ne diyor", "okumuyor" ...).
_OCR_TOKEN_STEMS = ("yaz", "okum", "diyor", "deniyor", "anlat", "transcript")
_OCR_PHRASES = (
    "ne yazıyor", "ne yazmis", "ne yazmış", "ne diyor", "ne deniyor",
    "içinde ne", "what does it say", "what is written", "what's written",
    "transkript", "transcript", "okuyabilir", "okutur",
)

# Task-intent stems ("görevlerim", "hatırlatma", "yapılacaklar", ...).
_TASK_STEMS = ("görev", "hatırlat", "todo", "task", "remind", "ajanda",
               "yapılacak")
_TASK_STATUS_ALL = frozenset({"tümü", "tumu", "hepsi", "hepsini", "all"})
_TASK_STATUS_DONE = frozenset({
    "done", "bitti", "biten", "tamamlanan", "tamamlanmış", "tamamlanmis",
    "bitmiş", "bitmis",
})

# Question-type word sets (folded); used to label the question.
_QUESTION_WORDS: dict[str, frozenset[str]] = {
    "who": frozenset({"kim", "kimdir", "who", "whom"}),
    "when": frozenset({"zaman", "when"}),
    "where": frozenset({"nerede", "nereye", "where"}),
    "why": frozenset({"neden", "niçin", "nicin", "why"}),
    "how": frozenset({"nasıl", "nasil", "how"}),
    "count": frozenset({"kaç", "kac"}),
    "which": frozenset({"hangi", "hangisi", "which"}),
    "what": frozenset({"ne", "nedir", "what"}),
}


# ---------------------------------------------------------------------------
# Date expressions
# ---------------------------------------------------------------------------

def _shift_months(d: date, n: int) -> date:
    idx = d.month - 1 + n
    year, month = d.year + idx // 12, idx % 12 + 1
    last_day = monthrange(year, month)[1]
    return d.replace(year=year, month=month, day=min(d.day, last_day))


def _week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _r_today(t: date) -> tuple[date, date]:
    return t, t


def _r_yesterday(t: date) -> tuple[date, date]:
    d = t - timedelta(days=1)
    return d, d


def _r_tomorrow(t: date) -> tuple[date, date]:
    d = t + timedelta(days=1)
    return d, d


def _r_day_before(t: date) -> tuple[date, date]:
    d = t - timedelta(days=2)
    return d, d


def _r_this_week(t: date) -> tuple[date, date]:
    m = _week_start(t)
    return m, m + timedelta(days=6)


def _r_last_week(t: date) -> tuple[date, date]:
    m = _week_start(t) - timedelta(days=7)
    return m, m + timedelta(days=6)


def _r_next_week(t: date) -> tuple[date, date]:
    m = _week_start(t) + timedelta(days=7)
    return m, m + timedelta(days=6)


def _r_this_month(t: date) -> tuple[date, date]:
    a = t.replace(day=1)
    return a, _shift_months(a, 1) - timedelta(days=1)


def _r_last_month(t: date) -> tuple[date, date]:
    a = _shift_months(t.replace(day=1), -1)
    return a, _shift_months(a, 1) - timedelta(days=1)


def _r_next_month(t: date) -> tuple[date, date]:
    a = _shift_months(t.replace(day=1), 1)
    return a, _shift_months(a, 1) - timedelta(days=1)


# Folded token pair -> (label, range function). First match in token order
# wins over later expressions.
_REL_RANGES = {
    ("bu", "hafta"): ("bu hafta", _r_this_week),
    ("geçen", "hafta"): ("geçen hafta", _r_last_week),
    ("gelecek", "hafta"): ("gelecek hafta", _r_next_week),
    ("önümüzdeki", "hafta"): ("önümüzdeki hafta", _r_next_week),
    ("bu", "ay"): ("bu ay", _r_this_month),
    ("geçen", "ay"): ("geçen ay", _r_last_month),
    ("gelecek", "ay"): ("gelecek ay", _r_next_month),
    ("önümüzdeki", "ay"): ("önümüzdeki ay", _r_next_month),
    ("evvelsi", "gün"): ("evvelsi gün", _r_day_before),
    ("last", "week"): ("last week", _r_last_week),
    ("this", "week"): ("this week", _r_this_week),
    ("next", "week"): ("next week", _r_next_week),
    ("last", "month"): ("last month", _r_last_month),
    ("this", "month"): ("this month", _r_this_month),
    ("next", "month"): ("next month", _r_next_month),
}

_UNIGRAM_RELATIVES = (
    ("bugün", _r_today), ("dün", _r_yesterday), ("yarın", _r_tomorrow),
    ("today", _r_today), ("yesterday", _r_yesterday),
    ("tomorrow", _r_tomorrow),
)

_UNIT_DAYS = {"gün": 1, "gun": 1, "day": 1, "days": 1,
              "hafta": 7, "week": 7, "weeks": 7}
_UNIT_MONTHS = frozenset({"ay", "month", "months"})
_UNIT_YEARS = frozenset({"yıl", "yil", "year", "years"})
_UNIT_PAST = frozenset({"önce", "once", "evvel", "ago", "önceki"})
_UNIT_FUTURE = frozenset({"sonra", "sonrası", "later"})


def _safe_year_shift(t: date, years: int) -> date:
    try:
        return t.replace(year=t.year + years)
    except ValueError:  # Feb 29 -> non-leap target year
        return t.replace(year=t.year + years, day=28)


def _match_date_at(
    tokens: list[str], folded: list[str], i: int, today: date,
) -> tuple[int, str, date, date] | None:
    """Match one date expression starting at token ``i``.

    Returns ``(end_index, label, date_from, date_to)`` or ``None``. Only
    deterministic patterns are recognized; anything else stays a keyword.
    """
    n = len(tokens)
    f0 = folded[i]
    f1 = folded[i + 1] if i + 1 < n else ""
    f2 = folded[i + 2] if i + 2 < n else ""

    pair = (f0, f1)
    if pair in _REL_RANGES:
        label, fn = _REL_RANGES[pair]
        a, b = fn(today)
        return i + 2, " ".join(tokens[i:i + 2]), a, b

    for stem, fn in _UNIGRAM_RELATIVES:
        if f0 == stem or f0.startswith(stem):
            a, b = fn(today)
            return i + 1, tokens[i], a, b

    # "<n> <unit> <önce|ago|sonra|later>": "3 gün önce", "2 hafta sonra",
    # "5 days ago", "3 months ago".
    if f0.isdigit() and f2 and (
        f1 in _UNIT_DAYS or f1 in _UNIT_MONTHS or f1 in _UNIT_YEARS
    ):
        count = int(f0)
        past, future = f2 in _UNIT_PAST, f2 in _UNIT_FUTURE
        if count > 0 and (past or future):
            sign = -1 if past else 1
            if f1 in _UNIT_DAYS:
                d = today + timedelta(days=sign * count * _UNIT_DAYS[f1])
                unit_word = "gün" if f1 in ("gün", "gun", "day", "days") else (
                    "hafta"
                )
            elif f1 in _UNIT_MONTHS:
                d = _shift_months(today, sign * count)
                unit_word = "ay"
            else:
                d = _safe_year_shift(today, sign * count)
                unit_word = "yıl"
            label = f"{count} {unit_word} {'önce' if past else 'sonra'}"
            return i + 3, label, d, d

    # "<day> <month name> [year]": "14 aralık 2026". Month names must match
    # verbatim (suffixes like "aralıkta" stay ordinary keywords). Numeric and
    # ISO dates are handled separately via raw-text spans (see _parse_question)
    # because the word tokenizer splits at '.', '-' and '/'.
    dm = _DAY_TOKEN_RE.match(tokens[i])
    if dm and f1:
        month = _MONTHS.get(f1)
        if month is not None:
            day = int(dm.group(1))
            if 1 <= day <= 31:
                end, year = i + 2, None
                if f2.isdigit() and len(f2) == 4:
                    year, end = int(f2), i + 3
                if year is None:
                    year = today.year
                try:
                    d = date(year, month, day)
                except ValueError:
                    return None
                if year == today.year and d > today:
                    d = d.replace(year=d.year - 1)
                return end, " ".join(tokens[i:end]), d, d
    return None


def _parse_raw_date(raw: str, today: date) -> date | None:
    """Parse one numeric/ISO date span ('2026-12-14', '14.12.2026',
    '14.12.26', '14.12'). Without a year, the most recent past occurrence
    in the current calendar year is used (archive questions look back)."""
    parts = [p for p in re.split(r"[.\-/]", raw) if p]
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    try:
        if len(nums) == 3 and len(parts[0]) == 4:  # YYYY-MM-DD
            return date(nums[0], nums[1], nums[2])
        if len(nums) == 3 and len(parts[2]) == 4:  # DD.MM.YYYY
            return date(nums[2], nums[1], nums[0])
        if len(nums) == 3:                         # DD.MM.YY
            return date(2000 + nums[2], nums[1], nums[0])
        if len(nums) == 2:                         # DD.MM (yearless)
            d = date(today.year, nums[1], nums[0])
            if d > today:
                d = d.replace(year=d.year - 1)
            return d
    except ValueError:
        return None
    return None


def _raw_date_spans(text: str) -> list[tuple[int, int, str]]:
    """Maximal non-overlapping numeric date spans, longest match first."""
    candidates: list[tuple[int, int, str]] = []
    for pattern in _RAW_DATE_SPANS:
        for m in pattern.finditer(text):
            candidates.append((m.start(), m.end(), m.group(0)))
    candidates.sort(key=lambda c: (-(c[1] - c[0]), c[0]))
    kept: list[tuple[int, int, str]] = []
    for start, end, raw in candidates:
        if any(start < k_end and end > k_start for k_start, k_end, _ in kept):
            continue
        kept.append((start, end, raw))
    kept.sort(key=lambda c: c[0])
    return kept


# ---------------------------------------------------------------------------
# Question parsing
# ---------------------------------------------------------------------------

@dataclass
class _Parsed:
    tokens: list[str] = field(default_factory=list)
    drop: set[int] = field(default_factory=set)
    question_type: str = "general"
    date_label: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    msg_kinds: list[str] = field(default_factory=list)
    media_hint: bool = False
    ocr_hint: bool = False
    task_hint: bool = False
    task_status: str | None = "pending"
    notes: list[str] = field(default_factory=list)


def _parse_question(text: str, today: date) -> _Parsed:
    tokens: list[str] = []
    spans: list[tuple[int, int]] = []
    for m in _TOKEN_RE.finditer(text):
        tok = m.group(0).strip("'’")
        if tok:
            tokens.append(tok)
            spans.append((m.start(), m.end()))
    folded = [turkish_fold(t) for t in tokens]
    fq = turkish_fold(text)
    parsed = _Parsed(tokens=tokens)

    # -- date expressions: numeric/ISO spans from the raw text plus
    # token-stream expressions (relative words, "14 aralık 2026"). The first
    # one in character order wins; later ones are noted.
    exprs: list[tuple[int, list[int], str, date, date]] = []
    for start, end, raw in _raw_date_spans(text):
        d = _parse_raw_date(raw, today)
        if d is None:
            continue
        idxs = [
            i for i, (ts, te) in enumerate(spans) if ts < end and te > start
        ]
        if idxs:
            exprs.append((start, idxs, raw, d, d))

    consumed_by_span = {i for _p, idxs, *_ in exprs for i in idxs}
    i = 0
    while i < len(tokens):
        if i in consumed_by_span:
            i += 1
            continue
        hit = _match_date_at(tokens, folded, i, today)
        if hit is None:
            i += 1
            continue
        end, label, d_from, d_to = hit
        exprs.append((spans[i][0], list(range(i, end)), label, d_from, d_to))
        i = end

    exprs.sort(key=lambda item: item[0])
    for pos, _idxs, label, _df, _dt in exprs[1:]:
        parsed.notes.append(
            f"multiple date expressions found; using {exprs[0][2]!r} and "
            f"ignoring {label!r}"
        )
    if exprs:
        _pos, idxs, label, d_from, d_to = exprs[0]
        parsed.date_label = label
        parsed.date_from = d_from.isoformat()
        parsed.date_to = d_to.isoformat()
        parsed.drop.update(idxs)

    # -- media words -> kind filters
    for idx, f in enumerate(folded):
        for stem, msg_kind in _MEDIA_STEMS:
            if f.startswith(stem):
                parsed.media_hint = True
                if msg_kind not in parsed.msg_kinds:
                    parsed.msg_kinds.append(msg_kind)
                parsed.drop.add(idx)
                break

    # -- OCR/transcript intent
    for idx, f in enumerate(folded):
        if any(f.startswith(s) for s in _OCR_TOKEN_STEMS):
            parsed.ocr_hint = True
            parsed.drop.add(idx)
    if any(phrase in fq for phrase in _OCR_PHRASES):
        parsed.ocr_hint = True

    # -- task intent + status selection
    for idx, f in enumerate(folded):
        if any(f.startswith(s) for s in _TASK_STEMS):
            parsed.task_hint = True
            parsed.drop.add(idx)
        if f in _TASK_STATUS_ALL:
            parsed.task_status = None
            parsed.drop.add(idx)
        elif f in _TASK_STATUS_DONE:
            parsed.task_status = "done"
            parsed.drop.add(idx)

    # -- question type (first bucket wins, in specificity order)
    if parsed.task_hint:
        parsed.question_type = "task"
    elif parsed.media_hint:
        parsed.question_type = "media"
    elif any(folded[j] == "many" and j > 0 and folded[j - 1] == "how"
             for j in range(1, len(folded))):
        parsed.question_type = "count"
    elif any(folded[j] == "zaman" and j > 0 and folded[j - 1] == "ne"
             for j in range(1, len(folded))):
        parsed.question_type = "when"
    else:
        for qtype in ("count", "when", "who", "where", "which", "why",
                      "how", "what"):
            if any(f in _QUESTION_WORDS[qtype] for f in folded):
                parsed.question_type = qtype
                break
    return parsed


def _extract_keywords(parsed: _Parsed) -> list[str]:
    """Topic keywords: tokens left after dropping date/task/media/OCR words
    and stopwords (order preserved, original spelling kept)."""
    keywords: list[str] = []
    for idx, tok in enumerate(parsed.tokens):
        if idx in parsed.drop:
            continue
        f = turkish_fold(tok)
        if f in _STOPWORDS or len(f) < 2:
            continue
        if any(f.startswith(s) for s in _CHATWORD_STEMS):
            parsed.drop.add(idx)
            continue
        keywords.append(tok)
    return keywords


def parse_question(
    question: str, *, now: datetime | None = None, tz=None,
) -> dict:
    """Pure parse of a question into its interpretation (no store access).

    ``now`` anchors relative dates (default: real UTC now); ``tz`` is the
    zone used to compute "today" (default: UTC). The returned dict matches
    ``ask(...)['interpretation']`` minus the chat resolution.
    """
    text = str(question or "").strip()
    if not text:
        raise ArchiveValueError(
            "question must not be empty",
            code="empty_question",
            fix="ask a natural-language question, e.g. 'dün kedi fotoğrafı "
                "var mı' or 'what did we decide this week'",
        )
    now_dt = _as_utc(now)
    today = now_dt.astimezone(tz).date() if tz is not None else now_dt.date()
    parsed = _parse_question(text, today)
    return {
        "question_type": parsed.question_type,
        "keywords": _extract_keywords(parsed),
        "date": (
            {"label": parsed.date_label,
             "from": parsed.date_from, "to": parsed.date_to}
            if parsed.date_label else None
        ),
        "msg_kind": list(parsed.msg_kinds) or None,
        "media_hint": parsed.media_hint,
        "ocr_hint": parsed.ocr_hint,
        "task_hint": parsed.task_hint,
        "task_status": parsed.task_status,
        "notes": list(parsed.notes),
    }


def _as_utc(value: datetime | None) -> datetime:
    dt = value or datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


# ---------------------------------------------------------------------------
# Chat detection + citations
# ---------------------------------------------------------------------------

def _detect_chat(service, question: str) -> dict | None:
    """Longest archived chat name appearing (folded) in the question."""
    try:
        chats = service.list_chats().get("chats") or []
    except Exception:  # noqa: BLE001 - listing must never break ask()
        return None
    fq = turkish_fold(question)
    best: dict | None = None
    best_len = 0
    for chat_row in chats:
        name = str(chat_row.get("name") or "").strip()
        fname = turkish_fold(name)
        if len(fname) < 3 or fname not in fq:
            continue
        if len(fname) > best_len:
            best, best_len = dict(chat_row), len(fname)
    return best


def _truncate(text: str | None, width: int = CITATION_TEXT_CHARS) -> str:
    body = " ".join(str(text or "").split())
    if len(body) <= width:
        return body
    return body[: width - 1].rstrip() + "…"


def _message_citation(row: dict, source: str) -> dict:
    score = row.get("hybrid_score")
    if score is None:
        score = row.get("semantic_score")
    if score is None:
        score = row.get("score")
    return {
        "type": "message",
        "chat_id": int(row["chat_id"]) if row.get("chat_id") is not None
        else None,
        "msg_id": str(row.get("msg_id") or ""),
        "chat_name": row.get("chat_name"),
        "chat_kind": row.get("chat_kind"),
        "sender_name": row.get("sender_name"),
        "sender_jid": row.get("sender_jid"),
        "sent_at": row.get("sent_at"),
        "sent_at_local": row.get("sent_at_local"),
        "kind": row.get("kind"),
        "text": row.get("snippet") or _truncate(
            row.get("text") or row.get("caption")
        ),
        "caption": row.get("caption"),
        "media_sha256": row.get("media_sha256"),
        "score": score,
        "source": source,
    }


def _media_citation(result: dict) -> dict:
    messages = result.get("messages") or []
    msg = messages[0] if messages else {}
    return {
        "type": "media",
        "sha256": result.get("sha256"),
        "mime": result.get("mime"),
        "kind": result.get("kind"),
        "caption": result.get("caption"),
        "snippet": result.get("snippet"),
        "match_sources": result.get("match_sources"),
        "extraction_status": result.get("extraction_status"),
        "chat_id": msg.get("chat_id"),
        "msg_id": msg.get("msg_id"),
        "chat_name": msg.get("chat_name"),
        "chat_kind": msg.get("chat_kind"),
        "sender_name": msg.get("sender_name"),
        "sent_at": msg.get("sent_at"),
        "sent_at_local": msg.get("sent_at_local"),
        "score": None,
        "source": "search_media_text",
    }


def _task_citation(task: dict, tz) -> dict:
    return {
        "type": "task",
        "id": int(task["id"]) if task.get("id") is not None else None,
        "title": task.get("title"),
        "details": task.get("details"),
        "status": task.get("status"),
        "due_date": task.get("due_date"),
        "due_at": task.get("due_at"),
        "due_local": to_local_iso(task.get("due_at"), tz),
        "all_day": task.get("all_day"),
        "source_chat_id": task.get("source_chat_id"),
        "source_chat_name": task.get("source_chat_name"),
        "score": None,
        "source": "list_tasks",
    }


def _quote(text: str | None) -> str:
    return '"' + str(text or "").replace('"', "'") + '"'


def _join(parts: list[str]) -> str:
    return " · ".join(p for p in parts if p)


def _build_answer(mode: str, evidence: list[dict], total: int) -> str:
    """One extractive sentence over the evidence only (never invented)."""
    if not evidence:
        return "No matching records found in the archive for this question."
    top = evidence[0]
    more = f" (showing top {len(evidence)})" if total > len(evidence) else ""
    if top["type"] == "task":
        due = top.get("due_date") or top.get("due_local") or "no due date"
        return (
            f"{total} task(s) matched{more}. Top: {_quote(top.get('title'))} "
            f"(due {due})."
        )
    where = _join([
        str(top.get("chat_name") or ""),
        str(top.get("sent_at_local") or top.get("due_local") or ""),
    ])
    if top["type"] == "media":
        body = top.get("snippet") or top.get("caption") or ""
        tail = f" ({where})" if where else ""
        return f"{total} media item(s) matched{more}. Top: " \
            f"{_quote(body)}{tail}."
    who = top.get("sender_name") or "?"
    body = top.get("text") or ""
    head = (
        f"{total} message(s) in the requested period{more}. Latest:"
        if mode == "recent" else f"{total} message(s) matched{more}. Top:"
    )
    core = f"{who}: {_quote(body)}"
    return f"{head} {where} · {core}." if where else f"{head} {core}."


# ---------------------------------------------------------------------------
# ask()
# ---------------------------------------------------------------------------

def ask(
    service,
    question: str,
    *,
    chat: str | int | None = None,
    kind: str | None = None,
    msg_kind: str | list[str] | tuple[str, ...] | None = None,
    sender: str | None = None,
    max_evidence: int = DEFAULT_MAX_EVIDENCE,
    include_deleted: bool = False,
    now: datetime | None = None,
) -> dict:
    """Answer a Turkish/English question from the archive (read-only).

    Parameters mirror the service query filters: ``chat`` (id/jid/name),
    ``kind`` (group/dm), ``msg_kind`` (extra kind filter merged with any
    media words found in the question), ``sender``, and ``max_evidence``
    (citation cap; clamped to 1..20). ``now`` anchors relative dates (for
    tests/replay); ``include_deleted`` keeps deleted messages eligible.

    Returns a JSON-friendly dict; raises ``ArchiveValueError`` for an empty
    question or one with no usable keywords/date window, and
    ``ArchiveLookupError`` when the explicit ``chat`` matches nothing.
    """
    text = str(question or "").strip()
    if not text:
        raise ArchiveValueError(
            "question must not be empty",
            code="empty_question",
            fix="ask a natural-language question, e.g. 'bu hafta sınav ne "
                "zaman' or 'what did we decide this week'",
        )
    now_dt = _as_utc(now)
    tz = service.tz
    today = now_dt.astimezone(tz).date()

    try:
        requested = int(max_evidence)
    except (TypeError, ValueError) as exc:
        raise ArchiveValueError(
            f"invalid max_evidence {max_evidence!r}: expected an integer",
            code="invalid_max_evidence",
            fix=f"pass an integer between 1 and {MAX_EVIDENCE_CAP}",
        ) from exc
    ev_limit = max(1, min(requested, MAX_EVIDENCE_CAP))
    notes: list[str] = []
    if ev_limit != requested:
        notes.append(
            f"max_evidence {requested} clamped to {ev_limit} "
            f"(allowed range 1..{MAX_EVIDENCE_CAP})"
        )

    parsed = _parse_question(text, today)
    notes.extend(parsed.notes)

    kinds = list(parsed.msg_kinds)
    if msg_kind is not None:
        extra = [msg_kind] if isinstance(msg_kind, str) else list(msg_kind)
        kinds.extend(str(k) for k in extra)
    kinds_tuple = validate_msg_kinds(kinds or None)

    # -- chat filter: explicit argument wins; else detect a name in question
    chat_filter = None
    chat_info: dict | None = None
    if chat is not None:
        _sel_kind, chat_filter, chat_row = service._resolve_chat_selector(chat)
        chat_info = {
            "id": int(chat_row["id"]),
            "name": chat_row.get("name"),
            "jid": chat_row.get("jid"),
            "kind": chat_row.get("kind"),
            "matched_from_question": False,
        }
    else:
        detected = _detect_chat(service, text)
        if detected is not None:
            try:
                _s, chat_filter, chat_row = service._resolve_chat_selector(
                    int(detected["id"])
                )
                chat_info = {
                    "id": int(chat_row["id"]),
                    "name": chat_row.get("name"),
                    "jid": chat_row.get("jid"),
                    "kind": chat_row.get("kind"),
                    "matched_from_question": True,
                }
                name_tokens = turkish_fold(
                    str(chat_row.get("name") or "")
                ).split()
                for idx, tok in enumerate(parsed.tokens):
                    if turkish_fold(tok) in name_tokens:
                        parsed.drop.add(idx)
            except Exception as exc:  # noqa: BLE001 - detection is best-effort
                notes.append(
                    f"chat name {detected.get('name')!r} matched the question"
                    f" but could not be resolved ({exc}); ignoring it"
                )

    keywords = _extract_keywords(parsed)
    kw_query = " ".join(keywords)
    date_from, date_to = parsed.date_from, parsed.date_to
    deleted_flag = None if include_deleted else False

    methods: list[dict] = []

    def _do_hybrid(q: str, df, dt):
        res = service.hybrid_search(
            q, chat=chat_filter, sender=sender, kind=kind,
            msg_kind=kinds_tuple, deleted=deleted_flag,
            date_from=df, date_to=dt, page_size=ev_limit,
        )
        methods.append({"method": "hybrid_search", "total": res["total"]})
        return res

    def _do_fts(q, df, dt, kinds_over=None):
        res = service.search(
            q=q or None, chat=chat_filter, sender=sender, kind=kind,
            msg_kind=kinds_over, deleted=deleted_flag,
            date_from=df, date_to=dt, page_size=ev_limit,
        )
        methods.append({"method": "search", "total": res["total"]})
        return res

    def _messages_from(res, source):
        return [_message_citation(r, source) for r in res.get("results") or []]

    def _run_message_chain(media_text_done: bool = False):
        """Relaxation chain: full query -> without date window -> without
        kind filter -> single keywords (FTS terms are ANDed) -> media text
        (captions/OCR). The first attempt with results wins."""
        if not kw_query:
            return None
        attempts: list[tuple[str, str, str | None, str | None, tuple | None]] = [
            ("hybrid", kw_query, date_from, date_to, kinds_tuple),
        ]
        if date_from or date_to:
            attempts.append(("hybrid", kw_query, None, None, kinds_tuple))
        if kinds_tuple:
            attempts.append(("fts", kw_query, date_from, date_to, None))
        if len(keywords) > 1:
            for kw in keywords:
                attempts.append(("hybrid", kw, date_from, date_to,
                                 kinds_tuple))
            if date_from or date_to:
                for kw in keywords:
                    attempts.append(("hybrid", kw, None, None, kinds_tuple))
        if not media_text_done:
            attempts.append(("media", kw_query, None, None, None))

        sem: bool | None = None
        sem_dead = False
        seen: set[tuple] = set()
        for attempt_idx, (method, q, df, dt, kinds_over) in enumerate(attempts):
            key = (method, q, df, dt, kinds_over)
            if key in seen:
                continue
            seen.add(key)
            if method == "media":
                mt = service.search_media_text(q)
                methods.append({
                    "method": "search_media_text", "total": mt["total"],
                })
                if mt["total"]:
                    return "media_text", int(mt["total"]), [
                        _media_citation(r) for r in mt["results"][:ev_limit]
                    ], sem
                continue
            if method == "hybrid" and not sem_dead:
                try:
                    res = _do_hybrid(q, df, dt)
                except SemanticUnavailable as exc:
                    notes.append(
                        f"semantic search unavailable ({exc}); "
                        "using full-text search"
                    )
                    sem_dead = True
                    res = _do_fts(q, df, dt, kinds_over)
                sem = res.get("semantic_available")
                source = "hybrid_search"
            else:
                res = _do_fts(q, df, dt, kinds_over)
                source = "search"
            if res["results"]:
                if attempt_idx > 0:
                    notes.append(
                        "no results for the stricter filters; matched with "
                        f"the relaxed attempt {attempt_idx} (query {q!r})"
                    )
                mode = "hybrid" if source == "hybrid_search" else "fts"
                return (mode, int(res["total"]),
                        _messages_from(res, source), sem)
        # nothing matched anywhere: report the attempted primary mode with
        # zero evidence instead of silently switching to another strategy
        return "hybrid", 0, [], sem

    def _run_recent_chain():
        """No keywords: list the latest messages of the window/kind filter."""
        res = _do_fts(None, date_from, date_to, kinds_tuple)
        if res["results"]:
            return "recent", int(res["total"]), _messages_from(
                res, "search"), None
        return "recent", 0, [], None

    result: tuple | None = None
    if parsed.task_hint:
        tasks_data = service.list_tasks(
            status=parsed.task_status, search=kw_query or None,
            limit=ev_limit,
        )
        methods.append({
            "method": "list_tasks",
            "total": int(tasks_data.get("count") or 0),
        })
        if not tasks_data.get("built"):
            notes.append(
                "task list is not built (tasks.sqlite missing); "
                "message search was used instead"
            )
        tasks = list(tasks_data.get("tasks") or [])
        if tasks and date_from and date_to:
            in_window = [
                t for t in tasks
                if t.get("due_date")
                and str(date_from) <= str(t["due_date"]) <= str(date_to)
            ]
            if in_window:
                tasks = in_window
            else:
                notes.append(
                    f"no task due between {date_from} and {date_to}; "
                    "showing all matching tasks instead"
                )
        if tasks:
            result = (
                "tasks", len(tasks),
                [_task_citation(t, tz) for t in tasks[:ev_limit]], None,
            )
        elif kw_query:
            notes.append("no matching tasks; falling back to message search")
            result = _run_message_chain()
        else:
            # graceful empty task listing (e.g. "görevler" with none yet)
            result = ("tasks", 0, [], None)

    if result is None and parsed.media_hint and (parsed.ocr_hint or kw_query):
        if kw_query:
            mt = service.search_media_text(kw_query)
            methods.append({
                "method": "search_media_text", "total": mt["total"],
            })
            if mt["total"]:
                result = (
                    "media_text", int(mt["total"]),
                    [_media_citation(r) for r in mt["results"][:ev_limit]],
                    None,
                )
        if result is None:
            # e.g. "video kedi" with no OCR hit, or "bugünkü fotoğraflar"
            result = _run_message_chain(media_text_done=True) \
                or _run_recent_chain()

    if result is None:
        if kw_query:
            result = _run_message_chain()
        elif date_from or date_to:
            result = _run_recent_chain()
        else:
            raise ArchiveValueError(
                "could not extract any searchable keywords from the question "
                f"{text!r}",
                code="empty_keywords",
                fix="mention topic words, a chat name, a date expression "
                    "(e.g. 'bugün', 'bu hafta', '14 aralık 2026') or pass "
                    "chat=/msg_kind= filters explicitly",
            )

    mode, total, evidence, semantic_available = result
    if not evidence:
        total = 0

    date_info = None
    if date_from and date_to:
        start_utc, _ = local_day_bounds(date_from, tz)
        _, end_utc = local_day_bounds(date_to, tz)
        date_info = {
            "label": parsed.date_label,
            "from": date_from,
            "to": date_to,
            "tz": getattr(service.cfg, "timezone", None),
            "date_from_utc": start_utc,
            "date_to_utc": end_utc,
        }

    return {
        "question": text,
        "mode": mode or "hybrid",
        "methods": methods,
        "interpretation": {
            "question_type": parsed.question_type,
            "keywords": keywords,
            "chat": chat_info,
            "date": date_info,
            "msg_kind": list(kinds_tuple) if kinds_tuple else None,
            "kind": kind,
            "sender": sender,
            "media_hint": parsed.media_hint,
            "ocr_hint": parsed.ocr_hint,
            "task_hint": parsed.task_hint,
        },
        "answer": _build_answer(mode or "hybrid", evidence, total),
        "evidence": evidence,
        "counts": {
            "evidence": len(evidence),
            "total_matches": total,
            "methods_attempted": len(methods),
            "evidence_limit": ev_limit,
        },
        "semantic_available": semantic_available,
        "generated_at": now_dt.astimezone(UTC).isoformat(),
        "generated_at_local": now_dt.astimezone(tz).isoformat(),
        "notes": notes,
    }
