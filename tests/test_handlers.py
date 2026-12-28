from __future__ import annotations

import pytest

from neonize.proto.Neonize_pb2 import (
    GroupInfo,
    GroupInfoEvent,
    GroupName,
    JID,
    JoinedGroup,
    MessageInfo,
    PushName,
)

from wparchive.client import ArchiveClient


def _client(store) -> ArchiveClient:
    c = ArchiveClient.__new__(ArchiveClient)
    c.store = store
    return c


def test_push_name_event_stores_string_not_proto(store):
    ev = PushName(
        JID=JID(User="15551234567", Server="s.whatsapp.net"),
        NewPushName="Yeni İsim",
        Message=MessageInfo(Pushname="Eski İsim"),
    )
    _client(store)._on_push_name(None, ev)
    with store._tx() as conn:
        row = conn.execute(
            "SELECT push_name FROM contacts WHERE jid = ?",
            ("15551234567@s.whatsapp.net",),
        ).fetchone()
    assert row["push_name"] == "Yeni İsim"


def test_group_info_event_stores_group_name_string(store):
    ev = GroupInfoEvent(
        JID=JID(User="12345", Server="g.us"),
        Name=GroupName(Name="Aile"),
    )
    _client(store)._on_group_info(None, ev)
    with store._tx() as conn:
        row = conn.execute(
            "SELECT name, kind FROM chats WHERE jid = ?", ("12345@g.us",)
        ).fetchone()
    assert row["name"] == "Aile"
    assert row["kind"] == "group"


def test_joined_group_event_uses_group_info(store):
    ev = JoinedGroup(
        GroupInfo=GroupInfo(
            JID=JID(User="67890", Server="g.us"),
            GroupName=GroupName(Name="Arkadaşlar"),
        )
    )
    _client(store)._on_joined_group(None, ev)
    with store._tx() as conn:
        row = conn.execute(
            "SELECT name, kind FROM chats WHERE jid = ?", ("67890@g.us",)
        ).fetchone()
    assert row["name"] == "Arkadaşlar"
    assert row["kind"] == "group"


def test_push_name_falls_back_when_new_push_name_empty(store):
    ev = PushName(
        JID=JID(User="15551234567", Server="s.whatsapp.net"),
        NewPushName="",
        Message=MessageInfo(Pushname="Eski İsim"),
    )
    _client(store)._on_push_name(None, ev)
    with store._tx() as conn:
        row = conn.execute(
            "SELECT push_name FROM contacts WHERE jid = ?",
            ("15551234567@s.whatsapp.net",),
        ).fetchone()
    assert row["push_name"] == "Eski İsim"
