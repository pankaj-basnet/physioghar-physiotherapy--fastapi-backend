"""Chat: permissions, sending, ordering, idempotency, receipts, edits, files, socket, push."""

from __future__ import annotations

import base64
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app import get_current_user, get_db
from app.config import settings
from app.services.auth import create_access_token
from app.services.chat import crypto, push as chat_push, service
from app.services.chat.auth import Unauthorized, authenticate_token
from app.services.chat.errors import Forbidden
from app.services.chat.realtime import realtime
from app.services.push.base import PushResult

from .chat_fakes import CheckViolation, FakeChatDB
from .conftest import _test_app

BASE = "/api/v1/chat"
KEY_A = "ka:" + base64.b64encode(b"A" * 32).decode()
KEY_B = "kb:" + base64.b64encode(b"B" * 32).decode()
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _user(uid, role, name=None, status="APPROVED", ver=0):
    return SimpleNamespace(
        id=uid, name=name or uid, role=role, status=status, tokenVersion=ver,
        email=f"{uid}@test.com",
    )


PATIENT = _user("p1", "PATIENT", "Pat")
PATIENT2 = _user("p2", "PATIENT", "Pam")
PATIENT3 = _user("p3", "PATIENT", "Pia")
THERAPIST = _user("t1", "THERAPIST", "Dr. Tara")
STRANGER_T = _user("t2", "THERAPIST", "Dr. Other")
ADMIN = _user("a1", "ADMIN", "Support")


@pytest.fixture(autouse=True)
def chat_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "chat_encryption_keys", KEY_A)
    monkeypatch.setattr(service, "CHAT_ROOT", tmp_path / "Chat")
    crypto.keyring.cache_clear()
    realtime._local.clear()
    yield
    crypto.keyring.cache_clear()
    realtime._local.clear()


@pytest.fixture
def db():
    fake = FakeChatDB()
    for u in (PATIENT, PATIENT2, PATIENT3, THERAPIST, STRANGER_T, ADMIN):
        fake.user.add(**vars(u))
    fake.therapist.add(id="th-1", userId=THERAPIST.id, name="Dr. Tara")
    fake.therapist.add(id="th-2", userId=STRANGER_T.id, name="Dr. Other")
    fake.session.add(id="s-1", patientId=PATIENT.id, therapistId="th-1", status="COMPLETED", date=1)
    fake.session.add(id="s-3", patientId=PATIENT3.id, therapistId="th-1", status="SCHEDULED", date=2)
    return fake


@pytest.fixture
def api(db):
    """A TestClient plus `as_(user)` to switch who is calling."""
    _test_app.dependency_overrides[get_db] = lambda: db

    def as_(user):
        _test_app.dependency_overrides[get_current_user] = lambda: user
        return client

    with TestClient(_test_app) as client:
        client.as_ = as_
        yield client
    _test_app.dependency_overrides.clear()


def _direct(api, me, other):
    return api.as_(me).post(f"{BASE}/conversations", json={"type": "DIRECT", "memberIds": [other.id]})


def _send(api, me, conv_id, body="hello", cmid=None, **extra):
    payload = {"clientMsgId": cmid or os.urandom(8).hex(), "body": body, **extra}
    return api.as_(me).post(f"{BASE}/conversations/{conv_id}/messages", json=payload)


# ---------------------------------------------------------------------------
# Encryption
# ---------------------------------------------------------------------------


