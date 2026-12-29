"""Task & reminder extraction from the archive + sidecar task store.

Design (approved option 4, self-contained module):

- The main archive DB is **never** written.  It is only ever opened through a
  read-only SQLite URI (``file:...?mode=ro``); this module cannot create or
  modify it.
- Extracted tasks live in a *sidecar* SQLite DB, by default
  ``<archive root>/tasks/tasks.sqlite`` (path is configurable).  The sidecar
  uses ``journal_mode=DELETE`` + ``synchronous=NORMAL`` + ``busy_timeout`` and
  is created atomically (single ``BEGIN IMMEDIATE`` transaction).  When the
  sidecar directory/file is created by this module it is chmod'ed 0700/0600.
- Extraction is pure stdlib rule matching (Turkish + English cues): no LLM,
  no network, no embeddings.
- An incremental cursor (last processed ``messages.id``) is kept in the
  sidecar ``meta`` table and is only advanced in the same transaction as the
  task inserts, so a crash can never skip or duplicate work.
- All date resolution is done against each message's ``sent_at`` converted to
  the configured local timezone (default ``Europe/Istanbul``, UTC+3 fixed).

Documented simplifications
--------------------------
- ``haftaya`` / ``gelecek hafta`` / ``next week``  -> message local date + 7 days.
- ``bu hafta`` / ``this week``                      -> temporal cue only, no date.
- ``hafta sonu`` / ``weekend``                      -> next strictly-future Saturday.
- weekdays (``cuma``, ``friday``, ...)              -> next strictly-future
  occurrence (1..7 days ahead; never "today", so a time that already passed
  can never be in the past).
- absolute dates ``25.12`` / ``15.01.2027``         -> that date; without a
  year the next occurrence is used (past dates this year roll to next year,
  so the result may legitimately be in the past for the sender's intent).
  Two-part dotted numbers stay *clock times* when they are ambiguous
  (day < 13 and no leading zero), so ``9.30`` is 09:30 while ``25.12`` and
  ``05.01`` are dates.  A dotted pair that reads as a valid ``HH.MM`` clock
  and is introduced by ``saat`` or followed by a locative suffix
  (``saat 17.10da``, ``17.10'da``) is always a time, never a date.
- ``24 Aralık`` / ``aralık 24`` / ``December 24``    -> that date (next
  occurrence without a year).  A month name without a day is only a weak
  temporal cue (no date), since e.g. ``aralık`` also means "interval".
- ``saat 21 00`` / ``saat 21:00`` / ``saat 21.30`` are all clock times.
- ``bugün``/``today``                               -> the *local* date of the
  message, so a message sent 23:30 UTC (= 02:30 local next day) resolves
  "bugün" to the next local calendar day.
- Day-part words without a clock time (``sabah``/``öğlen``/``akşam``/``gece``,
  ``morning``/``noon``/``afternoon``/``evening``/``night``) map to fixed hours
  (``TaskConfig.default_hour``, 12, 15, 20, 22).
- Date only -> ``all_day=1`` and ``due_at IS NULL``.
- Date + time -> ``all_day=0`` and ``due_at`` = UTC ISO instant.
- Explicit reminder without any temporal cue ("bunu hatırlat") -> task with
  ``due_date``/``due_at`` NULL and a lower confidence.

Confidence model (capped at 0.98)
---------------------------------
- strong reminder cues (imperative ``hatırlat``, ``unutma``/``unutmayın``,
  ``takvim(e) ekle``, ``remind me``, ``don't forget``, ``remember to``):
  base 0.55; weak cues (``not al(acağım)``, ``ajanda``): base 0.40.
- + date word: 0.25, + explicit clock time: 0.10 (day-part only: 0.05),
  + obligation noun: 0.10.
- no reminder cue but obligation noun + date word: 0.40 (+0.05 with clock);
  obligation noun + explicit clock, no date word: 0.35.
- past-tense / regret forms are not cues at all: ``unuttum`` (I forgot),
  ``hatırlattın``/``hatırlattı``/``hatırlatıyorum``/``hatırlatmak istedim``
  (statements about past reminders), ``not aldım``/``not tuttum`` (already
  done).  Imperatives and commitments survive (``hatırlat``,
  ``hatırlatırım``, ``unutmayın``, ``not alacağım``).
- a bare cue word with no date/time/noun only stays actionable with an
  explicit object (``bunu hatırlat``, ``şunu unutma``, ``remember to call``)
  at 0.55; otherwise it scores 0.30 (below the default threshold), so
  "Unutma", "Kanka not alicam", "Ajanda aldım", "thanks for the reminder"
  stay noise.
- everything else (obligation alone, date word alone, noun+day-part) is
  rejected as noise, so "bugün hava güzel" never becomes a task.

Reminder semantics
------------------
- ``upcoming_tasks`` includes pending tasks due from "overdue" (optional)
  through ``now + days``; undated pending tasks are excluded by default.
- ``due_tasks`` is the notification hook the main app / Pi can poll: it
  returns pending tasks whose effective due moment is within
  ``[now - max_overdue_days, now + window_minutes]``.  All-day tasks count as
  due from local *midnight* of their due date (so their reminder is valid all
  day); ``overdue`` for all-day tasks means ``due_date < today``.
"""

from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

