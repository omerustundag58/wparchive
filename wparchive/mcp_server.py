"""MCP (Model Context Protocol) server exposing the archive read-only.

Uses the Python MCP SDK v2 (``mcp.server.mcpserver.MCPServer``). Tools are
prefixed with ``wparchive_`` and carry read-only annotations; none of them
can modify the database, media files, or WhatsApp state.

Conventions for clients (and the Pi DM-approval extension):

- Message-returning tools accept ``view``: ``"compact"`` (default) returns
  the small subset of fields clients usually need with ``text``/``caption``
  truncated to 500 chars plus a ``truncated`` flag; ``"full"`` returns every
  stored field (the historic shape).
- Reaction rows are excluded by default; pass ``include_reactions: true`` to
  see them. Filters, totals and pagination always agree.
- ``msg_kind`` filters accept a scalar or a list (``["image", "text"]``).
- Errors are actionable: the tool raises ``ToolError`` whose text is the
  original human-readable message wrapped in a JSON object
  ``{"error", "code", "fix"}`` (the SDK prefixes it with ``Error executing
  tool <name>: `` on the wire, so clients parse the JSON after the first
  ``{``). ``error`` keeps the old keywords (e.g. ``chat 99 not found; use
  wparchive_list_chats ...``), ``code`` is machine-readable and ``fix``
  names the next tool to try.
- ``wparchive_get_media_content`` returns a real MCP image content block
  (base64 + mime type) so vision clients can see photos, tables and charts;
  metadata travels in a JSON text block beside it.
- Media tools attach ``linked_chats: [{id, name, jid, kind}]`` so callers
  can tell group media from DM media.
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import BaseModel, Field

from .ask import ask
from .auth import TokenAuthMiddleware, validate_api_binding
from .briefings import build_briefing
from .config import Config
from .profiles import chat_profile, person_profile, topic_timeline
from .semantic import SemanticUnavailable
from .service import (
    MAX_BATCH_MSG_IDS,
    ArchiveService,
    DEFAULT_MEDIA_MAX_PX,
    MAX_MEDIA_MAX_PX,
    MIN_MEDIA_MAX_PX,
)
from .store import Store

READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)

Kind = Literal["group", "dm", "channel", "status", "other"]
MessageKind = Literal[
    "media", "text", "audio", "document", "image", "video", "sticker",
    "reaction", "poll", "location", "contact", "other",
]
View = Annotated[
    Literal["compact", "full"],
    Field(
        description=(
            "Row detail: 'compact' (default) returns the small field subset "
            "(ids, chat, sender, kind, sent_at(+_local), text/caption "
            "truncated to 500 chars with a truncated flag, media sha, "
            "deletion info); 'full' returns every stored field."
        ),
    ),
]
DirKind = Annotated[
    Kind,
    Field(description="Chat kind filter: group, dm, channel, status or other."),
]
MessageKindFilter = Annotated[
    MessageKind | list[MessageKind] | None,
    Field(
        description=(
            "Message kind filter: one kind or a list of kinds, e.g. "
            '["image", "text"]. Valid kinds: media (image+video+sticker), '
            "text, audio (voice), document, image, video, sticker, reaction, "
            "poll, location, contact, other."
        ),
    ),
]
IncludeReactions = Annotated[
    bool,
    Field(
        description=(
            "false (default): reaction rows are excluded from results, "
            "counts and pagination; true: include them."
        ),
    ),
]

_DATE_BOUND_DESC = (
    "%s bound: YYYY-MM-DD means that local calendar day in the archive's "
    "configured timezone (default Europe/Istanbul); full ISO timestamps with "
    "offset or Z are honored exactly; naive ISO timestamps use the local timezone."
)

# Structured error rendering: {"error", "code", "fix"} as JSON text inside a
# ToolError. The original message stays verbatim in "error" so older keyword
# matching keeps working; "fix" names the next tool to try.
_FIX_BY_CODE = {
    "chat_not_found": "use wparchive_list_chats or wparchive_resolve_chat to find valid chat ids",
    "message_not_found": "use wparchive_search_messages or wparchive_get_chat_messages to find msg_id values",
    "media_not_found": "use the media_sha256 field of message results or wparchive_search_media_text to find archived media",
    "media_file_missing": "the file is missing on disk; re-run 'python -m wparchive run' or check the storage root in config",
    "media_decode_failed": "use wparchive_get_media for the raw file path instead",
    "semantic_unavailable": "run: python -m wparchive semantic-index (then retry)",
    "empty_query": "repeat the call with a non-empty query",
    "empty_question": "ask a natural-language question mentioning topic words, a chat or a date (e.g. 'dün kedi fotoğrafı var mı')",
    "empty_keywords": "mention topic words or a date expression ('bugün', 'bu hafta', '14 aralık 2026'), or pass chat=/msg_kind= filters",
    "invalid_max_evidence": "pass an integer between 1 and 20",
    "sender_not_found": "use wparchive_list_senders to browse known sender names/jids, then retry with the exact name or jid",
    "ambiguous_sender": "repeat with the exact jid of the intended sender",
    "ambiguous_chat": "repeat with the exact chat id or jid of the intended chat",
    "empty_msg_ids": "collect msg_id values from wparchive_search_messages or wparchive_get_chat_messages",
    "too_many_ids": "split the request into batches of at most 200 msg_ids",
    "invalid_msg_kind": "use one or more of: media, text, audio, document, image, video, sticker, reaction, poll, location, contact, other",
    "invalid_view": "pass view='compact' (small rows) or view='full' (every field)",
    "invalid_date_filter": "use YYYY-MM-DD (local calendar day) or a full ISO timestamp",
    "invalid_sha256": "copy sha256 from the media_sha256 field of a message result",
    "invalid_max_px": "pass an integer pixel bound between 64 and 4000",
    "invalid_cursor": "pass since_message_id together with exactly one chat=<id|jid|name>",
    "unsupported_media": "use wparchive_get_media for path/metadata of non-image files",
    "missing_dependency": "install the missing dependency into the wparchive venv",
    "invalid_params": "fix the argument values and retry",
    "not_found": "check the identifier; list tools like wparchive_list_chats can help",
}


def _infer_error_code(message: str) -> str:
    """Best-effort code from an exception message (legacy exceptions)."""
    low = message.lower()
    if "not found" in low or "no archived chat" in low:
        if "chat" in low:
            return "chat_not_found"
        if "message" in low:
            return "message_not_found"
        if "media" in low or "sha256" in low:
            return "media_not_found"
        return "not_found"
    if "semantic" in low and ("index" in low or "disabled" in low):
        return "semantic_unavailable"
    if "too many msg_ids" in low:
        return "too_many_ids"
    if "must not be empty" in low or "non-empty" in low:
        return "empty_query"
    if "unknown message kind" in low:
        return "invalid_msg_kind"
    if "invalid view" in low or "expected 'compact' or 'full'" in low:
        return "invalid_view"
    if "invalid date filter" in low:
        return "invalid_date_filter"
    if "invalid media sha256" in low:
        return "invalid_sha256"
    if "invalid max_px" in low:
        return "invalid_max_px"
    if "not an image" in low:
        return "unsupported_media"
    if "could not decode image" in low:
        return "media_decode_failed"
    if "requires pillow" in low:
        return "missing_dependency"
    if "missing on disk" in low:
        return "media_file_missing"
    return "invalid_params"


def _tool_error(exc: Exception) -> ToolError:
    """Render a service error as an actionable structured JSON ToolError.

    Callers raise it (``raise _tool_error(exc) from exc``) so the SDK turns
    it into ``isError: true`` with this JSON text.
    """
    message = str(exc)
    code = getattr(exc, "code", None) or _infer_error_code(message)
    fix = getattr(exc, "fix", None) or _FIX_BY_CODE.get(code)
    payload = {"error": message, "code": code, "fix": fix}
    return ToolError(json.dumps(payload, ensure_ascii=False))


def _rows_result(model_cls: type[BaseModel], data: dict) -> CallToolResult:
    """CallToolResult whose structured content keeps each row's exact fields.

    ``model_dump(exclude_unset=True)`` drops response-model defaults that a
    compact row never carries, so compact rows stay compact on the wire and
    full rows keep every field; the JSON text block mirrors the structured
    payload for text-only clients.
    """
    payload = model_cls(**data).model_dump(mode="json", exclude_unset=True)
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
        structured_content=payload,
    )


class MessageOut(BaseModel):
    model_config = {"extra": "allow"}

    id: int | None = None
    chat_id: int | None = None
    msg_id: str | None = None
    sender_jid: str | None = None
    sender_name: str | None = None
    sent_at: str | None = Field(
        default=None, description="UTC ISO-8601 timestamp (archive storage is UTC)."
    )
    sent_at_local: str | None = Field(
        default=None,
        description=(
            "sent_at rendered in the archive's configured local timezone "
            "(default Europe/Istanbul), ISO-8601 with offset."
        ),
    )
    received_at: str | None = Field(
        default=None, description="UTC ISO-8601 timestamp."
    )
    received_at_local: str | None = Field(
        default=None,
        description="received_at in the archive's configured local timezone.",
    )
    kind: str | None = None
    text: str | None = None
    caption: str | None = None
    media_sha256: str | None = None
    quoted_msg_id: str | None = None
    is_deleted: int | None = None
    deleted_at: str | None = Field(
        default=None, description="UTC ISO-8601 deletion timestamp."
    )
    deleted_at_local: str | None = Field(
        default=None,
        description="deleted_at in the archive's configured local timezone.",
    )
    deleted_by: str | None = None
    deletion_note: str | None = None
    chat_jid: str | None = None
    chat_name: str | None = None
    chat_kind: str | None = None
    media_mime: str | None = None
    media: dict[str, Any] | None = None
    ocr_text: str | None = Field(
        default=None,
        description="Extracted OCR/transcript text for attached media (null when none).",
    )
    extraction_status: str | None = Field(
        default=None,
        description="Sidecar extraction status: ok/empty/error/skipped/not_extracted.",
    )
    linked_chats: list[dict[str, Any]] | None = Field(
        default=None,
        description="Distinct chats referencing the attached media (id/name/jid/kind).",
    )


class SearchResponse(BaseModel):
    page: int
    page_size: int
    count: int
    total: int
    results: list[MessageOut]


class RecentResponse(BaseModel):
    count: int
    results: list[MessageOut]


class SemanticMessageOut(MessageOut):
    score: float


class MediaHitOut(BaseModel):
    """One media hit from semantic/hybrid search (OCR/transcript match)."""

    model_config = {"extra": "allow"}

    sha256: str = Field(description="Media sha256 (use with wparchive_get_media_text).")
    score: float = Field(
        description="Cosine similarity of the best matching OCR/transcript chunk."
    )
    kind: str | None = Field(
        default=None, description="Extraction kind: image/pdf/audio (null when unknown)."
    )
    mime: str | None = None
    width: int | None = None
    height: int | None = None
    duration: float | None = None
    extraction_status: str | None = Field(
        default=None,
        description="Sidecar status at search time: ok/empty/error/skipped/not_extracted.",
    )
    snippet: str | None = Field(
        default=None, description="OCR/transcript passage around the query match."
    )
    messages: list[MessageOut] = Field(
        default_factory=list,
        description="Linked archive messages carrying this media (newest first).",
    )
    linked_chats: list[dict[str, Any]] | None = Field(
        default=None,
        description="Distinct chats referencing this media (id/name/jid/kind).",
    )


class SemanticSearchResponse(BaseModel):
    query: str
    mode: str = "semantic"
    model: str
    dimensions: int
    indexed_messages: int
    indexed_at: str | None = None
    page: int
    page_size: int
    count: int
    total: int
    media_total: int = Field(
        default=0,
        description="Number of media (OCR/transcript) hits before pagination.",
    )
    results: list[SemanticMessageOut]
    media_results: list[MediaHitOut] = Field(default_factory=list)


class HybridMessageOut(MessageOut):
    hybrid_score: float = Field(
        description="Reciprocal Rank Fusion score (k=60); higher is better."
    )
    fts_rank: int | None = Field(
        default=None, description="1-based rank in the full-text (FTS5) candidate list."
    )
    semantic_rank: int | None = Field(
        default=None, description="1-based rank in the semantic candidate list."
    )
    semantic_score: float | None = Field(
        default=None, description="Cosine similarity to the query; null when the message is full-text-only."
    )


class HybridSearchResponse(BaseModel):
    query: str
    mode: str = "hybrid"
    semantic_available: bool = Field(
        description="False when the semantic index was unavailable and only full-text ranking was used."
    )
    semantic_error: str | None = Field(
        default=None, description="Reason the semantic list was unavailable (null when available)."
    )
    model: str
    dimensions: int
    indexed_messages: int
    indexed_at: str | None = None
    fts_candidates: int
    semantic_candidates: int
    page: int
    page_size: int
    count: int
    total: int = Field(
        description="Size of the deduplicated merged candidate pool (approximate when candidate-limited)."
    )
    total_approximate: bool = Field(
        description="True when the candidate pool cap may have truncated the result total."
    )
    media_candidates: int = Field(
        default=0,
        description="Number of media (OCR/transcript) hits found by the semantic list.",
    )
    media_total: int = Field(
        default=0,
        description="Number of media (OCR/transcript) hits before pagination.",
    )
    results: list[HybridMessageOut]
    media_results: list[MediaHitOut] = Field(default_factory=list)


class ChatOut(BaseModel):
    model_config = {"extra": "allow"}

    id: int
    jid: str
    name: str | None = None
    kind: str | None = None
    created_at: str | None = None
    n_messages: int | None = None
    last_at: str | None = None


class ChatListResponse(BaseModel):
    count: int
    chats: list[ChatOut]


class ChatMessagesResponse(BaseModel):
    chat: ChatOut
    page: int
    page_size: int
    count: int
    messages: list[MessageOut]


class GetMessagesResponse(BaseModel):
    chat: ChatOut
    requested: int
    count: int
    missing: list[str]
    messages: list[MessageOut]


class ContextMessageOut(MessageOut):
    is_target: bool = False


class ConversationContextResponse(BaseModel):
    chat: ChatOut
    chat_id: int
    msg_id: str
    before: int
    after: int
    count: int
    excluded_kinds: list[str] | None = None
    messages: list[ContextMessageOut]


class MediaOut(BaseModel):
    model_config = {"extra": "allow"}

    sha256: str
    path: str
    mime: str | None = None
    orig_size: int | None = None
    stored_size: int | None = None
    width: int | None = None
    height: int | None = None
    duration: float | None = None
    compressed: int | None = None
    exists: bool | None = None
    ocr_text: str | None = Field(
        default=None,
        description="Extracted OCR/transcript text (null when not extracted).",
    )
    extraction_status: str | None = Field(
        default=None,
        description="Sidecar extraction status: ok/empty/error/skipped/not_extracted.",
    )
    linked_chats: list[dict[str, Any]] | None = Field(
        default=None,
        description="Distinct chats whose messages reference this media (id/name/jid/kind).",
    )


class SenderOut(BaseModel):
    sender_jid: str | None = None
    sender_name: str | None = None
    n_messages: int | None = None


class SenderListResponse(BaseModel):
    count: int
    senders: list[SenderOut]


class MediaStats(BaseModel):
    count: int
    orig_bytes: int
    stored_bytes: int


class StatsResponse(BaseModel):
    messages: int
    chats: int
    deleted_messages: int
    earliest_message: str | None = None
    latest_message: str | None = None
    media: MediaStats
    disk_used_percent: float
    database_bytes: int
    semantic: dict[str, Any] | None = None


class MediaTextResponse(BaseModel):
    model_config = {"extra": "allow"}
    query: str
    mode: str = "media_text"
    built: bool = True
    page: int
    page_size: int
    count: int
    total: int
    results: list[dict[str, Any]]


class MediaTextDetailResponse(BaseModel):
    """wparchive_get_media_text: OCR text + media metadata + linked chats."""

    model_config = {"extra": "allow"}
    sha256: str
    extraction_status: str = Field(
        description="ok/empty/error/skipped, or not_extracted when never processed."
    )
    ocr_text: str | None = Field(
        default=None,
        description="Extracted text (null for error/skipped/not_extracted).",
    )
    extraction: dict[str, Any] | None = None
    hint: str | None = Field(
        default=None,
        description="Actionable next step when the media was not extracted (yet).",
    )
    media: MediaOut
    linked_chats: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Distinct chats whose messages reference this media.",
    )
    messages: list[MessageOut] = Field(
        default_factory=list,
        description="Archive messages referencing this media (newest first).",
    )


class ResolveChatResponse(BaseModel):
    model_config = {"extra": "allow"}
    query: str
    count: int
    matches: list[dict[str, Any]]


class DigestResponse(BaseModel):
    model_config = {"extra": "allow"}
    since: str | None = None
    until: str | None = None
    since_message_id: str | None = None
    chats: list[dict[str, Any]]
    date_from: str | None = None
    date_to: str | None = None
    count: int
    total: int
    truncated: bool
    max_chars: int
    lines: list[str]
    messages: list[dict[str, Any]]
    next_cursor: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Pass back as since_message_id (with the same chat) to read "
            "strictly after the last returned message."
        ),
    )


class ExtractionStatusResponse(BaseModel):
    model_config = {"extra": "allow"}
    path: str
    built: bool
    count: int
    ok: int
    empty: int
    error: int
    skipped: int
    total_chars: int
    by_kind: dict[str, Any]
    updated_at: str | None = None


class TaskOut(BaseModel):
    model_config = {"extra": "allow"}
    id: int
    title: str
    status: str | None = None
    due_date: str | None = None
    due_at: str | None = None
    all_day: int | None = None
    source_chat_id: int | None = None
    source_msg_id: str | None = None
    source_chat_name: str | None = Field(
        default=None,
        description="Name of the source chat (null for manual tasks).",
    )
    source_chat_kind: str | None = Field(
        default=None,
        description="Chat kind of the source chat (group/dm/...; null for manual tasks).",
    )
    source_chat_jid: str | None = Field(
        default=None,
        description="Jid of the source chat (null for manual tasks).",
    )


class TaskListResponse(BaseModel):
    model_config = {"extra": "allow"}
    count: int
    tasks: list[TaskOut]
    built: bool | None = None


class TaskSinceResponse(BaseModel):
    model_config = {"extra": "allow"}
    count: int
    tasks: list[TaskOut]
    days: int | None = None
    window_minutes: int | None = None


class AskResponse(BaseModel):
    """wparchive_ask: extractive answer + ranked evidence (dynamic shape)."""

    model_config = {"extra": "allow"}
    question: str
    mode: str
    methods: list[dict[str, Any]]
    interpretation: dict[str, Any]
    answer: str
    evidence: list[dict[str, Any]]
    counts: dict[str, Any]
    semantic_available: bool | None = None
    generated_at: str | None = None
    generated_at_local: str | None = None
    notes: list[str] = Field(default_factory=list)


class BriefingResponse(BaseModel):
    """wparchive_briefing: Turkish daily/weekly briefing (dynamic shape)."""

    model_config = {"extra": "allow"}
    kind: str
    period: str
    generated_at: str | None = None
    timezone: str | None = None
    date: str | None = None
    range: dict[str, Any]
    messages: dict[str, Any]
    chats: list[dict[str, Any]]
    senders: list[dict[str, Any]]
    media: dict[str, Any]
    tasks: dict[str, Any]
    archive: dict[str, Any]
    semantic: dict[str, Any]
    extraction: dict[str, Any]
    warnings: list[str] = Field(default_factory=list)


class ProfileResponse(BaseModel):
    """wparchive_person_profile / chat_profile / topic_timeline (dynamic shape)."""

    model_config = {"extra": "allow"}
    kind: str
    query: str | None = None
    chat: Any = None
    sender: dict[str, Any] | None = None
    stats: dict[str, Any]
    timeline: list[dict[str, Any]]


def create_mcp_server(store: Store, cfg: Config) -> MCPServer:
    service = ArchiveService(store, cfg)
    mcp = MCPServer(
        "wparchive",
        instructions=(
            "Local, read-only archive of a personal WhatsApp account. Use the "
            "wparchive_* tools to search messages full-text (FTS5), "
            "semantically (local embeddings, for meaning/synonyms; also "
            "surfaces OCR/transcript text of media in media_results) or "
            "hybrid (both merged with Reciprocal Rank Fusion), browse chats, "
            "fetch a "
            "message together with its surrounding conversation context, "
            "fetch media metadata, see the OCR/transcript text extracted "
            "from media (wparchive_get_media_text), view images directly "
            "(wparchive_get_media_content returns an image content block), "
            "resolve fuzzy chat names (wparchive_resolve_chat) and read a "
            "compact what's-new digest (wparchive_digest, cursor-capable). "
            "Higher-level read-only views: wparchive_ask answers Turkish/"
            "English natural-language questions with an extractive answer "
            "plus ranked evidence citations, wparchive_briefing builds a "
            "Turkish daily/weekly what's-new briefing, and "
            "wparchive_person_profile / wparchive_chat_profile / "
            "wparchive_topic_timeline summarize one person, one chat or one "
            "topic over time (counts, breakdowns, chronological timelines). "
            "All tools are read-only; no message can be sent. Message tools "
            "return compact rows by default (view='full' for every field) "
            "and exclude reaction rows unless include_reactions=true. "
            "Timestamps: stored timestamps (sent_at, received_at, "
            "deleted_at) are UTC; the matching *_local fields show the same "
            "instant in the archive's configured local timezone (default "
            "Europe/Istanbul). Date-only filter bounds (YYYY-MM-DD) mean "
            "that local calendar day in the configured timezone; full ISO "
            "timestamps (with offset or Z) are honored exactly. Errors are "
            "JSON objects with error/code/fix telling you which tool to try "
            "next."
        ),
        version="1.0.0",
        log_level="WARNING",
    )

    @mcp.tool(
        name="wparchive_search_messages",
        annotations=READ_ONLY,
        description=(
            "Full-text search archived WhatsApp messages (FTS5, newest/best match "
            "first). Supports chat id or jid, sender jid/name, ISO dates "
            "(YYYY-MM-DD = local calendar day in the archive timezone, or full "
            "ISO timestamps), deleted-only/non-deleted filters and chat kind. "
            "Results carry a short snippet around the matching words. Returns "
            "paginated compact rows (view='full' for every field) plus total "
            "match count; reactions excluded unless include_reactions=true."
        ),
    )
    def wparchive_search_messages(
        q: Annotated[str | None, Field(description="Search words (FTS5). Empty lists all messages.")] = None,
        chat: Annotated[str | int | None, Field(description="Chat id (int) or full jid string.")] = None,
        sender: Annotated[str | None, Field(description="Sender jid or sender name substring.")] = None,
        date_from: Annotated[str | None, Field(description=_DATE_BOUND_DESC % "Start")] = None,
        date_to: Annotated[str | None, Field(description=_DATE_BOUND_DESC % "End")] = None,
        deleted: Annotated[bool | None, Field(description="true only deleted originals, false only non-deleted, omit for all.")] = None,
        kind: DirKind = None,
        msg_kind: MessageKindFilter = None,
        has_media: Annotated[bool | None, Field(description="true only messages with an archived media record, false only without, omit for all.")] = None,
        page: Annotated[int, Field(ge=1, description="1-based page number.")] = 1,
        page_size: Annotated[int, Field(ge=1, le=200, description="Results per page (max 200).")] = 50,
        view: View = "compact",
        include_reactions: IncludeReactions = False,
    ) -> CallToolResult:
        """Search archived messages with filters and pagination."""
        try:
            return _rows_result(SearchResponse, service.search(
                q=q, chat=chat, sender=sender, date_from=date_from, date_to=date_to,
                deleted=deleted, kind=kind, msg_kind=msg_kind, has_media=has_media,
                page=page, page_size=page_size,
                view=view, include_reactions=include_reactions,
            ))
        except ValueError as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_semantic_search",
        annotations=READ_ONLY,
        description=(
            "Semantic (meaning-based) search over archived WhatsApp messages using "
            "local multilingual embeddings. Finds messages with similar meaning even "
            "when they do not contain the exact query words (synonyms, paraphrases, "
            "Turkish/English cross-lingual queries). Also returns media whose indexed "
            "OCR/PDF/transcript text matches (media_results with score, snippet and "
            "the linked messages), so images, PDFs and voice notes are findable by "
            "their content. Supports the same filters as "
            "wparchive_search_messages; results include a cosine similarity score "
            "(higher is better). Compact rows by default (view='full' for every "
            "field); reactions excluded unless include_reactions=true. Requires the "
            "semantic index built by 'wparchive semantic-index'."
        ),
    )
    def wparchive_semantic_search(
        q: Annotated[str, Field(min_length=1, description="Natural-language query (meaning/intent, not just keywords).")],
        chat: Annotated[str | int | None, Field(description="Chat id (int) or full jid string.")] = None,
        sender: Annotated[str | None, Field(description="Sender jid or sender name substring.")] = None,
        date_from: Annotated[str | None, Field(description=_DATE_BOUND_DESC % "Start")] = None,
        date_to: Annotated[str | None, Field(description=_DATE_BOUND_DESC % "End")] = None,
        deleted: Annotated[bool | None, Field(description="true only deleted originals, false only non-deleted, omit for all.")] = None,
        kind: DirKind = None,
        msg_kind: MessageKindFilter = None,
        has_media: Annotated[bool | None, Field(description="true only messages with an archived media record, false only without, omit for all.")] = None,
        min_score: Annotated[float | None, Field(description="Minimum cosine similarity score (omit for config default).")] = None,
        page: Annotated[int, Field(ge=1, description="1-based page number.")] = 1,
        page_size: Annotated[int, Field(ge=1, le=200, description="Results per page (max 200).")] = 50,
        view: View = "compact",
        include_reactions: IncludeReactions = False,
    ) -> CallToolResult:
        """Search archived messages by meaning using local embeddings."""
        try:
            return _rows_result(SemanticSearchResponse, service.semantic_search(
                q=q, chat=chat, sender=sender, date_from=date_from, date_to=date_to,
                deleted=deleted, kind=kind, msg_kind=msg_kind, has_media=has_media,
                page=page, page_size=page_size, min_score=min_score,
                view=view, include_reactions=include_reactions,
            ))
        except (SemanticUnavailable, LookupError, ValueError) as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_hybrid_search",
        annotations=READ_ONLY,
        description=(
            "Hybrid search over archived WhatsApp messages: full-text (FTS5 bm25) "
            "and semantic (local embedding) rankings merged with Reciprocal Rank "
            "Fusion, so both exact word matches and meaning matches surface in "
            "one list. Media whose indexed OCR/PDF/transcript text matches joins "
            "the semantic list through its linked message and is also reported in "
            "media_results (score, OCR snippet, linked messages). Same filters as "
            "wparchive_search_messages; results include "
            "a snippet around the match. Date-only bounds (YYYY-MM-DD) mean the "
            "local calendar day in the archive timezone, full ISO timestamps are "
            "honored exactly. Compact rows by default (view='full' for every "
            "field); reactions excluded unless include_reactions=true. When the "
            "semantic index is unavailable the tool degrades gracefully to "
            "full-text-only ranking with semantic_available=false."
        ),
    )
    def wparchive_hybrid_search(
        q: Annotated[str, Field(min_length=1, description="Search words and/or natural-language query.")],
        chat: Annotated[str | int | None, Field(description="Chat id (int) or full jid string.")] = None,
        sender: Annotated[str | None, Field(description="Sender jid or sender name substring.")] = None,
        date_from: Annotated[str | None, Field(description=_DATE_BOUND_DESC % "Start")] = None,
        date_to: Annotated[str | None, Field(description=_DATE_BOUND_DESC % "End")] = None,
        deleted: Annotated[bool | None, Field(description="true only deleted originals, false only non-deleted, omit for all.")] = None,
        kind: DirKind = None,
        msg_kind: MessageKindFilter = None,
        has_media: Annotated[bool | None, Field(description="true only messages with an archived media record, false only without, omit for all.")] = None,
        min_score: Annotated[float | None, Field(description="Minimum cosine similarity for the semantic candidate list (omit for config default).")] = None,
        page: Annotated[int, Field(ge=1, description="1-based page number.")] = 1,
        page_size: Annotated[int, Field(ge=1, le=200, description="Results per page (max 200).")] = 50,
        view: View = "compact",
        include_reactions: IncludeReactions = False,
    ) -> CallToolResult:
        """Search archived messages with FTS5 + semantic ranking fused (RRF)."""
        try:
            return _rows_result(HybridSearchResponse, service.hybrid_search(
                q=q, chat=chat, sender=sender, date_from=date_from, date_to=date_to,
                deleted=deleted, kind=kind, msg_kind=msg_kind, has_media=has_media,
                page=page, page_size=page_size, min_score=min_score,
                view=view, include_reactions=include_reactions,
            ))
        except (SemanticUnavailable, ValueError, LookupError) as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_recent_messages",
        annotations=READ_ONLY,
        description=(
            "Return the newest archived messages, optionally filtered by chat kind. "
            "Compact rows by default (view='full' for every field); reactions "
            "excluded unless include_reactions=true."
        ),
    )
    def wparchive_recent_messages(
        limit: Annotated[int, Field(ge=1, le=200, description="Maximum number of messages.")] = 60,
        kind: DirKind = None,
        msg_kind: MessageKindFilter = None,
        has_media: Annotated[bool | None, Field(description="true only messages with an archived media record, false only without, omit for all.")] = None,
        view: View = "compact",
        include_reactions: IncludeReactions = False,
    ) -> CallToolResult:
        """Return the most recent archived messages."""
        try:
            return _rows_result(RecentResponse, service.recent(
                limit=limit, kind=kind, msg_kind=msg_kind, has_media=has_media,
                view=view, include_reactions=include_reactions,
            ))
        except ValueError as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_list_chats",
        annotations=READ_ONLY,
        description=(
            "List archived chats with id, jid, name, kind, message count and last "
            "message time. Use this to discover chat ids/jids for other tools, or "
            "wparchive_resolve_chat to match a fuzzy name."
        ),
    )
    def wparchive_list_chats(kind: DirKind = None) -> ChatListResponse:
        """List archived chats, optionally filtered by kind."""
        return ChatListResponse(**service.list_chats(kind=kind))

    @mcp.tool(
        name="wparchive_get_chat_messages",
        annotations=READ_ONLY,
        description=(
            "Get one page of a chat's messages. Page 1 returns the newest page_size "
            "messages in ascending chronological order; higher pages walk back in "
            "time. Includes deleted originals when archived. Compact rows by "
            "default (view='full' for every field); reactions excluded unless "
            "include_reactions=true."
        ),
    )
    def wparchive_get_chat_messages(
        chat_id: Annotated[int, Field(description="Numeric chat id from wparchive_list_chats.")],
        page: Annotated[int, Field(ge=1, description="1-based page number (1=newest page).")] = 1,
        page_size: Annotated[int, Field(ge=1, le=200, description="Messages per page (max 200).")] = 50,
        msg_kind: MessageKindFilter = None,
        has_media: Annotated[bool | None, Field(description="true only messages with an archived media record, false only without, omit for all.")] = None,
        view: View = "compact",
        include_reactions: IncludeReactions = False,
    ) -> CallToolResult:
        """Fetch a page of messages from one chat."""
        try:
            return _rows_result(ChatMessagesResponse, service.get_chat_messages(
                chat_id=chat_id, page=page, page_size=page_size,
                msg_kind=msg_kind, has_media=has_media,
                view=view, include_reactions=include_reactions,
            ))
        except LookupError as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_get_message",
        annotations=READ_ONLY,
        description=(
            "Get one message by chat id and msg_id, including deletion flags, "
            "media record metadata if attached, plus ocr_text and "
            "extraction_status from the extraction sidecar and linked_chats "
            "(group vs DM) for the attached media. view='compact' (default) "
            "returns the compact field subset."
        ),
    )
    def wparchive_get_message(
        chat_id: Annotated[int, Field(description="Numeric chat id.")],
        msg_id: Annotated[str, Field(description="WhatsApp message id (msg_id column).")],
        view: View = "compact",
    ) -> CallToolResult:
        """Fetch a single message with its media metadata."""
        try:
            return _rows_result(
                MessageOut,
                service.get_message(chat_id, msg_id, view=view),
            )
        except LookupError as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_get_messages",
        annotations=READ_ONLY,
        description=(
            "Batch fetch several messages of one chat by msg_id list, returned in "
            "the requested order; ids that do not exist are reported in "
            "'missing'. Same enrichment and views as wparchive_get_message "
            "(compact by default; reactions only when their ids are requested)."
        ),
    )
    def wparchive_get_messages(
        chat_id: Annotated[int, Field(description="Numeric chat id.")],
        msg_ids: Annotated[list[str], Field(
            min_length=1, max_length=MAX_BATCH_MSG_IDS,
            description="Message ids (msg_id column), in the order results are returned.",
        )],
        view: View = "compact",
    ) -> CallToolResult:
        """Fetch multiple messages of one chat in one call."""
        try:
            return _rows_result(GetMessagesResponse, service.get_messages(
                chat_id, msg_ids, view=view,
            ))
        except (LookupError, ValueError) as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_get_conversation_context",
        annotations=READ_ONLY,
        description=(
            "Get one message plus the messages immediately before and after "
            "it: a chronological context window around a single message. "
            "Returns chat metadata, the effective before/after counts and the "
            "window messages, with the target message marked is_target=true. "
            "Reaction rows are excluded from the window by default "
            "(include_reactions=true keeps them; exclude_kinds lists further "
            "kinds to drop, e.g. ['reaction']). Compact rows by default "
            "(view='full' for every field). before/after are clamped to 0-50."
        ),
    )
    def wparchive_get_conversation_context(
        chat_id: Annotated[int, Field(description="Numeric chat id from wparchive_list_chats.")],
        msg_id: Annotated[str, Field(description="WhatsApp message id (msg_id column) of the target message.")],
        before: Annotated[int, Field(description="How many messages before the target to include (clamped to 0-50).")] = 10,
        after: Annotated[int, Field(description="How many messages after the target to include (clamped to 0-50).")] = 10,
        view: View = "compact",
        include_reactions: IncludeReactions = False,
        exclude_kinds: MessageKindFilter = None,
    ) -> CallToolResult:
        """Fetch a message with its surrounding conversation context."""
        try:
            return _rows_result(ConversationContextResponse, service.get_conversation_context(
                chat_id=chat_id, msg_id=msg_id, before=before, after=after,
                view=view, include_reactions=include_reactions,
                exclude_kinds=exclude_kinds,
            ))
        except LookupError as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_resolve_chat",
        annotations=READ_ONLY,
        description=(
            "Resolve a fuzzy chat reference (name, jid or id) to archived chat "
            "ids: case-insensitive, Turkish-aware (I/ı/İ), multi-token matching "
            "with ranked candidates including id, name, jid, kind, message "
            "count, last message time and the most recent sender. Nameless "
            "chats display their jid. Use the returned id in other tools; "
            "raises chat_not_found with a fix hint when nothing matches."
        ),
    )
    def wparchive_resolve_chat(
        query: Annotated[str, Field(min_length=1, description="Chat name (possibly partial/multi-token), jid or numeric id.")],
        limit: Annotated[int, Field(ge=1, le=20, description="Maximum ranked matches to return.")] = 8,
    ) -> ResolveChatResponse:
        """Fuzzy-resolve a chat name/jid/id to archived chats."""
        try:
            return ResolveChatResponse(**service.resolve_chat(query, limit=limit))
        except (LookupError, ValueError) as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_get_media",
        annotations=READ_ONLY,
        description=(
            "Look up an archived media record by sha256: local file path, mime, "
            "sizes/dimensions/duration, compression flag and whether the file "
            "exists; plus ocr_text/extraction_status from the extraction sidecar "
            "and linked_chats (group vs DM) from the messages referencing it."
        ),
    )
    def wparchive_get_media(
        sha256: Annotated[str, Field(description="64-character lowercase hex sha256.")],
    ) -> MediaOut:
        """Fetch metadata for an archived media file."""
        try:
            return MediaOut(**service.get_media(sha256))
        except LookupError as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_get_media_text",
        annotations=READ_ONLY,
        description=(
            "Get the extracted text (OCR from images, text layer of PDFs, "
            "whisper transcripts of voice notes) for one media sha256, with the "
            "media metadata, extraction status (ok/empty/error/skipped or "
            "not_extracted with an actionable hint), the linked chats "
            "(group vs DM) and the archive messages referencing it. Read-only "
            "over the main DB and the sidecar extract index."
        ),
    )
    def wparchive_get_media_text(
        sha256: Annotated[str, Field(description="64-character lowercase hex sha256 (media_sha256 of a message).")],
    ) -> MediaTextDetailResponse:
        """Return extracted/OCR text and metadata for one media file."""
        try:
            return MediaTextDetailResponse(**service.get_media_text(sha256))
        except (LookupError, ValueError) as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_get_media_content",
        annotations=READ_ONLY,
        description=(
            "Read an archived image and return it as a real MCP image content "
            "block (base64 + mime type), so vision-capable clients can actually "
            "see photos, tables and charts. Images only: the longest side is "
            "resized to at most max_px (default 1200, never upscaled) and the "
            "encoded payload is kept bounded. Clear errors for audio/video/"
            "documents, missing files or unknown sha256; a JSON metadata block "
            "(width/height/bytes/linked_chats/ocr_text) travels beside the image."
        ),
    )
    def wparchive_get_media_content(
        sha256: Annotated[str, Field(description="64-character lowercase hex sha256 (media_sha256 of a message).")],
        max_px: Annotated[int | None, Field(
            ge=MIN_MEDIA_MAX_PX, le=MAX_MEDIA_MAX_PX,
            description=(
                "Longest-side pixel bound after resize (never upscaled); "
                f"default {DEFAULT_MEDIA_MAX_PX}."
            ),
        )] = None,
    ) -> CallToolResult:
        """Return one archived image as an MCP image content block."""
        try:
            content = service.get_media_content(sha256, max_px=max_px)
        except (LookupError, ValueError) as exc:
            raise _tool_error(exc) from exc
        meta = {k: v for k, v in content.items() if k != "data"}
        return CallToolResult(
            content=[
                ImageContent(
                    type="image",
                    data=content["data"],
                    mime_type=content["mime_type"],
                ),
                TextContent(
                    type="text",
                    text=json.dumps(meta, ensure_ascii=False),
                ),
            ],
        )

    @mcp.tool(
        name="wparchive_list_senders",
        annotations=READ_ONLY,
        description="List distinct message senders with their message counts.",
    )
    def wparchive_list_senders(
        limit: Annotated[int, Field(ge=1, le=1000, description="Maximum senders to return.")] = 300,
    ) -> SenderListResponse:
        """List message senders ordered by message count."""
        return SenderListResponse(**service.list_senders(limit=limit))

    @mcp.tool(
        name="wparchive_digest",
        annotations=READ_ONLY,
        description=(
            "Compact 'what's new' digest: one-line summaries of messages since "
            "a timestamp/date (YYYY-MM-DD = local calendar day in the archive "
            "timezone, or full ISO), filtered by chats (ids, jids or fuzzy "
            "names via wparchive_resolve_chat) and message kinds. Reactions and "
            "empty system rows are excluded by default. Supports a cursor: pass "
            "since_message_id (with the single chat that contains it) to get "
            "the messages strictly after it - use next_cursor from a previous "
            "call to continue reading. Returns lines, compact message rows, "
            "total/truncated flags and the next cursor. Read-only."
        ),
    )
    def wparchive_digest(
        since: Annotated[str | None, Field(description=_DATE_BOUND_DESC % "Lower")] = None,
        until: Annotated[str | None, Field(description=_DATE_BOUND_DESC % "Upper")] = None,
        chat: Annotated[str | int | None, Field(description="Single chat: id, jid or fuzzy name.")] = None,
        chats: Annotated[list[str | int] | None, Field(description="Several chats (ids, jids or fuzzy names).")] = None,
        kinds: MessageKindFilter = None,
        max_chars: Annotated[int, Field(ge=100, le=100000, description="Line budget in characters (default 4000).")] = 4000,
        include_reactions: IncludeReactions = False,
        since_message_id: Annotated[str | None, Field(description="Cursor: return messages strictly after this msg_id (requires exactly one chat).")] = None,
        limit: Annotated[int, Field(ge=1, le=500, description="Maximum messages fetched (default 200).")] = 200,
    ) -> DigestResponse:
        """Summarize new messages since a time or cursor."""
        try:
            return DigestResponse(**service.digest(
                since=since, chat=chat, chats=chats, kinds=kinds,
                max_chars=max_chars, include_reactions=include_reactions,
                until=until, since_message_id=since_message_id, limit=limit,
            ))
        except (LookupError, ValueError) as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_stats",
        annotations=READ_ONLY,
        description=(
            "Archive statistics: message/chat/deleted counts, earliest/latest "
            "message timestamps, media storage totals, disk usage and database size."
        ),
    )
    def wparchive_stats() -> StatsResponse:
        """Return archive health and size statistics."""
        return StatsResponse(**service.stats())

    @mcp.tool(
        name="wparchive_search_media_text",
        annotations=READ_ONLY,
        description=(
            "Full-text search over locally extracted media content: OCR text from "
            "images, text from PDF documents and transcripts of voice/audio messages "
            "(sidecar extract index) - plus message captions with the same "
            "Turkish-aware matching, so an image is found by its caption even when "
            "the OCR text is missing or garbled. Each result reports "
            "match_sources (ocr/caption), a snippet around the match, media "
            "metadata and linked_chats; attached archive messages are included. "
            "Case-insensitive substring match; read-only."
        ),
    )
    def wparchive_search_media_text(
        q: Annotated[str, Field(min_length=1, description="Words/phrase to find in OCR, PDF, transcript text or media captions.")],
        page: Annotated[int, Field(ge=1, description="1-based page number.")] = 1,
        page_size: Annotated[int, Field(ge=1, le=200, description="Results per page (max 200).")] = 50,
    ) -> MediaTextResponse:
        """Search OCR/PDF/transcript text and media captions."""
        try:
            return MediaTextResponse(**service.search_media_text(q, page=page, page_size=page_size))
        except ValueError as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_extraction_status",
        annotations=READ_ONLY,
        description="Status of the local OCR/PDF/audio-transcription sidecar index (counts by status/kind, total chars).",
    )
    def wparchive_extraction_status() -> ExtractionStatusResponse:
        """Return extraction index status."""
        return ExtractionStatusResponse(**service.extraction_status())

    @mcp.tool(
        name="wparchive_list_tasks",
        annotations=READ_ONLY,
        description=(
            "List tasks extracted from archive messages (and manually added tasks) "
            "from the sidecar task store. Filter by status (pending/done/dismissed, "
            "omit status for all) and substring search. Each task carries "
            "source_chat_id/name/kind/jid so DM-only flows can filter group tasks."
        ),
    )
    def wparchive_list_tasks(
        status: Annotated[Literal["pending", "done", "dismissed"] | None, Field(description="Task status filter; omit for all statuses.")] = "pending",
        search: Annotated[str | None, Field(description="Optional text search in task title/details.")] = None,
        limit: Annotated[int, Field(ge=1, le=1000, description="Maximum tasks to return.")] = 100,
        offset: Annotated[int, Field(ge=0, description="Pagination offset.")] = 0,
    ) -> TaskListResponse:
        """List extracted/manual tasks with optional filters."""
        try:
            return TaskListResponse(**service.list_tasks(status=status, search=search, limit=limit, offset=offset))
        except ValueError as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_upcoming_tasks",
        annotations=READ_ONLY,
        description=(
            "Pending tasks due within the next N days (optionally including "
            "overdue/undated tasks). Tasks carry source_chat_id/name/kind/jid "
            "for DM-vs-group filtering."
        ),
    )
    def wparchive_upcoming_tasks(
        days: Annotated[int, Field(ge=1, le=365, description="Look-ahead window in days.")] = 7,
        include_overdue: Annotated[bool, Field(description="Include pending tasks whose due date already passed.")] = True,
        include_undated: Annotated[bool, Field(description="Include pending tasks with no due date/time.")] = False,
    ) -> TaskSinceResponse:
        """Return upcoming pending tasks."""
        return TaskSinceResponse(**service.upcoming_tasks(
            days=days, include_overdue=include_overdue, include_undated=include_undated,
        ))

    @mcp.tool(
        name="wparchive_due_tasks",
        annotations=READ_ONLY,
        description=(
            "Pending tasks whose reminder window includes the current time "
            "(window in minutes ahead, 7 days overdue). Tasks carry "
            "source_chat_id/name/kind/jid for DM-vs-group filtering."
        ),
    )
    def wparchive_due_tasks(
        window_minutes: Annotated[int, Field(ge=1, le=1440, description="Minutes ahead to include as due now.")] = 60,
    ) -> TaskSinceResponse:
        """Return tasks currently due for a reminder."""
        return TaskSinceResponse(**service.due_tasks(window_minutes=window_minutes))

    @mcp.tool(
        name="wparchive_task_stats",
        annotations=READ_ONLY,
        description="Task store statistics: counts by status, overdue pending count and last extraction time.",
    )
    def wparchive_task_stats() -> dict[str, Any]:
        """Return task store statistics."""
        return service.task_stats()

    @mcp.tool(
        name="wparchive_ask",
        annotations=READ_ONLY,
        structured_output=True,
        description=(
            "Ask a Turkish/English natural-language question about the archive "
            "and get a short extractive answer built ONLY from returned "
            "evidence (deterministic rules, no LLM, no invented facts). "
            "Parses relative/absolute dates ('bugün', 'dün', 'bu hafta', "
            "'geçen ay', '3 gün önce', '2026-12-14', '14 aralık 2026'), topic "
            "keywords, question type (who/what/when/count ...), media words "
            "('fotoğraf', 'video', 'ses', 'belge') and task intent ('görev', "
            "'hatırlatma'), then falls back across hybrid search, FTS, media "
            "text (captions/OCR/transcripts) and task search until something "
            "matches. Returns the parsed interpretation (keywords, date "
            "window, detected chat), the retrieval mode/methods, ranked "
            "evidence citations (messages/media/tasks) capped at max_evidence "
            "and notes about relaxations. Read-only."
        ),
    )
    def wparchive_ask(
        question: Annotated[str, Field(min_length=1, description="Natural-language question (Turkish or English).")],
        chat: Annotated[str | int | None, Field(description="Optional chat filter: id, jid or name.")] = None,
        kind: DirKind = None,
        msg_kind: MessageKindFilter = None,
        sender: Annotated[str | None, Field(description="Optional sender jid or name filter.")] = None,
        max_evidence: Annotated[int, Field(ge=1, le=20, description="Maximum evidence citations (1-20, default 8).")] = 8,
        include_deleted: Annotated[bool, Field(description="true keeps deleted originals eligible (excluded by default).")] = False,
    ) -> CallToolResult:
        """Answer a natural-language question from the archive."""
        try:
            return _rows_result(AskResponse, ask(
                service, question, chat=chat, kind=kind, msg_kind=msg_kind,
                sender=sender, max_evidence=max_evidence,
                include_deleted=include_deleted,
            ))
        except (SemanticUnavailable, LookupError, ValueError) as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_briefing",
        annotations=READ_ONLY,
        structured_output=True,
        description=(
            "Build a Turkish daily/weekly briefing for one local calendar day "
            "(daily) or ISO week Monday-Sunday (weekly): message totals per "
            "chat and sender, media counts, tasks due/overdue/new, archive "
            "health (semantic index, extraction sidecar) and Turkish "
            "freshness warnings. Deterministic template work over read-only "
            "queries (digest/stats/tasks) - no LLM, nothing is saved. Use the "
            "optional date anchor (YYYY-MM-DD, default: today) and timezone "
            "override (default: configured archive timezone)."
        ),
    )
    def wparchive_briefing(
        period: Annotated[Literal["daily", "weekly"], Field(description="'daily' (one local day) or 'weekly' (the ISO week containing the anchor date).")] = "daily",
        date: Annotated[str | None, Field(description="Anchor date YYYY-MM-DD (default: today in the timezone).")] = None,
        timezone: Annotated[str | None, Field(description="IANA timezone name overriding the configured archive timezone.")] = None,
    ) -> CallToolResult:
        """Build a Turkish daily/weekly briefing (read-only, not saved)."""
        try:
            return _rows_result(BriefingResponse, build_briefing(
                service, period, date=date, timezone=timezone,
            ))
        except (LookupError, ValueError) as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_person_profile",
        annotations=READ_ONLY,
        structured_output=True,
        description=(
            "Extractive profile + timeline for one person (no LLM): fuzzy "
            "Turkish-aware name/jid match (ALİ/ali/Ali match), exact totals "
            "(messages/media/deleted), per-chat breakdown, first/last "
            "activity and a chronological timeline of the most recent "
            "messages. Raises sender_not_found / ambiguous_sender with "
            "candidate lists; use wparchive_list_senders to browse names. "
            "Read-only."
        ),
    )
    def wparchive_person_profile(
        sender_query: Annotated[str, Field(min_length=1, description="Person name (full or part, Turkish fold aware) or a jid.")],
        limit: Annotated[int, Field(ge=1, le=200, description="Timeline cap: most recent messages rendered chronologically.")] = 50,
        timezone: Annotated[str | None, Field(description="IANA timezone name overriding the configured archive timezone.")] = None,
    ) -> CallToolResult:
        """Profile and timeline for one person."""
        try:
            return _rows_result(ProfileResponse, person_profile(
                service, sender_query, limit=limit, timezone=timezone,
            ))
        except (LookupError, ValueError) as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_chat_profile",
        annotations=READ_ONLY,
        structured_output=True,
        description=(
            "Extractive profile + timeline for one chat (no LLM): fuzzy "
            "resolve of name/jid/id, exact totals (messages/media/deleted), "
            "participants aggregated over the most recent messages, "
            "first/last activity and a chronological timeline. Raises "
            "chat_not_found / ambiguous_chat with alternatives; use "
            "wparchive_list_chats or wparchive_resolve_chat to browse chats. "
            "Read-only."
        ),
    )
    def wparchive_chat_profile(
        chat_query: Annotated[str, Field(min_length=1, description="Chat name (possibly partial), jid or numeric id.")],
        limit: Annotated[int, Field(ge=1, le=200, description="Timeline cap: most recent messages rendered chronologically.")] = 50,
        timezone: Annotated[str | None, Field(description="IANA timezone name overriding the configured archive timezone.")] = None,
    ) -> CallToolResult:
        """Profile and timeline for one chat."""
        try:
            return _rows_result(ProfileResponse, chat_profile(
                service, chat_query, limit=limit, timezone=timezone,
            ))
        except (LookupError, ValueError) as exc:
            raise _tool_error(exc) from exc

    @mcp.tool(
        name="wparchive_topic_timeline",
        annotations=READ_ONLY,
        structured_output=True,
        description=(
            "Chronological timeline of messages matching topic keywords (no "
            "LLM): keywords are AND-combined by full-text search, the most "
            "relevant matches are fetched, merged and sorted by time, and "
            "the most recent ones are returned with snippets (stats reports "
            "whether the pool covered every match). Optionally narrow to one "
            "chat id or exact jid. Read-only."
        ),
    )
    def wparchive_topic_timeline(
        keywords: Annotated[str | list[str], Field(min_length=1, description="Topic words: one phrase ('sınav tarihi') or a list of words (AND-combined).")],
        limit: Annotated[int, Field(ge=1, le=200, description="Maximum timeline events (most recent kept).")] = 50,
        timezone: Annotated[str | None, Field(description="IANA timezone name overriding the configured archive timezone.")] = None,
        chat: Annotated[str | int | None, Field(description="Optional chat filter: id or exact jid.")] = None,
    ) -> CallToolResult:
        """Chronological timeline for topic keywords."""
        try:
            return _rows_result(ProfileResponse, topic_timeline(
                service, keywords, limit=limit, timezone=timezone, chat=chat,
            ))
        except (LookupError, ValueError) as exc:
            raise _tool_error(exc) from exc

    # Kept so run_mcp() can close a lazily started embedding server on exit.
    try:
        mcp._wparchive_service = service  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    return mcp


def run_mcp(cfg: Config, store: Store, transport: str = "stdio",
            host: str | None = None, port: int | None = None) -> None:
    server = create_mcp_server(store, cfg)
    try:
        if transport == "streamable-http":
            bind_host = host or cfg.mcp.host
            bind_port = port or cfg.mcp.port
            validate_api_binding(bind_host, cfg.api.token, "MCP HTTP")
            app = server.streamable_http_app(host=bind_host)
            if cfg.api.token:
                app = TokenAuthMiddleware(
                    app, cfg.api.token, allow_cookie=False, allow_query_cookie=False
                )
            import uvicorn

            uvicorn.run(app, host=bind_host, port=bind_port, log_level="warning")
        else:
            server.run(transport="stdio")
    finally:
        svc = getattr(server, "_wparchive_service", None)
        if svc is not None:
            svc.close()