class TestCrypto:
    def test_text_round_trip_and_format(self):
        sealed = crypto.encrypt_text("namaste", "conv:c1")
        assert sealed.startswith("enc1.ka.") and "namaste" not in sealed
        assert crypto.decrypt_text(sealed, "conv:c1") == "namaste"

    def test_same_text_encrypts_differently(self):
        assert crypto.encrypt_text("x", "conv:c1") != crypto.encrypt_text("x", "conv:c1")

    def test_bound_to_context(self):
        sealed = crypto.encrypt_text("secret", "conv:c1")
        with pytest.raises(crypto.DecryptionFailed):
            crypto.decrypt_text(sealed, "conv:c2")

    def test_tampering_detected(self):
        prefix, kid, nonce, body = crypto.encrypt_text("secret", "conv:c1").split(".")
        flipped = body[:-2] + ("A" if body[-2] != "A" else "B") + body[-1]
        with pytest.raises(crypto.DecryptionFailed):
            crypto.decrypt_text(".".join([prefix, kid, nonce, flipped]), "conv:c1")

    def test_rotation_reads_old_writes_new(self, monkeypatch):
        old = crypto.encrypt_text("old", "conv:c1")
        monkeypatch.setattr(settings, "chat_encryption_keys", f"{KEY_B},{KEY_A}")
        crypto.keyring.cache_clear()
        assert crypto.decrypt_text(old, "conv:c1") == "old"
        assert crypto.text_key_id(crypto.encrypt_text("new", "conv:c1")) == "kb"
        monkeypatch.setattr(settings, "chat_encryption_keys", KEY_B)
        crypto.keyring.cache_clear()
        with pytest.raises(crypto.DecryptionFailed):
            crypto.decrypt_text(old, "conv:c1")

    def test_bytes_round_trip_and_truncation(self):
        blob = crypto.encrypt_bytes(PNG, "file:f1")
        assert PNG not in blob
        assert crypto.decrypt_bytes(blob, "file:f1") == PNG
        with pytest.raises(crypto.DecryptionFailed):
            crypto.decrypt_bytes(blob[:-5], "file:f1")
        with pytest.raises(crypto.DecryptionFailed):
            crypto.decrypt_bytes(blob, "file:f2")

    @pytest.mark.parametrize(
        "raw", ["", "nokey", "k1:notbase64!!", "k1:" + base64.b64encode(b"short").decode(),
                f"{KEY_A},{KEY_A}", "bad id:" + base64.b64encode(b"A" * 32).decode()],
    )
    def test_bad_key_config_rejected(self, raw):
        with pytest.raises(crypto.KeysNotConfigured):
            crypto.parse_keys(raw)

    def test_generated_key_parses(self):
        ring = crypto.parse_keys(crypto.generate_key())
        assert len(ring.primary) == 32


# ---------------------------------------------------------------------------
# Who may chat
# ---------------------------------------------------------------------------