__all__ = [
    "TaskConfig",
    "extract_tasks",
    "upcoming_tasks",
    "list_tasks",
    "get_task",
    "task_stats",
    "add_task",
    "set_task_status",
    "due_tasks",
    "render_tasks_text",
]

DEFAULT_TIMEZONE = "Europe/Istanbul"
_CURSOR_KEY = "extract_cursor"
_LAST_EXTRACTED_AT_KEY = "last_extracted_at"
_TIMEZONE_KEY = "timezone"
_VALID_STATUSES = ("pending", "done", "dismissed")

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


@dataclass
class TaskConfig:
    """Tuning knobs for :func:`extract_tasks`."""

    timezone: str = DEFAULT_TIMEZONE
    min_confidence: float = 0.35
    max_title_chars: int = 120
    lookback_days: int | None = None
    include_deleted: bool = False
    default_hour: int = 9


# --------------------------------------------------------------------------
# Small datetime / text helpers
# --------------------------------------------------------------------------


def _tz(name: str) -> ZoneInfo:
    return ZoneInfo(name)


def _as_utc(dt: datetime) -> datetime:
    """Naive datetimes are interpreted as UTC (extraction timestamps)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _as_local(dt: datetime, tz: ZoneInfo) -> datetime:
    """Naive datetimes are interpreted as *local* (user-facing APIs)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def _parse_sent_at(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return _as_utc(dt)


# Turkish-aware, *length-preserving* case folding.  ``str.lower()``/casefold
# either mishandles Turkish "İ/ı/I" or changes string length ("İ" -> 2 chars),
# which would break span arithmetic.  We map everything to a canonical
# lowercase form 1:1, so regex spans on the folded text index the original.
# A few Cyrillic homoglyphs are folded too ("ödemе" -> "ödeme").
_EXTRA_FOLD = {
    "İ": "i", "I": "i", "ı": "i",
    "е": "e", "Е": "e", "о": "o", "О": "o", "а": "a", "А": "a",
    "с": "c", "С": "c", "р": "p", "Р": "p", "х": "x", "Х": "x",
    "і": "i", "І": "i", "ѕ": "s", "Ѕ": "s", "ј": "j", "Ј": "j",
}


def _fold_char(ch: str) -> str:
    mapped = _EXTRA_FOLD.get(ch)
    if mapped is not None:
        return mapped
    low = ch.lower()
    return low if len(low) == 1 else ch


def _tr_fold(text: str) -> str:
    """Lowercase Turkish-agnostically; output indexes the input 1:1."""
    return "".join(_fold_char(c) for c in text)


# --------------------------------------------------------------------------
# Cue patterns (written in *folded* form: every i/ı/İ becomes "i")
# --------------------------------------------------------------------------

# Reminder cues. "Strong" cues are genuine reminder requests; "weak" cues
# (not al, ajanda) only create tasks when backed by a date/time/noun.
# Past-tense / regret forms (unuttum, hatırlattın, not aldım) never cue.
_REMIND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("hatirlat", re.compile(r"\bhatirlat")),
    ("unutma", re.compile(r"\bsakin\s+unutma\b|\bunutma\b|\bunutmayin\b")),
    ("takvim", re.compile(r"\btakvim")),
    (
        "en_remind",
        re.compile(
            r"\bremind\s+me\b|\breminder\b|\bdon'?t\s+forget\b"
            r"|\bdo\s+not\s+forget\b|\bremember\s+to\b|\bsave\s+the\s+date\b"
        ),
    ),
    ("not_al", re.compile(r"\bnot\s+al(?!d)|\bnot\s+tut(?!tum\b|tuk\b)")),
    ("ajanda", re.compile(r"\bajanda|\baganda\b")),
)
_STRONG_CUES = frozenset({"hatirlat", "unutma", "takvim", "en_remind"})

# "hatırlat" + person/past/infinitive endings = statement about the past
# ("hatırlattın", "hatırlattı", "hatırlatıyorum", "hatırlatmak istedim"),
# not a request. Imperatives and commitments (hatırlat, hatırlatırım,
# hatırlatıcı, hatırlatma(n)) still count.
_RE_HATIRLAT_FORM = re.compile(r"\bhatirlat\w*")
_RE_HATIRLAT_PAST = re.compile(
    r"(?:tin|tim|tik|tiniz|ti|tiyor|tigi|tigim|tigin|iyor|mis|mistir|misti|mak|mek)"
)

# An explicit object keeps a bare cue word actionable: "bunu hatırlat",
# "şunu unutma", "remember to call". Without it ("Unutma", "reminder"),
# the message has no content to act on.
_OBJECT_HINT = re.compile(
    r"\b(bunu|şunu|onu|bunlar|bunlari|şunlari|onlari|beni|bizi|seni|sizi"
    r"|bana|bize|buna|şuna|ona|bunun|onun|this|that|these|those)\b"
    r"|\b(?:remember|forget)\s+(?:to|about|that)\b"
)

_NOUN_PATTERN = re.compile(
    r"\b(sinav|ödev|toplanti|randevu|ödeme|fatura|doktor|ders|teslim|proje"
    r"|sunum|mülakat|görüşme|goru[sş]me|vize)\w{0,5}\b"
    r"|\b(final(?:[ei])?|quiz|son\s+g[uü]n[uü]?)\b"
    r"|\b(exams?|quizzes?|homework|assignments?|deadlines?|meetings?"
    r"|appointments?|payments?|bills?|interviews?|presentations?|projects?"
    r"|doctor|class|lesson)\b"
)

