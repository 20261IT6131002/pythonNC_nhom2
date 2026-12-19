"""Unit tests addressing đợt 3 code review feedback (C4, C5, C9, C10, C11)."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone
from secrets import token_hex
from unittest.mock import patch
from uuid import uuid4

import pytest
from bson import ObjectId
from pymongo.errors import DocumentTooLarge

from noteapp import bootstrap
from noteapp.application.commands.create import CreateNote
from noteapp.application.commands.locked_notes import LockedNotes
from noteapp.application.commands.set_pinned import SetPinned
from noteapp.application.dto.local_draft import MAX_DRAFT_PAYLOAD_BYTES
from noteapp.application.dto.locked_content import MAX_CONTENT_BYTES
from noteapp.application.dto.note_filter import SearchNotesCriteria, SortDirection, SortMode
from noteapp.application.dto.note_input import CreateNoteInput, SetPinnedInput
from noteapp.application.dto.operation_result import ErrorCode
from noteapp.application.ports.trash_repository import TrashedNote
from noteapp.application.queries.search_notes import SearchNotes
from noteapp.domain.entities.note import LockedNote, Note
from noteapp.domain.errors import ImageTooLarge, ValidationError
from noteapp.domain.policies.attachment_policy import (
    INLINE_MAX_BYTES,
    MAX_IMAGE_BYTES,
    storage_kind_for,
)
from noteapp.domain.value_objects.priority import Priority
from noteapp.infrastructure.config import Config
from noteapp.infrastructure.mongo.models import decode_cursor, encode_cursor
from noteapp.infrastructure.mongo.query_cursor import decode_seek, encode_seek, fingerprint
from noteapp.infrastructure.mongo.repositories import database_errors
from noteapp.infrastructure.scheduler.purge_worker import PurgeWorker
from noteapp.infrastructure.security.aes_gcm import AesGcmCipher
from noteapp.presentation.tk.state.sync_state import SyncState
from tests.fakes import FakeCategories, FakeClock, FakeNotes
from tests.phase2_fakes import FakePhase2
from tests.unit.test_draft_presenter import change, presenters


class _FastKdf:
    def derive(self, passphrase: bytes, salt: bytes) -> bytes:
        return hashlib.sha256(passphrase + salt).digest()


class _MemoryLockedNotes(FakeNotes):
    def __init__(self) -> None:
        super().__init__()
        self.payloads = {}

    def create_locked(self, note: Note, operation_id: str, payload):
        locked = LockedNote(
            id=note.id,
            priority=note.priority,
            category_id=note.category_id,
            version=note.version,
            created_at=note.created_at,
            updated_at=note.updated_at,
            attachment=note.attachment,
            reminder=note.reminder,
            is_pinned=note.is_pinned,
        )
        self.items[locked.id] = locked
        self.payloads[locked.id] = payload
        return locked

    def find_locked(self, note_id: str):
        note = self.items.get(note_id)
        payload = self.payloads.get(note_id)
        return (note, payload) if note is not None and payload is not None else None


# ---------------------------------------------------------------------------
# C10: Pagination cursor HMAC integrity (seek cursors & recent list cursors)
# ---------------------------------------------------------------------------
class TestCursorIntegrity:
    def test_seek_cursor_round_trip_and_tamper_detection(self):
        signature = fingerprint(SearchNotesCriteria(sort=SortMode.PRIORITY, limit=10))
        note_id = str(ObjectId())
        other_id = str(ObjectId())
        timestamp = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc).isoformat()
        cursor = encode_seek("active_search_v2", signature, [True, 3, timestamp], note_id)

        keys, decoded_id = decode_seek(cursor, "active_search_v2", signature)
        assert keys == [True, 3, timestamp]
        assert decoded_id == note_id

        raw = json.loads(base64.urlsafe_b64decode(cursor))

        # 1. Tamper sort key value (valid type/range: priority_rank 3 -> 1)
        tampered_rank = {**raw, "keys": [True, 1, timestamp]}
        tampered_rank_cursor = base64.urlsafe_b64encode(
            json.dumps(tampered_rank).encode("utf-8")
        ).decode("ascii")
        with pytest.raises(ValidationError):
            decode_seek(tampered_rank_cursor, "active_search_v2", signature)

        # 2. Tamper sort partition key (valid bool: True -> False)
        tampered_pin = {**raw, "keys": [False, 3, timestamp]}
        tampered_pin_cursor = base64.urlsafe_b64encode(
            json.dumps(tampered_pin).encode("utf-8")
        ).decode("ascii")
        with pytest.raises(ValidationError):
            decode_seek(tampered_pin_cursor, "active_search_v2", signature)

        # 3. Tamper note_id with another structurally valid ObjectId
        tampered_id = {**raw, "id": other_id}
        tampered_id_cursor = base64.urlsafe_b64encode(
            json.dumps(tampered_id).encode("utf-8")
        ).decode("ascii")
        with pytest.raises(ValidationError):
            decode_seek(tampered_id_cursor, "active_search_v2", signature)

        # 4. Tamper MAC tag or omit MAC tag
        tampered_mac = {**raw, "mac": "0" * 64}
        tampered_mac_cursor = base64.urlsafe_b64encode(
            json.dumps(tampered_mac).encode("utf-8")
        ).decode("ascii")
        with pytest.raises(ValidationError):
            decode_seek(tampered_mac_cursor, "active_search_v2", signature)

        missing_mac = {k: v for k, v in raw.items() if k != "mac"}
        missing_mac_cursor = base64.urlsafe_b64encode(
            json.dumps(missing_mac).encode("utf-8")
        ).decode("ascii")
        with pytest.raises(ValidationError):
            decode_seek(missing_mac_cursor, "active_search_v2", signature)

        # 5. Wrong namespace or wrong query fingerprint
        with pytest.raises(ValidationError):
            decode_seek(cursor, "trash_list", signature)
        with pytest.raises(ValidationError):
            decode_seek(cursor, "active_search_v2", "f" * 64)

    def test_recent_cursor_round_trip_and_tamper_detection(self):
        now = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
        note_id = str(ObjectId())
        other_id = str(ObjectId())
        sample = Note(note_id, "Title", "Body", Priority.HIGH, None, 1, now, now, is_pinned=True)
        cursor = encode_cursor(sample)

        pinned, decoded_ts, decoded_oid = decode_cursor(cursor)
        assert pinned is True
        assert decoded_ts == now
        assert str(decoded_oid) == note_id

        raw = json.loads(base64.urlsafe_b64decode(cursor))

        # Tamper is_pinned (True -> False)
        tampered_pin = [raw[0], False, raw[2], raw[3], raw[4]]
        with pytest.raises(ValidationError):
            decode_cursor(
                base64.urlsafe_b64encode(json.dumps(tampered_pin).encode()).decode("ascii")
            )

        # Tamper timestamp to another valid UTC timestamp
        other_ts = (now + timedelta(seconds=10)).isoformat()
        tampered_ts = [raw[0], raw[1], other_ts, raw[3], raw[4]]
        with pytest.raises(ValidationError):
            decode_cursor(
                base64.urlsafe_b64encode(json.dumps(tampered_ts).encode()).decode("ascii")
            )

        # Tamper note_id to another valid ObjectId
        tampered_id = [raw[0], raw[1], raw[2], other_id, raw[4]]
        with pytest.raises(ValidationError):
            decode_cursor(
                base64.urlsafe_b64encode(json.dumps(tampered_id).encode()).decode("ascii")
            )

        # Drop MAC element (legacy 4-element unsigned payload)
        unsigned = raw[:4]
        with pytest.raises(ValidationError):
            decode_cursor(base64.urlsafe_b64encode(json.dumps(unsigned).encode()).decode("ascii"))


# ---------------------------------------------------------------------------
# C4: Content size boundaries (normal note, locked note, draft, BSON limit)
# ---------------------------------------------------------------------------
class TestContentSizeBoundaries:
    def test_normal_note_accepts_1_mib_over_1_mib_and_near_bson_limit(self):
        notes, categories, clock = FakeNotes(), FakeCategories(), FakeClock()
        create = CreateNote(notes, categories, clock)

        at_limit = create.execute(
            CreateNoteInput("1 MiB", "a" * (1024 * 1024), Priority.MEDIUM, None, str(uuid4()))
        )
        assert len(at_limit.content.encode("utf-8")) == 1024 * 1024

        over_limit = create.execute(
            CreateNoteInput(
                "Over 1 MiB", "b" * (1024 * 1024 + 1), Priority.MEDIUM, None, str(uuid4())
            )
        )
        assert len(over_limit.content.encode("utf-8")) == 1024 * 1024 + 1

        near_bson = create.execute(
            CreateNoteInput(
                "Near BSON", "c" * (15 * 1024 * 1024), Priority.MEDIUM, None, str(uuid4())
            )
        )
        assert len(near_bson.content.encode("utf-8")) == 15 * 1024 * 1024

    def test_database_errors_maps_document_too_large_to_validation_error(self):
        @database_errors
        def write_oversized_document():
            raise DocumentTooLarge("BSON document too large (16777216 bytes)")

        with pytest.raises(ValidationError, match="16 MiB"):
            write_oversized_document()

    def test_locked_note_enforces_exact_1_mib_boundary(self):
        notes, categories, clock = _MemoryLockedNotes(), FakeCategories(), FakeClock()
        create = CreateNote(notes, categories, clock)
        locked = LockedNotes(notes, create, AesGcmCipher(), _FastKdf())
        passphrase = "correct horse battery staple"

        exact = locked.create_locked(
            CreateNoteInput(
                "Locked 1 MiB", "x" * MAX_CONTENT_BYTES, Priority.MEDIUM, None, str(uuid4())
            ),
            passphrase,
        )
        assert len(exact.content.encode("utf-8")) == MAX_CONTENT_BYTES

        with pytest.raises(ValidationError, match="1 MiB"):
            locked.create_locked(
                CreateNoteInput(
                    "Locked over 1 MiB",
                    "x" * (MAX_CONTENT_BYTES + 1),
                    Priority.MEDIUM,
                    None,
                    str(uuid4()),
                ),
                passphrase,
            )

    def test_draft_presenter_warns_and_cancels_timer_when_content_exceeds_1_mib(self):
        editor, drafts, store, _, runner, scheduler, _, _ = presenters()

        # First make a valid edit (schedules debounce timer)
        change(editor, "a" * MAX_DRAFT_PAYLOAD_BYTES)
        assert editor.state.sync == SyncState.LOCAL_PENDING
        assert len(scheduler.tasks) == 1

        # Now exceed 1 MiB: timer must be canceled, warning state set, content preserved
        oversized = "z" * (MAX_DRAFT_PAYLOAD_BYTES + 1)
        change(editor, oversized)
        assert scheduler.tasks == {}
        assert editor.state.sync == SyncState.SECURE_AUTOSAVE_DISABLED
        assert editor.state.secure_error == ErrorCode.VALIDATION
        assert editor.state.content == oversized

        # Firing scheduler does not enqueue any background draft write
        scheduler.fire()
        assert runner.tasks == []
        assert store.items == {}


# ---------------------------------------------------------------------------
# C5: Priority rank ordering within same pin group and across pagination
# ---------------------------------------------------------------------------
class TestPriorityPinPagination:
    def test_priority_order_within_pinned_and_unpinned_groups_across_pages(self):
        categories = FakeCategories()
        repo = FakePhase2(categories)
        clock = FakeClock()
        create = CreateNote(repo, categories, clock)
        set_pinned = SetPinned(repo)
        search = SearchNotes(repo, timezone.utc)

        # Create 6 notes intentionally out of priority order
        created = {}
        for label, priority, pinned in (
            ("unpinned-low", Priority.LOW, False),
            ("unpinned-high", Priority.HIGH, False),
            ("unpinned-med", Priority.MEDIUM, False),
            ("pinned-low", Priority.LOW, True),
            ("pinned-med", Priority.MEDIUM, True),
            ("pinned-high", Priority.HIGH, True),
        ):
            view = create.execute(CreateNoteInput(label, "body", priority, None, str(uuid4())))
            if pinned:
                view = set_pinned.execute(SetPinnedInput(view.note_id, view.version, True))
            created[label] = view

        assert Priority.HIGH.rank == 3
        assert Priority.MEDIUM.rank == 2
        assert Priority.LOW.rank == 1

        # Paginate with limit=2 across all 6 notes (3 pages)
        collected_titles: list[str] = []
        cursor = None
        pages = 0
        while True:
            page = search.execute(
                SearchNotesCriteria(
                    sort=SortMode.PRIORITY,
                    direction=SortDirection.DESC,
                    limit=2,
                    cursor=cursor,
                )
            )
            pages += 1
            collected_titles.extend(item.title for item in page.items)
            cursor = page.next_cursor
            if cursor is None:
                break

        assert pages == 3
        assert collected_titles == [
            "pinned-high",
            "pinned-med",
            "pinned-low",
            "unpinned-high",
            "unpinned-med",
            "unpinned-low",
        ]


# ---------------------------------------------------------------------------
# C9: Attachment 1 MiB (1,048,576 bytes) boundary tests (under / exact / over)
# ---------------------------------------------------------------------------
class TestAttachmentSizeBoundary:
    @pytest.mark.parametrize(
        ("size_bytes", "expected_kind"),
        [
            (1_000_000, "INLINE"),  # 1 MB (decimal) < 1 MiB -> INLINE
            (INLINE_MAX_BYTES - 1, "INLINE"),  # 1,048,575 bytes -> INLINE
            (INLINE_MAX_BYTES, "INLINE"),  # 1,048,576 bytes (exact 1 MiB) -> INLINE
            (INLINE_MAX_BYTES + 1, "GRIDFS"),  # 1,048,577 bytes -> GRIDFS
            (MAX_IMAGE_BYTES, "GRIDFS"),  # 10,485,760 bytes (exact 10 MiB) -> GRIDFS
        ],
    )
    def test_storage_kind_boundaries(self, size_bytes: int, expected_kind: str):
        assert INLINE_MAX_BYTES == 1_048_576
        assert storage_kind_for(size_bytes) == expected_kind

    def test_storage_kind_rejects_over_10_mib(self):
        with pytest.raises(ImageTooLarge):
            storage_kind_for(MAX_IMAGE_BYTES + 1)


# ---------------------------------------------------------------------------
# C11: 30-day retention boundaries (before / exact / after) & config toggle
# ---------------------------------------------------------------------------
class _MemoryTrashForRetention:
    def __init__(self, records: list[TrashedNote]) -> None:
        self.records: dict[str, TrashedNote] = {r.note.id: r for r in records}

    def expired_candidates(self, cutoff: datetime, limit: int = 100) -> tuple[TrashedNote, ...]:
        eligible = [r for r in self.records.values() if r.deleted_at <= cutoff]
        eligible.sort(key=lambda r: (r.deleted_at, r.note.id))
        return tuple(eligible[:limit])

    def purge_expired(self, note_id: str, expected_version: int, cutoff: datetime) -> bool:
        record = self.records.get(note_id)
        if record is None or record.note.version != expected_version or record.deleted_at > cutoff:
            return False
        del self.records[note_id]
        return True


def _trashed_note(title: str, deleted_at: datetime) -> TrashedNote:
    note_id = token_hex(12)
    created = deleted_at - timedelta(hours=1)
    entity = Note(note_id, title, "body", Priority.MEDIUM, None, 2, created, deleted_at)
    return TrashedNote(entity, deleted_at)


class TestRetentionPolicyAndConfigToggle:
    def test_purge_worker_before_exact_and_after_30_days(self):
        now = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
        clock = FakeClock(now)

        before_30d = _trashed_note("29d23h59m59s", now - timedelta(days=30) + timedelta(seconds=1))
        exact_30d = _trashed_note("exact-30d", now - timedelta(days=30))
        after_30d = _trashed_note("30d0h0m1s", now - timedelta(days=30) - timedelta(seconds=1))

        repo = _MemoryTrashForRetention([before_30d, exact_30d, after_30d])
        report = PurgeWorker(repo, clock).run_once()

        assert report.purged == 2
        assert report.conflicted == 0
        assert report.blocked == 0
        # Only the note under 30 days remains in trash
        assert list(repo.records) == [before_30d.note.id]

    @pytest.mark.parametrize(
        ("env_value", "expect_enabled"),
        [
            (None, False),
            ("0", False),
            ("1", True),
        ],
    )
    def test_bootstrap_wires_retention_maintenance_only_when_enabled(
        self, monkeypatch, env_value: str | None, expect_enabled: bool
    ):
        if env_value is None:
            monkeypatch.delenv("NOTEAPP_ENABLE_RETENTION", raising=False)
        else:
            monkeypatch.setenv("NOTEAPP_ENABLE_RETENTION", env_value)

        captured_kwargs = {}

        class _DummyWindow:
            def __init__(self, *args, **kwargs):
                captured_kwargs.update(kwargs)

            def close(self):
                pass

        class _DummyClient:
            def __getitem__(self, _name):
                return object()

            def close(self):
                pass

        class _DummyDrafts:
            store = object()

        config = Config("mongodb://127.0.0.1:27017", "noteapp_test_retention_toggle")
        with (
            patch.object(bootstrap, "load_icon_data", return_value={}),
            patch.object(bootstrap, "create_client", return_value=_DummyClient()),
            patch.object(bootstrap, "MongoNoteRepository"),
            patch.object(bootstrap, "MongoCategoryRepository"),
            patch.object(bootstrap, "MongoSearchRepository"),
            patch.object(bootstrap, "MongoAttachmentStore"),
            patch.object(bootstrap, "MongoTrashRepository"),
            patch.object(bootstrap, "MongoNoteAttachmentRepository"),
            patch.object(bootstrap, "MongoAttachmentReconciler"),
            patch.object(bootstrap, "MongoReminderRepository"),
            patch.object(bootstrap, "MongoNoteStatisticsRepository"),
            patch.object(bootstrap, "AppWindow", _DummyWindow),
        ):
            runtime = bootstrap.build_runtime(config, drafts=_DummyDrafts())
            try:
                if expect_enabled:
                    assert callable(captured_kwargs["maintenance"])
                else:
                    assert captured_kwargs["maintenance"] is None
            finally:
                runtime.close()