class TestPermissions:
    def test_chat_off_without_keys(self, api, monkeypatch):
        monkeypatch.setattr(settings, "chat_encryption_keys", "")
        crypto.keyring.cache_clear()
        r = api.as_(PATIENT).get(f"{BASE}/conversations")
        assert r.status_code == 503

    def test_patient_with_booking_can_open_chat_and_it_is_reused(self, api, db):
        r = _direct(api, PATIENT, THERAPIST)
        assert r.status_code == 201
        conv = r.json()
        assert conv["type"] == "DIRECT"
        assert {p["userId"] for p in conv["participants"]} == {PATIENT.id, THERAPIST.id}
        again = _direct(api, THERAPIST, PATIENT)
        assert again.status_code == 200 and again.json()["id"] == conv["id"]
        assert len(db.chatconversation.rows) == 1

    def test_patient_without_booking_refused(self, api):
        r = _direct(api, PATIENT, STRANGER_T)
        assert r.status_code == 403
        assert r.json()["detail"]["code"] == "forbidden"

    def test_unpaid_hold_is_not_a_booking(self, api, db):
        db.session.add(id="s-2", patientId=PATIENT2.id, therapistId="th-1", status="PENDING_HOLD", date=3)
        assert _direct(api, PATIENT2, THERAPIST).status_code == 403

    def test_cancelled_only_booking_is_not_their_patient(self, api, db):
        db.session.add(id="s-2", patientId=PATIENT2.id, therapistId="th-1", status="CANCELLED", date=3)
        assert _direct(api, THERAPIST, PATIENT2).status_code == 403

    def test_therapist_can_open_chat_with_own_patient_only(self, api):
        assert _direct(api, THERAPIST, PATIENT3).status_code == 201
        r = _direct(api, STRANGER_T, PATIENT)
        assert r.status_code == 403
        assert r.json()["detail"]["message"] == "You can only chat with your own patients"

    def test_patient_can_open_chat_by_therapist_profile_id(self, api):
        r = api.as_(PATIENT).post(f"{BASE}/conversations", json={"therapistId": "th-1"})
        assert r.status_code == 201
        assert {p["userId"] for p in r.json()["participants"]} == {PATIENT.id, THERAPIST.id}
        assert api.as_(PATIENT).post(f"{BASE}/conversations", json={"therapistId": "th-2"}).status_code == 403
        assert api.as_(PATIENT).post(f"{BASE}/conversations", json={"therapistId": "nope"}).status_code == 404
        assert api.as_(PATIENT).post(f"{BASE}/conversations", json={}).status_code == 422

    def test_patient_to_patient_refused(self, api):
        assert _direct(api, PATIENT, PATIENT2).status_code == 403

    def test_therapist_to_therapist_refused(self, api):
        assert _direct(api, THERAPIST, STRANGER_T).status_code == 403

    def test_admins_cannot_chat(self, api):
        assert _direct(api, ADMIN, PATIENT).status_code == 403
        assert _direct(api, ADMIN, THERAPIST).status_code == 403
        assert _direct(api, PATIENT, ADMIN).status_code == 403

    def test_cannot_chat_with_self_or_unknown(self, api):
        assert _direct(api, PATIENT, PATIENT).status_code in (400, 403)
        r = api.as_(THERAPIST).post(f"{BASE}/conversations", json={"type": "DIRECT", "memberIds": ["nobody"]})
        assert r.status_code == 404

    def test_group_chats_refused(self, api, db):
        body = {"type": "GROUP", "memberIds": [PATIENT.id, PATIENT3.id], "title": "Care team"}
        assert api.as_(THERAPIST).post(f"{BASE}/conversations", json=body).status_code == 403
        assert api.as_(ADMIN).post(f"{BASE}/conversations", json=body).status_code == 403
        assert db.chatconversation.rows == []

    def test_contacts(self, api, db):
        mine = api.as_(THERAPIST).get(f"{BASE}/contacts").json()
        assert [c["userId"] for c in mine] == [PATIENT3.id, PATIENT.id]
        assert all(c["role"] == "PATIENT" for c in mine)
        theirs = api.as_(PATIENT).get(f"{BASE}/contacts").json()
        assert theirs == [{"userId": THERAPIST.id, "name": "Dr. Tara", "role": "THERAPIST", "therapistId": "th-1"}]
        assert api.as_(PATIENT2).get(f"{BASE}/contacts").json() == []
        assert api.as_(ADMIN).get(f"{BASE}/contacts").json() == []
        db.user.rows[3].status = "REJECTED"  # THERAPIST suspended
        assert api.as_(PATIENT).get(f"{BASE}/contacts").json() == []

    def test_non_member_gets_404_everywhere(self, api):
        conv_id = _direct(api, PATIENT, THERAPIST).json()["id"]
        outsider = api.as_(PATIENT2)
        assert outsider.get(f"{BASE}/conversations/{conv_id}").status_code == 404
        assert outsider.get(f"{BASE}/conversations/{conv_id}/messages").status_code == 404
        assert _send(api, PATIENT2, conv_id).status_code == 404
        assert outsider.post(f"{BASE}/conversations/{conv_id}/read", json={"seq": 1}).status_code == 404


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


@pytest.fixture
def conv_id(api):
    return _direct(api, PATIENT, THERAPIST).json()["id"]