_WEEKDAY_INDEX = {
    "pazartesi": 0, "sali": 1, "çarsamba": 2, "çarşamba": 2, "carsamba": 2,
    "perşembe": 3, "persembe": 3, "cuma": 4, "cumartesi": 5, "pazar": 6,
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}

# Turkish (folded) + English month names; "24 aralık" / "aralık 24" /
# "December 24" are dates, a month name without a day is only a weak
# temporal cue ("aralık" alone also means "interval" in Turkish).
_MONTHS: dict[str, int] = {
    "ocak": 1, "şubat": 2, "subat": 2, "mart": 3, "nisan": 4, "mayis": 5,
    "haziran": 6, "temmuz": 7, "ağustos": 8, "agustos": 8, "eylül": 9,
    "eylul": 9, "ekim": 10, "kasim": 11, "aralik": 12,
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5,
    "june": 6, "july": 7, "august": 8, "september": 9, "october": 10,
    "november": 11, "december": 12,
}
_RE_MONTH_DATE = re.compile(
    r"\b(?:(?P<d1>\d{1,2})\s+)?(?P<mo>"
    + "|".join(sorted(_MONTHS, key=len, reverse=True))
    + r")(?:['’ʼ´]?(?:t[ae]|d[ae]))?\b(?:\s*,?\s*(?P<y>\d{4}))?(?:\s+(?P<d2>\d{1,2}))?"
)

# Absolute numeric dates: "25.12", "15.01.2027" (folded text, dot separator).
# Disambiguated against dot-clock times in _find_abs_date.
_RE_ABS_DATE = re.compile(r"\b(?P<d>\d{1,2})\.(?P<mo>\d{1,2})(?:\.(?P<y>\d{2,4}))?(?!\d)")
_RE_LOCATIVE_TAIL = re.compile(r"['’ʼ´]?\s*(?:te|ta|de|da)\b")

# Ordered by priority: first match wins.
_DATE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("after_tomorrow", re.compile(r"öb[uü]r\s+g[uü]n|day\s+after\s+tomorrow")),
    ("tomorrow", re.compile(r"\byarin\b|\btomorrow\b|\btmrw?\b")),
    ("today", re.compile(r"\bbug[uü]n\b|\btoday\b")),
    ("tonight", re.compile(r"\bbu\s+ak[sş]am\b|\btonight\b")),
    ("next_week", re.compile(r"\bhaftaya\b|gelecek\s+hafta|önm[uü]zdeki\s+hafta|next\s+week")),
    ("weekend", re.compile(r"hafta\s+sonu|\bweekend\b")),
    (
        "weekday",
        re.compile(
            r"\b(?P<wd>pazartesi|sali|çar[sş]amba|carsamba|per[sş]embe|persembe"
            r"|cumartesi|cuma|pazar|monday|tuesday|wednesday|thursday|friday"
            r"|saturday|sunday)(?:\s+g[uü]n[uü])?\b"
        ),
    ),
    ("this_week", re.compile(r"\bbu\s+hafta\b|\bthis\s+week\b")),
)

_RE_SAAT = re.compile(
    r"\bsaat\s+(?P<h>\d{1,2})(?:\s*[:.]\s*(?P<m1>\d{2})|\s+(?P<m2>\d{2}))?(?![.:]?\d)"
)
_RE_AT = re.compile(
    r"\bat\s+(\d{1,2})(?:\s*[:.]\s*(\d{2}))?(?:\s*(a\.?m\.?|p\.?m\.?))?(?![.:]\d)"
)
_RE_SUFFIX_TIME = re.compile(
    r"(?<![\w.])(\d{1,2})(?:\s*[:.]\s*(\d{2}))?(?![.:]\d)\s*['’ʼ´]*\s*(?:te|ta|de|da)\b"
)
_RE_CLOCK = re.compile(r"(?<![\w:.])(\d{1,2})\s*[:.]\s*(\d{2})(?![.:]?\d)")

# Day-part words -> fixed hour (used only when no explicit clock time exists).


def _daypart_patterns(default_hour: int) -> tuple[tuple[re.Pattern[str], int], ...]:
    return (
        (re.compile(r"\bsabah(?:lari|leyin)?\b|\bmorning\b"), default_hour),
        (re.compile(r"\bö[gğ]len\b|\bnoon\b"), 12),
        (re.compile(r"\bö[gğ]leden\s+sonra\b|\bafternoon\b"), 15),
        (re.compile(r"\bak[sş]am\b|\bevening\b|\btonight\b"), 20),
        (re.compile(r"\bgece\b|\bnight\b"), 22),
    )


def _valid_hm(h: str | int, m: str | int | None) -> tuple[int, int] | None:
    try:
        hour, minute = int(h), int(m) if m is not None else 0
    except (TypeError, ValueError):
        return None
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour, minute
    return None


def _find_remind(folded: str) -> str | None:
    for name, rx in _REMIND_PATTERNS:
        if name == "hatirlat":
            for m in _RE_HATIRLAT_FORM.finditer(folded):
                rest = m.group(0)[len("hatirlat"):]
                if not _RE_HATIRLAT_PAST.fullmatch(rest):
                    return name  # at least one non-past occurrence
            continue
        if rx.search(folded):
            return name
    return None


