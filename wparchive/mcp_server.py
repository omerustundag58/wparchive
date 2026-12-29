"""MCP (Model Context Protocol) server exposing the archive read-only.

Uses the Python MCP SDK v2 (``mcp.server.mcpserver.MCPServer``). Tools are
prefixed with ``wparchive_`` and carry read-only annotations; none of them
can modify the database, media files, or WhatsApp state.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from .auth import TokenAuthMiddleware, validate_api_binding
from .config import Config
from .semantic import SemanticUnavailable
from .service import ArchiveService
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
DirKind = Annotated[
    Kind,
    Field(description="Chat kind filter: group, dm, channel, status or other."),
]

_DATE_BOUND_DESC = (
    "%s bound: YYYY-MM-DD means that local calendar day in the archive's "
    "configured timezone (default Europe/Istanbul); full ISO timestamps with "
    "offset or Z are honored exactly; naive ISO timestamps use the local timezone."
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
    results: list[SemanticMessageOut]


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
    results: list[HybridMessageOut]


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


class ContextMessageOut(MessageOut):
    is_target: bool = False


class ConversationContextResponse(BaseModel):
    chat: ChatOut
    chat_id: int
    msg_id: str
    before: int
    after: int
    count: int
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


def create_mcp_server(store: Store, cfg: Config) -> MCPServer:
    service = ArchiveService(store, cfg)
    mcp = MCPServer(
        "wparchive",
        instructions=(
            "Local, read-only archive of a personal WhatsApp account. Use the "
            "wparchive_* tools to search messages full-text (FTS5), "
            "semantically (local embeddings, for meaning/synonyms) or hybrid "
            "(both merged with Reciprocal Rank Fusion), browse chats, fetch a "
            "message together with its surrounding conversation context, "
            "fetch media metadata and inspect archive statistics. All tools "
            "are read-only; no message can be sent. Timestamps: stored "
            "timestamps (sent_at, received_at, deleted_at) are UTC; the "
            "matching *_local fields show the same instant in the archive's "
            "configured local timezone (default Europe/Istanbul). Date-only "
            "filter bounds (YYYY-MM-DD) mean that local calendar day in the "
            "configured timezone; full ISO timestamps (with offset or Z) are "
            "honored exactly."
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
            "Returns paginated results plus total match count."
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
        msg_kind: Annotated[MessageKind | None, Field(description="Message kind: text, audio (voice), document, media (image+video+sticker), image, video, sticker, reaction, poll, location, contact or other.")] = None,
        has_media: Annotated[bool | None, Field(description="true only messages with an archived media record, false only without, omit for all.")] = None,
        page: Annotated[int, Field(ge=1, description="1-based page number.")] = 1,
        page_size: Annotated[int, Field(ge=1, le=200, description="Results per page (max 200).")] = 50,
    ) -> SearchResponse:
        """Search archived messages with filters and pagination."""
        try:
            return SearchResponse(**service.search(
                q=q, chat=chat, sender=sender, date_from=date_from, date_to=date_to,
                deleted=deleted, kind=kind, msg_kind=msg_kind, has_media=has_media,
                page=page, page_size=page_size,
            ))
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        name="wparchive_semantic_search",
        annotations=READ_ONLY,
        description=(
            "Semantic (meaning-based) search over archived WhatsApp messages using "
            "local multilingual embeddings. Finds messages with similar meaning even "
            "when they do not contain the exact query words (synonyms, paraphrases, "
            "Turkish/English cross-lingual queries). Supports the same filters as "
            "wparchive_search_messages; results include a cosine similarity score "
            "(higher is better). Requires the semantic index built by "
            "'wparchive semantic-index'."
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
        msg_kind: Annotated[MessageKind | None, Field(description="Message kind filter.")] = None,
        has_media: Annotated[bool | None, Field(description="true only messages with an archived media record, false only without, omit for all.")] = None,
        min_score: Annotated[float | None, Field(description="Minimum cosine similarity score (omit for config default).")] = None,
        page: Annotated[int, Field(ge=1, description="1-based page number.")] = 1,
        page_size: Annotated[int, Field(ge=1, le=200, description="Results per page (max 200).")] = 50,
    ) -> SemanticSearchResponse:
        """Search archived messages by meaning using local embeddings."""
        try:
            return SemanticSearchResponse(**service.semantic_search(
                q=q, chat=chat, sender=sender, date_from=date_from, date_to=date_to,
                deleted=deleted, kind=kind, msg_kind=msg_kind, has_media=has_media,
                page=page, page_size=page_size, min_score=min_score,
            ))
        except (SemanticUnavailable, LookupError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        name="wparchive_hybrid_search",
        annotations=READ_ONLY,
        description=(
            "Hybrid search over archived WhatsApp messages: full-text (FTS5 bm25) "
            "and semantic (local embedding) rankings merged with Reciprocal Rank "
            "Fusion, so both exact word matches and meaning matches surface in "
            "one list. Same filters as wparchive_search_messages; date-only "
            "bounds (YYYY-MM-DD) mean the local calendar day in the archive "
            "timezone, full ISO timestamps are honored exactly. When the "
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
        msg_kind: Annotated[MessageKind | None, Field(description="Message kind filter.")] = None,
        has_media: Annotated[bool | None, Field(description="true only messages with an archived media record, false only without, omit for all.")] = None,
        min_score: Annotated[float | None, Field(description="Minimum cosine similarity for the semantic candidate list (omit for config default).")] = None,
        page: Annotated[int, Field(ge=1, description="1-based page number.")] = 1,
        page_size: Annotated[int, Field(ge=1, le=200, description="Results per page (max 200).")] = 50,
    ) -> HybridSearchResponse:
        """Search archived messages with FTS5 + semantic ranking fused (RRF)."""
        try:
            return HybridSearchResponse(**service.hybrid_search(
                q=q, chat=chat, sender=sender, date_from=date_from, date_to=date_to,
                deleted=deleted, kind=kind, msg_kind=msg_kind, has_media=has_media,
                page=page, page_size=page_size, min_score=min_score,
            ))
        except (SemanticUnavailable, ValueError, LookupError) as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        name="wparchive_recent_messages",
        annotations=READ_ONLY,
        description="Return the newest archived messages, optionally filtered by chat kind.",
    )
    def wparchive_recent_messages(
        limit: Annotated[int, Field(ge=1, le=200, description="Maximum number of messages.")] = 60,
        kind: DirKind = None,
        msg_kind: Annotated[MessageKind | None, Field(description="Message kind: text, audio (voice), document, media (image+video+sticker), image, video, sticker, reaction, poll, location, contact or other.")] = None,
        has_media: Annotated[bool | None, Field(description="true only messages with an archived media record, false only without, omit for all.")] = None,
    ) -> RecentResponse:
        """Return the most recent archived messages."""
        return RecentResponse(**service.recent(
            limit=limit, kind=kind, msg_kind=msg_kind, has_media=has_media,
        ))

    @mcp.tool(
        name="wparchive_list_chats",
        annotations=READ_ONLY,
        description=(
            "List archived chats with id, jid, name, kind, message count and last "
            "message time. Use this to discover chat ids/jids for other tools."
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
            "time. Includes deleted originals when archived."
        ),
    )
    def wparchive_get_chat_messages(
        chat_id: Annotated[int, Field(description="Numeric chat id from wparchive_list_chats.")],
        page: Annotated[int, Field(ge=1, description="1-based page number (1=newest page).")] = 1,
        page_size: Annotated[int, Field(ge=1, le=200, description="Messages per page (max 200).")] = 50,
        msg_kind: Annotated[MessageKind | None, Field(description="Message kind: text, audio (voice), document, media (image+video+sticker), image, video, sticker, reaction, poll, location, contact or other.")] = None,
        has_media: Annotated[bool | None, Field(description="true only messages with an archived media record, false only without, omit for all.")] = None,
    ) -> ChatMessagesResponse:
        """Fetch a page of messages from one chat."""
        try:
            return ChatMessagesResponse(**service.get_chat_messages(
                chat_id=chat_id, page=page, page_size=page_size,
                msg_kind=msg_kind, has_media=has_media,
            ))
        except LookupError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        name="wparchive_get_message",
        annotations=READ_ONLY,
        description=(
            "Get one message by chat id and msg_id, including deletion flags and "
            "media record metadata if attached."
        ),
    )
    def wparchive_get_message(
        chat_id: Annotated[int, Field(description="Numeric chat id.")],
        msg_id: Annotated[str, Field(description="WhatsApp message id (msg_id column).")],
    ) -> MessageOut:
        """Fetch a single message with its media metadata."""
        try:
            return MessageOut(**service.get_message(chat_id, msg_id))
        except LookupError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        name="wparchive_get_conversation_context",
        annotations=READ_ONLY,
        description=(
            "Get one message plus the messages immediately before and after "
            "it: a chronological context window around a single message. "
            "Returns chat metadata, the effective before/after counts and the "
            "window messages, with the target message marked is_target=true. "
            "before/after are clamped to 0-50."
        ),
    )
    def wparchive_get_conversation_context(
        chat_id: Annotated[int, Field(description="Numeric chat id from wparchive_list_chats.")],
        msg_id: Annotated[str, Field(description="WhatsApp message id (msg_id column) of the target message.")],
        before: Annotated[int, Field(description="How many messages before the target to include (clamped to 0-50).")] = 10,
        after: Annotated[int, Field(description="How many messages after the target to include (clamped to 0-50).")] = 10,
    ) -> ConversationContextResponse:
        """Fetch a message with its surrounding conversation context."""
        try:
            return ConversationContextResponse(**service.get_conversation_context(
                chat_id=chat_id, msg_id=msg_id, before=before, after=after,
            ))
        except LookupError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        name="wparchive_get_media",
        annotations=READ_ONLY,
        description=(
            "Look up an archived media record by sha256: local file path, mime, "
            "sizes/dimensions/duration, compression flag and whether the file exists."
        ),
    )
    def wparchive_get_media(
        sha256: Annotated[str, Field(description="64-character lowercase hex sha256.")],
    ) -> MediaOut:
        """Fetch metadata for an archived media file."""
        try:
            return MediaOut(**service.get_media(sha256))
        except LookupError as exc:
            raise ToolError(str(exc)) from exc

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
            "(sidecar extract index). Returns matching extraction rows plus the "
            "archive messages attached to each media file. Case-insensitive substring "
            "match; read-only."
        ),
    )
    def wparchive_search_media_text(
        q: Annotated[str, Field(min_length=1, description="Words/phrase to find in OCR, PDF or transcript text.")],
        page: Annotated[int, Field(ge=1, description="1-based page number.")] = 1,
        page_size: Annotated[int, Field(ge=1, le=200, description="Results per page (max 200).")] = 50,
    ) -> MediaTextResponse:
        """Search OCR/PDF/transcript text extracted from archived media."""
        try:
            return MediaTextResponse(**service.search_media_text(q, page=page, page_size=page_size))
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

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
            "omit status for all) and substring search."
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
            raise ToolError(str(exc)) from exc

    @mcp.tool(
        name="wparchive_upcoming_tasks",
        annotations=READ_ONLY,
        description="Pending tasks due within the next N days (optionally including overdue/undated tasks).",
    )
    def wparchive_upcoming_tasks(
        days: Annotated[int, Field(ge=1, le=365, description="Look-ahead window in days.")] = 7,
        include_overdue: Annotated[bool, Field(description="Include pending tasks whose due date already passed.")] = True,
        include_undated: Annotated[bool, Field(description="Include pending tasks with no due date/time.")] = False,
    ) -> TaskSinceResponse:
        """Return upcoming pending tasks."""
        return TaskSinceResponse(**service.upcoming_tasks(days=days, include_overdue=include_overdue, include_undated=include_undated))

    @mcp.tool(
        name="wparchive_due_tasks",
        annotations=READ_ONLY,
        description="Pending tasks whose reminder window includes the current time (window in minutes ahead, 7 days overdue).",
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