class TestMessages:
    def test_send_stores_ciphertext_returns_plaintext(self, api, db, conv_id):
        r = _send(api, PATIENT, conv_id, "My knee hurts")
        assert r.status_code == 201
        msg = r.json()
        assert msg["body"] == "My knee hurts" and msg["seq"] == 1 and msg["type"] == "TEXT"
        stored = db.chatmessage.rows[0].body
        assert stored.startswith("enc1.") and "knee" not in stored

    async def test_database_rejects_plaintext(self, db):
        with pytest.raises(CheckViolation):
            await db.chatmessage.create(
                data={"conversationId": "c", "seq": 1, "senderId": "x",
                      "clientMsgId": "abcdefgh", "body": "plain"}
            )

    def test_seq_is_gap_free_and_ordered(self, api, conv_id):
        seqs = [_send(api, PATIENT if i % 2 else THERAPIST, conv_id, f"m{i}").json()["seq"] for i in range(5)]
        assert seqs == [1, 2, 3, 4, 5]
        conv = api.as_(PATIENT).get(f"{BASE}/conversations/{conv_id}").json()
        assert conv["lastSeq"] == 5 and conv["lastMessage"]["body"] == "m4"

    def test_resend_same_client_msg_id_is_not_duplicated(self, api, db, conv_id):
        first = _send(api, PATIENT, conv_id, "once", cmid="client-1234").json()
        again = _send(api, PATIENT, conv_id, "once", cmid="client-1234").json()
        assert again["id"] == first["id"] and again["seq"] == first["seq"]
        assert len(db.chatmessage.rows) == 1
        assert db.chatconversation.rows[0].lastSeq == 1

    async def test_racing_duplicate_returns_winner_and_rolls_back_seq(self, db):
        created = await service.create_conversation(
            db, PATIENT, type_="DIRECT", member_ids_=[THERAPIST.id], title=None
        )
        cid = created.conversation["id"]
        first = await service.send_message(db, PATIENT, cid, client_msg_id="race-0001", body="a")

        # The same clientMsgId arrives on a second socket: its idempotency lookup
        # ran before the first insert committed, so it misses and hits the
        # unique key on insert instead.
        real = db.chatmessage.find_unique
        calls = {"n": 0}

        async def miss_once(where, **kw):
            calls["n"] += 1
            return None if calls["n"] == 1 else await real(where=where, **kw)

        db.chatmessage.find_unique = miss_once
        again = await service.send_message(db, PATIENT, cid, client_msg_id="race-0001", body="a")
        assert again.created is False and again.message["id"] == first.message["id"]
        assert db.chatconversation.rows[0].lastSeq == 1
        assert len(db.chatmessage.rows) == 1

    def test_validation(self, api, conv_id):
        assert _send(api, PATIENT, conv_id, "   ").status_code == 400
        assert _send(api, PATIENT, conv_id, "x", cmid="bad id!!").status_code in (400, 422)
        assert _send(api, PATIENT, conv_id, "x" * 4001).status_code == 422
        r = _send(api, PATIENT, conv_id, None, type="IMAGE")
        assert r.status_code == 400

    def test_reply_must_be_in_same_conversation(self, api, conv_id):
        other = _direct(api, THERAPIST, PATIENT3).json()["id"]
        foreign = _send(api, THERAPIST, other, "hi").json()["id"]
        assert _send(api, PATIENT, conv_id, "re", replyToId=foreign).status_code == 400
        own = _send(api, THERAPIST, conv_id, "q").json()["id"]
        r = _send(api, PATIENT, conv_id, "a", replyToId=own)
        assert r.status_code == 201 and r.json()["replyToId"] == own

    def test_paging(self, api, conv_id):
        for i in range(7):
            _send(api, PATIENT, conv_id, f"m{i}")
        url = f"{BASE}/conversations/{conv_id}/messages"
        page = api.as_(PATIENT).get(url, params={"limit": 3}).json()
        assert [m["seq"] for m in page["messages"]] == [5, 6, 7] and page["hasMore"]
        older = api.as_(PATIENT).get(url, params={"limit": 3, "beforeSeq": 5}).json()
        assert [m["seq"] for m in older["messages"]] == [2, 3, 4] and older["hasMore"]
        oldest = api.as_(PATIENT).get(url, params={"limit": 3, "beforeSeq": 2}).json()
        assert [m["seq"] for m in oldest["messages"]] == [1] and not oldest["hasMore"]
        catch_up = api.as_(PATIENT).get(url, params={"afterSeq": 5}).json()
        assert [m["seq"] for m in catch_up["messages"]] == [6, 7] and not catch_up["hasMore"]

    def test_edit_and_delete_own_only(self, api, db, conv_id):
        msg = _send(api, PATIENT, conv_id, "typo").json()
        assert api.as_(THERAPIST).patch(f"{BASE}/messages/{msg['id']}", json={"body": "x"}).status_code == 403
        edited = api.as_(PATIENT).patch(f"{BASE}/messages/{msg['id']}", json={"body": "fixed"}).json()
        assert edited["body"] == "fixed" and edited["editedAt"] is not None
        assert db.chatmessage.rows[0].body.startswith("enc1.")
        assert api.as_(THERAPIST).delete(f"{BASE}/messages/{msg['id']}").status_code == 403
        deleted = api.as_(PATIENT).delete(f"{BASE}/messages/{msg['id']}").json()
        assert deleted["deleted"] and deleted["body"] is None
        assert db.chatmessage.rows[0].body is None
        assert api.as_(PATIENT).patch(f"{BASE}/messages/{msg['id']}", json={"body": "y"}).status_code == 400
        listed = api.as_(THERAPIST).get(f"{BASE}/conversations/{conv_id}/messages").json()
        assert listed["messages"][0]["deleted"] and listed["messages"][0]["body"] is None