def _find_noun(folded: str) -> str | None:
    m = _NOUN_PATTERN.search(folded)
    return m.group(0) if m else None


def _find_month_date(folded: str) -> tuple[str, int | tuple[int, int, int]] | None:
    """``24 aralık`` / ``aralık 24`` / ``December 24`` -> absolute date.

    A month name without a day is only a temporal cue (``month_only``).
    """
    m = _RE_MONTH_DATE.search(folded)
    if not m:
        return None
    month = _MONTHS.get(m.group("mo"))
    if month is None:
        return None
    day = m.group("d1") or m.group("d2")
    year = m.group("y")
    if day is None:
        return "month_only", month
    day = int(day)
    if not 1 <= day <= 31:
        return None
    return "absolute", (int(year) if year else 0, month, day)


def _find_abs_date(folded: str) -> tuple[str, tuple[int, int, int]] | None:
    """Match ``d.m[.yyyy]`` numeric dates; skip dot-clock times.

    A dotted pair that reads as a valid ``HH.MM`` clock is treated as a time,
    not a date, when it is introduced by ``saat`` or followed by a Turkish
    locative suffix (``17.10da``, ``17.10'da``).  Two-part dates without a
    year need an unambiguous day (>= 13) or a leading zero ("05.01"), so
    ``9.30`` stays 09:30.
    """
    for m in _RE_ABS_DATE.finditer(folded):
        d_s, mo_s, y_s = m.group("d"), m.group("mo"), m.group("y")
        d, mo = int(d_s), int(mo_s)
        if not (1 <= d <= 31 and 1 <= mo <= 12):
            continue
        looks_like_clock = _valid_hm(d, mo) is not None
        before = folded[max(0, m.start() - 6):m.start()].rstrip()
        after = folded[m.end():m.end() + 4]
        if looks_like_clock and (
            before.endswith("saat") or _RE_LOCATIVE_TAIL.match(after)
        ):
            continue
        if y_s is None:
            day_unambiguous = d >= 13 or (len(d_s) == 2 and d_s[0] == "0")
            month_leading_zero = len(mo_s) == 2 and mo_s[0] == "0"
            if not (day_unambiguous or month_leading_zero):
                continue
        return "absolute", (int(y_s) if y_s else 0, mo, d)
    return None


def _find_date(folded: str) -> tuple[str, int | tuple[int, int, int] | None] | None:
    """Relative words first, then month-name dates, then numeric dates."""
    for name, rx in _DATE_PATTERNS:
        m = rx.search(folded)
        if m:
            idx = _WEEKDAY_INDEX.get(m.group("wd")) if name == "weekday" else None
            return name, idx
    month = _find_month_date(folded)
    if month:
        return month
    return _find_abs_date(folded)


def _find_time(folded: str, cfg: TaskConfig) -> tuple[int, int, bool] | None:
    """Return (hour, minute, explicit_clock) or None."""
    m = _RE_SAAT.search(folded)
    if m:
        # "saat 14", "saat 14:30", "saat 14.30", "saat 21 00"
        hm = _valid_hm(m.group("h"), m.group("m1") or m.group("m2"))
        if hm:
            return hm[0], hm[1], True
    m = _RE_AT.search(folded)
    if m:
        hm = _valid_hm(m.group(1), m.group(2))
        if hm:
            hour, minute = hm
            ap = (m.group(3) or "").replace(".", "")
            if ap.startswith("p") and hour < 12:
                hour += 12
            elif ap.startswith("a") and hour == 12:
                hour = 0
            return hour, minute, True
    m = _RE_SUFFIX_TIME.search(folded)
    if m:
        hm = _valid_hm(m.group(1), m.group(2))
        if hm:
            return hm[0], hm[1], True
    m = _RE_CLOCK.search(folded)
    if m:
        hm = _valid_hm(m.group(1), m.group(2))
        if hm:
            return hm[0], hm[1], True
    for rx, hour in _daypart_patterns(cfg.default_hour):
        if rx.search(folded):
            return hour, 0, False
    return None


def _delta_days_for(
    date_hit: tuple[str, int | tuple[int, int, int] | None], base: date
) -> int | None:
    name, payload = date_hit
    if name == "absolute":
        y, mo, d = payload
        if y == 0:  # no year given: next occurrence (this year, else next)
            try:
                target = date(base.year, mo, d)
            except ValueError:  # e.g. 29.02 on a non-leap year
                return None
            if target < base:
                try:
                    target = date(base.year + 1, mo, d)
                except ValueError:
                    return None
            return (target - base).days
        try:
            target = date(y + 2000 if y < 100 else y, mo, d)
        except ValueError:
            return None
        return (target - base).days  # may be negative: honest past due date
    if name == "after_tomorrow":
        return 2
    if name == "tomorrow":
        return 1
    if name in ("today", "tonight"):
        return 0
    if name == "next_week":
        return 7
    if name == "weekend":  # next strictly-future Saturday
        return ((5 - base.weekday()) % 7) or 7
    if name == "weekday" and isinstance(payload, int):
        return ((payload - base.weekday()) % 7) or 7
    return None  # e.g. "this week": temporal cue only, unresolvable date


