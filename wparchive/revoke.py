"""Deletion ('delete for everyone') handling.

RULE: the original text/caption/media of a deleted message is NEVER removed
or blanked. Only is_deleted=1, deleted_at, deleted_by, deletion_note change.
If the original was never archived, a tombstone row is kept with
deletion_note='original_missing'.
"""

from __future__ import annotations

import logging

from .normalize import NormalizedDeletion
from .store import Store

log = logging.getLogger("wparchive.revoke")


def handle_deletion(store: Store, deletion: NormalizedDeletion) -> str:
    """Process one revocation atomically. Returns 'deleted' | 'tombstone'."""
    outcome = store.apply_deletion(deletion)
    store.add_event(
        "revoke" if outcome == "deleted" else "revoke_missing",
        chat_jid=deletion.chat_jid,
        msg_id=deletion.msg_id,
        summary="revoked (original kept)"
        if outcome == "deleted"
        else "revoked; original never archived",
    )
    return outcome