# ---------------------------------------------------------------------------
# Receipts and unread counts
# ---------------------------------------------------------------------------


class TestReceipts:
    def test_sender_counts_as_delivered_and_read(self, api, conv_id):
        _send(api, PATIENT, conv_id, "hi")
        conv = api.as_(PATIENT).get(f"{BASE}/conversations/{conv_id}").json()
        me = next(p for p in conv["participants"] if p["userId"] == PATIENT.id)
        assert me["lastDeliveredSeq"] == 1 and me["lastReadSeq"] == 1
        assert conv["unreadCount"] == 0

    def test_unread_delivered_read_flow(self, api, conv_id):
        _send(api, PATIENT, conv_id, "1")
        _send(api, PATIENT, conv_id, "2")
        t = api.as_(THERAPIST)
        assert t.get(f"{BASE}/conversations/{conv_id}").json()["unreadCount"] == 2
        assert t.get(f"{BASE}/unread").json() == {"unread": 2}

        r = t.post(f"{BASE}/conversations/{conv_id}/delivered", json={"seq": 2})
        assert r.json() == {"lastDeliveredSeq": 2}
        r = t.post(f"{BASE}/conversations/{conv_id}/read", json={"seq": 1})
        assert r.json() == {"lastDeliveredSeq": 2, "lastReadSeq": 1}
        assert t.get(f"{BASE}/unread").json() == {"unread": 1}

    def test_receipts_never_go_backwards_or_past_last_seq(self, api, conv_id):
        _send(api, PATIENT, conv_id, "1")
        t = api.as_(THERAPIST)
        assert t.post(f"{BASE}/conversations/{conv_id}/read", json={"seq": 50}).json()["lastReadSeq"] == 1
        assert t.post(f"{BASE}/conversations/{conv_id}/read", json={"seq": 0}).json()["lastReadSeq"] == 1
        assert t.post(f"{BASE}/conversations/{conv_id}/delivered", json={"seq": 0}).json()["lastDeliveredSeq"] == 1

    def test_mute(self, api, conv_id):
        api.as_(THERAPIST).put(f"{BASE}/conversations/{conv_id}/mute", params={"muted": "true"})
        assert api.as_(THERAPIST).get(f"{BASE}/conversations/{conv_id}").json()["muted"] is True
        assert api.as_(PATIENT).get(f"{BASE}/conversations/{conv_id}").json()["muted"] is False

    def test_conversation_list_newest_first(self, api):
        a = _direct(api, THERAPIST, PATIENT3).json()["id"]
        b = _direct(api, PATIENT, THERAPIST).json()["id"]
        _send(api, THERAPIST, a, "later")
        ids = [c["id"] for c in api.as_(THERAPIST).get(f"{BASE}/conversations").json()]
        assert ids == [a, b]


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------