# --------------------------------------------------------------------------
# Candidate analysis
# --------------------------------------------------------------------------


def _confidence(
    *, remind: str | None,
    date_hit: tuple[str, int | tuple[int, int, int] | None] | None,
    time_hit: tuple[int, int, bool] | None, noun: str | None, folded: str,
) -> float | None:
    """Return confidence or None when the message must not become a task."""
    has_date = date_hit is not None
    explicit_clock = time_hit is not None and time_hit[2]
    if remind is None:
        if noun and (has_date or explicit_clock):
            conf = 0.40 if has_date else 0.35
            if has_date and explicit_clock:
                conf += 0.05
            return min(conf, 0.98)
        return None  # obligation alone / date alone / noun+day-part only: noise
    if not (has_date or time_hit or noun):
        # A bare cue word ("Unutma", "Kanka not alicam", "Ajanda aldım",
        # "thanks for the reminder") has nothing to act on unless it carries
        # an explicit object ("bunu hatırlat", "remember to call").
        if remind in _STRONG_CUES and _OBJECT_HINT.search(folded):
            return 0.55
        return 0.30
    conf = 0.55 if remind in _STRONG_CUES else 0.40
    if has_date:
        conf += 0.25
    if time_hit:
        conf += 0.10 if explicit_clock else 0.05
    if noun:
        conf += 0.10
    return min(conf, 0.98)


def _build_title(text: str, cfg: TaskConfig) -> str:
    """Prefer the clause (sentence) carrying the strongest cue."""
    clauses = [c for c in re.split(r"(?<=[.!?;\n])\s+", text.strip()) if c]
    best, best_score = None, 0
    for clause in clauses:
        folded = _tr_fold(clause)
        score = 0
        if _find_remind(folded):
            score += 4
        if _find_date(folded) or _find_time(folded, cfg):
            score += 2
        if _find_noun(folded):
            score += 2
        if score > best_score:
            best, best_score = clause, score
    source = best if best is not None else text
    title = re.sub(r"\s+", " ", source).strip()
    if len(title) > cfg.max_title_chars:
        title = title[: cfg.max_title_chars - 1].rstrip() + "…"
    return title


def _analyze_message(text: str, cfg: TaskConfig, sent_at_utc: datetime) -> dict | None:
    if len(text.strip()) < 4:
        return None
    tz = _tz(cfg.timezone)
    folded = _tr_fold(text)

    remind = _find_remind(folded)
    noun = _find_noun(folded)
    date_hit = _find_date(folded)
    time_hit = _find_time(folded, cfg)

    conf = _confidence(
        remind=remind, date_hit=date_hit, time_hit=time_hit, noun=noun, folded=folded
    )
    if conf is None or conf < cfg.min_confidence:
        return None

    base_local_date = sent_at_utc.astimezone(tz).date()
    delta = _delta_days_for(date_hit, base_local_date) if date_hit else None

    due_date: str | None = None
    due_at: str | None = None
    all_day = 1
    if time_hit:
        hour, minute, _explicit = time_hit
        local_due_date = base_local_date + timedelta(days=delta or 0)
        local_due = datetime.combine(local_due_date, time(hour, minute), tzinfo=tz)
        due_date = local_due_date.isoformat()
        due_at = local_due.astimezone(UTC).isoformat(timespec="seconds")
        all_day = 0
    elif date_hit and delta is not None:
        due_date = (base_local_date + timedelta(days=delta)).isoformat()

    cue_bits = [
        b for b in (
            remind,
            date_hit[0] if date_hit else None,
            f"{time_hit[0]:02d}:{time_hit[1]:02d}" if time_hit else None,
            noun,
        ) if b
    ]
    details = f"{text}\n[cues: {', '.join(cue_bits)} | confidence={conf:.2f}]"

    return {
        "title": _build_title(text, cfg),
        "details": details,
        "due_date": due_date,
        "due_at": due_at,
        "all_day": all_day,
        "confidence": conf,
    }


# --------------------------------------------------------------------------
# SQLite plumbing
# --------------------------------------------------------------------------

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS tasks(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_chat_id INTEGER,
        source_msg_id TEXT,
        source_row_id INTEGER,
        source_jid TEXT,
        source_chat_name TEXT,
        source_sender TEXT,
        source_sent_at TEXT,
        title TEXT NOT NULL,
        details TEXT,
        due_date TEXT,
        due_at TEXT,
        all_day INTEGER NOT NULL DEFAULT 1,
        confidence REAL NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending','done','dismissed')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(source_chat_id, source_msg_id, title)
    )
    """,
    "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_status_due ON tasks(status, due_date)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_source ON tasks(source_chat_id, source_msg_id)",
)


def _open_readonly(path: str | Path) -> sqlite3.Connection:
    """Open an existing SQLite file strictly read-only; never create files.

    If the plain ``mode=ro`` open fails and there is no ``-wal`` side file
    (i.e. the DB was closed cleanly), retry with ``immutable=1`` which also
    works when the ``-shm`` file is gone.
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"database not found: {p}")
    uri = p.resolve().as_uri()
    try:
        conn = sqlite3.connect(uri + "?mode=ro", uri=True)
    except sqlite3.OperationalError:
        if Path(str(p) + "-wal").exists():
            raise
        conn = sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=1")
    return conn