class TestAttachments:
    def _upload(self, api, user, conv_id, name="knee.png", content=PNG):
        return api.as_(user).post(
            f"{BASE}/conversations/{conv_id}/attachments", files={"file": (name, content)}
        )

    def test_upload_send_download(self, api, db, conv_id, tmp_path):
        r = self._upload(api, PATIENT, conv_id)
        assert r.status_code == 201
        att = r.json()
        assert att["fileName"] == "knee.png" and att["mimeType"] == "image/png"
        on_disk = list((tmp_path / "Chat").rglob("*.bin"))
        assert len(on_disk) == 1 and PNG not in on_disk[0].read_bytes()
        assert db.chatattachment.rows[0].fileName.startswith("enc1.")

        msg = _send(api, PATIENT, conv_id, "see photo", type="IMAGE", attachmentId=att["id"]).json()
        assert msg["type"] == "IMAGE" and msg["attachment"]["id"] == att["id"]

        dl = api.get(msg["attachment"]["url"])
        assert dl.status_code == 200 and dl.content == PNG
        assert dl.headers["content-type"] == "image/png"
        assert dl.headers["x-content-type-options"] == "nosniff"

    def test_bad_signature_or_expired_link(self, api, conv_id):
        att = self._upload(api, PATIENT, conv_id).json()
        url = att["url"]
        assert api.get(url[:-3] + "xyz").status_code == 404
        expired = service.attachment_url(att["id"], now=0)
        assert api.get(expired).status_code == 404

    def test_rejects_wrong_type_and_spoofed_content(self, api, conv_id):
        assert self._upload(api, PATIENT, conv_id, "run.exe", b"MZ....").status_code == 400
        assert self._upload(api, PATIENT, conv_id, "fake.png", b"not a png").status_code == 400

    def test_size_limit(self, api, conv_id, monkeypatch):
        monkeypatch.setattr(settings, "chat_max_upload_mb", 1)
        big = PNG + b"\x00" * (1024 * 1024)
        assert self._upload(api, PATIENT, conv_id, content=big).status_code == 413

    def test_cannot_send_someone_elses_attachment(self, api, conv_id):
        att = self._upload(api, PATIENT, conv_id).json()
        r = _send(api, THERAPIST, conv_id, None, type="IMAGE", attachmentId=att["id"])
        assert r.status_code == 400

    def test_pdf_cannot_be_sent_as_image(self, api, conv_id):
        att = self._upload(api, PATIENT, conv_id, "x.pdf", b"%PDF-1.4 ...").json()
        assert _send(api, PATIENT, conv_id, None, type="IMAGE", attachmentId=att["id"]).status_code == 400
        assert _send(api, PATIENT, conv_id, None, type="FILE", attachmentId=att["id"]).status_code == 201

    def test_deleting_message_removes_file(self, api, conv_id, tmp_path):
        att = self._upload(api, PATIENT, conv_id).json()
        msg = _send(api, PATIENT, conv_id, None, type="IMAGE", attachmentId=att["id"]).json()
        api.as_(PATIENT).delete(f"{BASE}/messages/{msg['id']}")
        assert not list((tmp_path / "Chat").rglob("*.bin"))
        assert api.get(att["url"]).status_code == 404


# ---------------------------------------------------------------------------
# WebSocket
# ---------------------------------------------------------------------------


def _token(user):
    return create_access_token(user.id, user.role, user.tokenVersion)


def _auth(ws, user):
    ws.send_json({"type": "auth", "data": {"token": _token(user)}})
    reply = ws.receive_json()
    assert reply == {"type": "auth.ok", "data": {"userId": user.id}}


class TestSocketAuth:
    async def test_token_rules(self, db):
        assert (await authenticate_token(db, _token(PATIENT))).id == PATIENT.id
        with pytest.raises(Unauthorized):
            await authenticate_token(db, "garbage")
        with pytest.raises(Unauthorized):
            await authenticate_token(db, create_access_token(PATIENT.id, "PATIENT", 3))
        db.user.rows[3].status = "PENDING"  # THERAPIST
        with pytest.raises(Forbidden):
            await authenticate_token(db, _token(THERAPIST))

    async def test_ticket_opens_socket_but_not_rest(self, db):
        import jwt as pyjwt

        from app.services.chat.auth import issue_ticket
        from app.tokens import decode_access_token

        ticket = issue_ticket(PATIENT)
        assert ticket["expiresIn"] == 60
        assert (await authenticate_token(db, ticket["ticket"])).id == PATIENT.id
        with pytest.raises(pyjwt.PyJWTError):
            decode_access_token(ticket["ticket"])  # what every REST route uses

    def test_ticket_endpoint(self, api):
        r = api.as_(PATIENT).post(f"{BASE}/ws-ticket")
        assert r.status_code == 200 and r.json()["expiresIn"] == 60
        with api.websocket_connect(f"{BASE}/ws") as ws:
            ws.send_json({"type": "auth", "data": {"token": r.json()["ticket"]}})
            assert ws.receive_json()["type"] == "auth.ok"

    def test_first_frame_must_be_auth(self, api):
        with api.websocket_connect(f"{BASE}/ws") as ws:
            ws.send_json({"type": "ping", "data": {}})
            assert ws.receive_json()["data"]["code"] == "unauthorized"
            closed = ws.receive()
            assert closed["code"] == 4401


class TestSocketFlow:
    def test_send_ack_new_receipts_typing(self, api, conv_id):
        with api.websocket_connect(f"{BASE}/ws") as a, api.websocket_connect(f"{BASE}/ws") as b:
            _auth(a, PATIENT)
            _auth(b, THERAPIST)

            a.send_json({"type": "message.send", "data": {
                "conversationId": conv_id, "clientMsgId": "sock-0001", "body": "hi doc"}})
            ack = a.receive_json()
            assert ack["type"] == "message.ack" and ack["data"]["clientMsgId"] == "sock-0001"
            assert ack["data"]["message"]["seq"] == 1

            new = b.receive_json()
            assert new["type"] == "message.new" and new["data"]["body"] == "hi doc"

            b.send_json({"type": "message.delivered", "data": {"conversationId": conv_id, "seq": 1}})
            assert a.receive_json() == {"type": "message.delivered", "data": {
                "conversationId": conv_id, "userId": THERAPIST.id, "seq": 1}}

            b.send_json({"type": "message.read", "data": {"conversationId": conv_id, "seq": 1}})
            assert a.receive_json() == {"type": "message.read", "data": {
                "conversationId": conv_id, "userId": THERAPIST.id, "seq": 1}}

            b.send_json({"type": "typing", "data": {"conversationId": conv_id}})
            assert a.receive_json() == {"type": "typing", "data": {
                "conversationId": conv_id, "userId": THERAPIST.id}}

            a.send_json({"type": "ping", "data": {}})
            assert a.receive_json() == {"type": "pong", "data": {}}

    def test_resend_after_reconnect_is_acked_but_not_rebroadcast(self, api, conv_id):
        frame = {"type": "message.send", "data": {
            "conversationId": conv_id, "clientMsgId": "sock-dup1", "body": "once"}}
        with api.websocket_connect(f"{BASE}/ws") as b:
            _auth(b, THERAPIST)
            with api.websocket_connect(f"{BASE}/ws") as a:
                _auth(a, PATIENT)
                a.send_json(frame)
                first = a.receive_json()["data"]["message"]
                assert b.receive_json()["type"] == "message.new"
            with api.websocket_connect(f"{BASE}/ws") as a2:
                _auth(a2, PATIENT)
                a2.send_json(frame)
                assert a2.receive_json()["data"]["message"]["id"] == first["id"]
                # Nothing new for B: the next thing it sees is this pong.
                b.send_json({"type": "ping", "data": {}})
                assert b.receive_json()["type"] == "pong"

    def test_errors_carry_ref_and_keep_socket_open(self, api, conv_id):
        with api.websocket_connect(f"{BASE}/ws") as a:
            _auth(a, PATIENT2)
            a.send_json({"type": "message.send", "data": {
                "conversationId": conv_id, "clientMsgId": "sock-nope1", "body": "x"}})
            err = a.receive_json()
            assert err["type"] == "error" and err["data"]["code"] == "not_found"
            assert err["data"]["ref"] == "sock-nope1"
            a.send_text("not json")
            assert a.receive_json()["data"]["code"] == "bad_request"
            a.send_json({"type": "ping", "data": {}})
            assert a.receive_json()["type"] == "pong"

    def test_rest_send_reaches_socket(self, api, conv_id):
        with api.websocket_connect(f"{BASE}/ws") as b:
            _auth(b, THERAPIST)
            _send(api, PATIENT, conv_id, "via rest")
            assert b.receive_json()["data"]["body"] == "via rest"