def _open_tasks_rw(path: str | Path) -> sqlite3.Connection:
    """Open (creating if needed) the sidecar task DB with safe pragmas."""
    p = Path(path)
    parent = p.parent
    dir_existed = parent.exists()
    parent.mkdir(parents=True, exist_ok=True)
    if not dir_existed:
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass
    file_existed = p.exists()
    conn = sqlite3.connect(str(p), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA synchronous=NORMAL")
    if not file_existed:
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    conn.execute("BEGIN IMMEDIATE")
    try:
        for stmt in _SCHEMA_STATEMENTS:
            conn.execute(stmt)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        conn.close()
        raise
    return conn


def _read_meta(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return row["value"] if row else None


def _read_meta_ro(path: str | Path, key: str) -> str | None:
    try:
        conn = _open_readonly(path)
    except FileNotFoundError:
        return None
    try:
        return _read_meta(conn, key)
    finally:
        conn.close()


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------

_EXTRACT_SQL = """
SELECT m.id AS row_id, m.chat_id, m.msg_id, m.sender_jid, m.sender_name,
       m.sent_at, COALESCE(NULLIF(m.text, ''), m.caption, '') AS body,
       c.jid, c.name AS chat_name
FROM messages m
JOIN chats c ON c.id = m.chat_id
WHERE m.id > ?
  AND COALESCE(NULLIF(m.text, ''), m.caption, '') <> ''
  AND COALESCE(m.kind, '') NOT IN ('reaction', 'poll')
  AND COALESCE(c.kind, 'other') NOT IN ('status', 'channel')
"""


def extract_tasks(
    *,
    main_db_path: str | Path,
    tasks_db_path: str | Path,
    config: TaskConfig | None = None,
    since_id: int | None = None,
    limit: int | None = None,
    force: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict:
    """Scan archive messages (read-only) and store extracted tasks.

    Args:
        main_db_path: path to the archive DB; opened ``mode=ro`` only.
        tasks_db_path: sidecar DB (created on first real run; *never* created
            by a ``dry_run``).
        config: :class:`TaskConfig` overrides.
        since_id: start after this message id; defaults to the stored cursor.
        limit: process at most this many messages (cursor still advances to
            the last processed id, so repeated calls make progress).
        force: rescan everything (duplicates are still avoided via the
            ``UNIQUE(source_chat_id, source_msg_id, title)`` constraint).
        dry_run: return candidates without writing anything anywhere.
        now: overrides "current time" (UTC ISO timestamps, lookback window).

    Returns a dict with ``scanned``, ``candidates``, ``inserted``,
    ``duplicates_skipped``, ``cursor_from``/``cursor_to`` and ``dry_run``.
    """
    cfg = config or TaskConfig()
    _tz(cfg.timezone)  # validate early
    now_dt = _as_utc(now) if now is not None else datetime.now(UTC)

    if force or since_id is not None:
        cursor_from = 0 if force else int(since_id)  # type: ignore[arg-type]
    else:
        stored = _read_meta_ro(tasks_db_path, _CURSOR_KEY)
        cursor_from = int(stored) if stored else 0

    sql = _EXTRACT_SQL
    params: list[object] = [cursor_from]
    if not cfg.include_deleted:
        sql += " AND m.is_deleted = 0"
    if cfg.lookback_days is not None:
        sql += " AND m.sent_at >= ?"
        params.append((now_dt - timedelta(days=cfg.lookback_days)).isoformat())
    sql += " ORDER BY m.id"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))

    conn = _open_readonly(main_db_path)
    try:
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    candidates: list[dict] = []
    last_id: int | None = None
    for row in rows:
        last_id = int(row["row_id"])
        sent = _parse_sent_at(row["sent_at"])
        if sent is None:
            continue
        cand = _analyze_message(row["body"], cfg, sent)
        if cand is None:
            continue
        cand.update(
            source_chat_id=row["chat_id"],
            source_msg_id=row["msg_id"],
            source_row_id=row["row_id"],
            source_jid=row["jid"],
            source_chat_name=row["chat_name"],
            source_sender=row["sender_name"] or row["sender_jid"],
            source_sent_at=row["sent_at"],
        )
        candidates.append(cand)

    result = {
        "scanned": len(rows),
        "candidates": candidates,
        "inserted": 0,
        "duplicates_skipped": 0,
        "cursor_from": cursor_from,
        "cursor_to": last_id,
        "dry_run": dry_run,
    }
    if dry_run:
        return result

    conn = _open_tasks_rw(tasks_db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            now_iso = now_dt.isoformat(timespec="seconds")
            for cand in candidates:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO tasks(
                        source_chat_id, source_msg_id, source_row_id, source_jid,
                        source_chat_name, source_sender, source_sent_at,
                        title, details, due_date, due_at, all_day, confidence,
                        created_at, updated_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cand["source_chat_id"], cand["source_msg_id"],
                        cand["source_row_id"], cand["source_jid"],
                        cand["source_chat_name"], cand["source_sender"],
                        cand["source_sent_at"], cand["title"], cand["details"],
                        cand["due_date"], cand["due_at"], cand["all_day"],
                        cand["confidence"], now_iso, now_iso,
                    ),
                )
                if cur.rowcount:
                    result["inserted"] += 1
                else:
                    result["duplicates_skipped"] += 1
            _set_meta(conn, _TIMEZONE_KEY, cfg.timezone)
            _set_meta(conn, _LAST_EXTRACTED_AT_KEY, now_iso)
            if last_id is not None:
                _set_meta(conn, _CURSOR_KEY, str(last_id))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return result


# --------------------------------------------------------------------------
# Query APIs (read-only; never create the sidecar)
# --------------------------------------------------------------------------


def _row_to_task(row: sqlite3.Row) -> dict:
    return dict(row)


def _effective_due(task: dict, tz: ZoneInfo, now_local: datetime) -> tuple[datetime | None, bool]:
    """Return (local due datetime, is_overdue). All-day tasks anchor at local midnight."""
    due_at = task.get("due_at")
    due_date = task.get("due_date")
    if due_at:
        dt = datetime.fromisoformat(str(due_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        loc = dt.astimezone(tz)
        return loc, loc < now_local
    if due_date:
        d = date.fromisoformat(str(due_date))
        loc = datetime.combine(d, time(0, 0), tzinfo=tz)
        return loc, d < now_local.date()
    return None, False


def upcoming_tasks(
    tasks_db_path: str | Path,
    *,
    now: datetime | None = None,
    days: int = 7,
    include_overdue: bool = True,
    include_undated: bool = False,
    timezone: str = DEFAULT_TIMEZONE,
) -> list[dict]:
    """Pending tasks due between "overdue" (optional) and ``now + days``.

    Naive ``now`` values are interpreted in ``timezone``.  Each task is
    annotated with ``overdue``, ``due_local`` (local ISO instant; all-day
    tasks anchor at midnight) and ``due_in_days``.  Undated pending tasks are
    excluded unless ``include_undated`` (sorted last).  Read-only.
    """
    tz = _tz(timezone)
    now_local = _as_local(now, tz) if now is not None else datetime.now(tz)
    horizon = now_local.date() + timedelta(days=int(days))

    conn = _open_readonly(tasks_db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE status = 'pending' ORDER BY id"
        ).fetchall()
    finally:
        conn.close()

    out: list[tuple[tuple[int, float], dict]] = []
    for row in rows:
        task = _row_to_task(row)
        eff, overdue = _effective_due(task, tz, now_local)
        if eff is None:
            if not include_undated:
                continue
            sort_key = (1, float("inf"))
        else:
            if overdue and not include_overdue:
                continue
            if eff.date() > horizon:
                continue
            sort_key = (0, eff.timestamp())
        task["overdue"] = overdue
        task["due_local"] = eff.astimezone(tz).isoformat(timespec="seconds") if eff else None
        task["due_in_days"] = (eff.date() - now_local.date()).days if eff else None
        out.append((sort_key, task))

    out.sort(key=lambda pair: pair[0])
    return [task for _, task in out]


def list_tasks(
    tasks_db_path: str | Path,
    *,
    status: str | None = "pending",
    source_chat_id: int | None = None,
    search: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> list[dict]:
    """List tasks, newest last; ``status=None`` lists every status.

    ``search`` matches title/details with Turkish-aware case folding
    (applied in Python, so it works for "Sınav" vs "sınav").  Read-only.
    """
    sql = "SELECT * FROM tasks"
    conds: list[str] = []
    params: list[object] = []
    if status is not None:
        if status not in _VALID_STATUSES:
            raise ValueError(f"invalid status: {status!r}")
        conds.append("status = ?")
        params.append(status)
    if source_chat_id is not None:
        conds.append("source_chat_id = ?")
        params.append(source_chat_id)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY (due_date IS NULL), due_date, COALESCE(due_at, ''), id"

    conn = _open_readonly(tasks_db_path)
    try:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()

    if search:
        needle = _tr_fold(search.strip())
        rows = [r for r in rows if needle in _tr_fold(f"{r['title']} {r['details'] or ''}")]
    if offset:
        rows = rows[offset:]
    if limit is not None:
        rows = rows[:limit]
    return rows


def get_task(tasks_db_path: str | Path, task_id: int) -> dict | None:
    """Fetch one task by id, or None. Read-only."""
    conn = _open_readonly(tasks_db_path)
    try:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (int(task_id),)).fetchone()
    finally:
        conn.close()
    return _row_to_task(row) if row else None


def task_stats(
    tasks_db_path: str | Path,
    *,
    now: datetime | None = None,
    timezone: str = DEFAULT_TIMEZONE,
) -> dict:
    """Counts by status plus the number of overdue pending tasks. Read-only."""
    tz = _tz(timezone)
    now_local = _as_local(now, tz) if now is not None else datetime.now(tz)
    conn = _open_readonly(tasks_db_path)
    try:
        rows = conn.execute("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status").fetchall()
        pending = conn.execute(
            "SELECT * FROM tasks WHERE status = 'pending'"
        ).fetchall()
    finally:
        conn.close()
    counts = {s: 0 for s in _VALID_STATUSES}
    for row in rows:
        counts[row["status"]] = row["n"]
    overdue = sum(1 for r in pending if _effective_due(_row_to_task(r), tz, now_local)[1])
    return {
        "pending": counts["pending"],
        "done": counts["done"],
        "dismissed": counts["dismissed"],
        "overdue": overdue,
        "total": sum(counts.values()),
    }


# --------------------------------------------------------------------------
# Write APIs (sidecar only)
# --------------------------------------------------------------------------


def add_task(
    tasks_db_path: str | Path,
    title: str,
    *,
    details: str | None = None,
    due_date: str | date | None = None,
    due_at: str | datetime | None = None,
    all_day: bool | None = None,
    timezone: str = DEFAULT_TIMEZONE,
    now: datetime | None = None,
) -> dict:
    """Add a manual task (source fields NULL) and return it.

    ``due_date``: ``YYYY-MM-DD`` string or :class:`datetime.date`.
    ``due_at``: ISO string or :class:`datetime`; naive values are interpreted
    in ``timezone`` and stored as UTC.  If ``due_at`` is given without
    ``due_date``, the local date of ``due_at`` is used.  ``all_day`` defaults
    to ``not due_at``.
    """
    tz = _tz(timezone)
    title = re.sub(r"\s+", " ", (title or "")).strip()
    if not title:
        raise ValueError("title must not be empty")
    title = title[:500]

    due_date_str: str | None = None
    if due_date is not None:
        due_date_str = due_date.isoformat() if isinstance(due_date, date) else str(due_date)
        date.fromisoformat(due_date_str)  # validate

    due_at_str: str | None = None
    if due_at is not None:
        if isinstance(due_at, datetime):
            dt = _as_local(due_at, tz)
        else:
            dt = datetime.fromisoformat(str(due_at).replace("Z", "+00:00"))
            dt = dt.replace(tzinfo=tz) if dt.tzinfo is None else dt
        due_at_str = dt.astimezone(UTC).isoformat(timespec="seconds")
        if due_date_str is None:
            due_date_str = dt.astimezone(tz).date().isoformat()

    if all_day is None:
        all_day = due_at_str is None

    now_dt = _as_utc(now) if now is not None else datetime.now(UTC)
    now_iso = now_dt.isoformat(timespec="seconds")
    conn = _open_tasks_rw(tasks_db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                """
                INSERT INTO tasks(
                    title, details, due_date, due_at, all_day, confidence,
                    status, created_at, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (title, details, due_date_str, due_at_str,
                 1 if all_day else 0, 1.0, now_iso, now_iso),
            )
            task_id = cur.lastrowid
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    assert task_id is not None
    return get_task(tasks_db_path, task_id)  # type: ignore[return-value]


def set_task_status(tasks_db_path: str | Path, task_id: int, status: str) -> dict | None:
    """Set ``status`` (pending/done/dismissed) on a task; returns it or None."""
    if status not in _VALID_STATUSES:
        raise ValueError(f"invalid status: {status!r}; expected one of {_VALID_STATUSES}")
    now_iso = datetime.now(UTC).isoformat(timespec="seconds")
    conn = _open_tasks_rw(tasks_db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                (status, now_iso, int(task_id)),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return get_task(tasks_db_path, task_id)


# --------------------------------------------------------------------------
# Reminders
# --------------------------------------------------------------------------


def due_tasks(
    tasks_db_path: str | Path,
    *,
    now: datetime | None = None,
    window_minutes: int = 60,
    max_overdue_days: int = 7,
    timezone: str = DEFAULT_TIMEZONE,
) -> list[dict]:
    """Pending tasks that should fire a reminder *now*.

    Includes tasks whose effective due moment lies in
    ``[now - max_overdue_days, now + window_minutes]``.  All-day tasks count
    as due from local midnight of their due date (valid all day); ``overdue``
    for them means ``due_date < today``.  Poll this from the main app / Pi
    integration to raise notifications.  Read-only, sorted by due moment.
    """
    tz = _tz(timezone)
    now_local = _as_local(now, tz) if now is not None else datetime.now(tz)
    lower = now_local - timedelta(days=int(max_overdue_days))
    upper = now_local + timedelta(minutes=int(window_minutes))

    conn = _open_readonly(tasks_db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE status = 'pending' ORDER BY id"
        ).fetchall()
    finally:
        conn.close()

    out: list[tuple[float, dict]] = []
    for row in rows:
        task = _row_to_task(row)
        eff, overdue = _effective_due(task, tz, now_local)
        if eff is None or not (lower <= eff <= upper):
            continue
        task["overdue"] = overdue
        task["due_local"] = eff.isoformat(timespec="seconds")
        out.append((eff.timestamp(), task))
    out.sort(key=lambda pair: pair[0])
    return [task for _, task in out]


def render_tasks_text(tasks: list[dict]) -> str:
    """Render tasks as a compact text list (for CLI/web/notifications)."""
    lines: list[str] = []
    for t in tasks:
        when = t.get("due_at") or t.get("due_date") or "tarihsiz"
        mark = {"pending": "[ ]", "done": "[x]", "dismissed": "[-]"}.get(
            t.get("status", "pending"), "[ ]"
        )
        overdue = " !gecikti" if t.get("overdue") else ""
        where = f" @{t['source_chat_name']}" if t.get("source_chat_name") else ""
        conf = t.get("confidence")
        conf_s = f" ({conf:.2f})" if isinstance(conf, (int, float)) else ""
        lines.append(f"{mark} {when}{overdue} {t['title']}{where}{conf_s} #{t['id']}")
    return "\n".join(lines)