# ---------------------------------------------------------------------------
# Push
# ---------------------------------------------------------------------------


class _Provider:
    def __init__(self):
        self.sent = []

    async def send(self, token, message):
        self.sent.append((token, message))
        return PushResult.ok()


@pytest.fixture
def provider():
    p = _Provider()
    with patch.object(chat_push, "get_push_provider", return_value=p):
        yield p


async def _sent_message(db, sender=PATIENT, body="Knee is better"):
    created = await service.create_conversation(
        db, sender, type_="DIRECT", member_ids_=[THERAPIST.id], title=None
    )
    sent = await service.send_message(
        db, sender, created.conversation["id"], client_msg_id="push-0001", body=body
    )
    return sent


class TestPush:
    async def test_offline_member_gets_push(self, db, provider):
        db.devicetoken.add(id="d1", userId=THERAPIST.id, token="tok-therapist", lastSeenAt=1)
        sent = await _sent_message(db)
        await chat_push.push_chat_message(db, PATIENT, sent.message, sent.member_ids)
        assert len(provider.sent) == 1
        token, msg = provider.sent[0]
        assert token == "tok-therapist" and msg.title == "Pat" and msg.body == "Knee is better"
        assert msg.data["type"] == "chat.message" and msg.data["seq"] == "1"
        assert msg.channel_id == "chat"

    async def test_no_push_when_online_muted_or_for_sender(self, db, provider):
        db.devicetoken.add(id="d1", userId=THERAPIST.id, token="tok-t", lastSeenAt=1)
        db.devicetoken.add(id="d2", userId=PATIENT.id, token="tok-p", lastSeenAt=1)
        sent = await _sent_message(db)
        with patch.object(chat_push.realtime, "online_users", return_value={THERAPIST.id}):
            await chat_push.push_chat_message(db, PATIENT, sent.message, sent.member_ids)
        assert provider.sent == []
        await service.set_muted(db, THERAPIST, sent.message["conversationId"], True)
        await chat_push.push_chat_message(db, PATIENT, sent.message, sent.member_ids)
        assert provider.sent == []

    async def test_preview_can_be_hidden(self, db, provider, monkeypatch):
        monkeypatch.setattr(settings, "chat_push_show_preview", False)
        db.devicetoken.add(id="d1", userId=THERAPIST.id, token="tok-t", lastSeenAt=1)
        sent = await _sent_message(db)
        await chat_push.push_chat_message(db, PATIENT, sent.message, sent.member_ids)
        assert provider.sent[0][1].body == "New message"
