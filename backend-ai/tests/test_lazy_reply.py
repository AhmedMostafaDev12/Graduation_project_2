"""Spec D45: /assist answered by the lazy reply (app/ai/rag/lazy_reply.py, the research method)
over the patient's day.

Embedders and faces are fakes and the model calls are scripted, so no real AI API is called
(AI_LAYER.md rule 9)."""

import base64
import io
import json
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import numpy as np
from PIL import Image
from sqlalchemy import update

from app.ai import fakes
from app.ai.interfaces import Face
from app.ai.rag import answer as answer_module
from app.ai.rag import lazy_answer, lazy_reply
from app.config import settings
from app.models import ConsentRecord, Event, MediaAsset
from tests.conftest import API, create_patient, image_bytes, register_and_login

TZ = ZoneInfo("Africa/Cairo")  # the patient's timezone (the default)
ASKED = datetime(2026, 12, 9, 12, 0, tzinfo=TZ)
RED = (255, 0, 0)


class StrangerFaces:
    """Finds one face that matches no enrolled person in every photo."""

    model_id = "fake-face"

    def faces(self, image: bytes) -> list[Face]:
        return [Face((10, 10, 60, 60), 0.9, ((0, 0),) * 5, [1.0] + [0.0] * 511)]


class Models:
    text_embedder = fakes.FakeTextEmbedder()
    visual = fakes.FakeVisualTextEmbedder()
    face = StrangerFaces()


class ScriptedModel:
    """Stands in for lazy_reply.ask_model: the request first, then the answer."""

    def __init__(self, objects, reply="Your keys are on the kitchen table."):
        self.objects, self.reply, self.calls = objects, reply, []

    def __call__(self, provider, system, parts, json_schema=None, timeout_s=120.0):
        self.calls.append((provider, system, parts, json_schema))
        if isinstance(self.reply, Exception):
            raise self.reply
        if json_schema:
            return json.dumps({"speech": "where the keys are", "objects": self.objects})
        return self.reply


def _vector(words: str) -> str:
    vector = np.asarray(fakes.fake_visual_vector(words), dtype="<f2")
    return base64.b64encode(vector.tobytes()).decode("ascii")


def _day(client, worker_session, fake_s3):
    """A patient's morning: two photos and a conversation before the question at 12:00, one
    photo and a conversation after it, and a photo from the day before."""
    manager = register_and_login(client)
    patient_id = uuid.UUID(create_patient(client, manager)["id"])
    ids = {}
    with worker_session() as db:

        def photo(key, at, words, detections):
            event_id, media_id = uuid.uuid4(), uuid.uuid4()
            storage_key = f"patients/{patient_id}/media/{media_id}.jpg"
            fake_s3.put_bytes(storage_key, image_bytes(), "image/jpeg")
            db.add(
                Event(
                    id=event_id,
                    patient_id=patient_id,
                    source="glasses",
                    event_type="notable_moment_captured",
                    occurred_at=at,
                    metadata_={
                        "gate_rule": "important_object",
                        "seen": ["keys"],
                        "frame_vector": _vector(words),
                        "detections": detections,
                    },
                )
            )
            db.flush()
            db.add(
                MediaAsset(
                    id=media_id,
                    patient_id=patient_id,
                    event_id=event_id,
                    asset_type="image",
                    storage_key=storage_key,
                    trigger="salient_frame",
                    status="pending_review",
                )
            )
            ids[key] = event_id

        def talk(key, at, text):
            event_id = uuid.uuid4()
            db.add(
                Event(
                    id=event_id,
                    patient_id=patient_id,
                    source="glasses",
                    event_type="conversation_segment",
                    occurred_at=at,
                    ended_at=at + timedelta(seconds=20),
                    transcript_text=text,
                    language="en",
                    metadata_={
                        "segments": [
                            {
                                "start_s": 0.0,
                                "end_s": 20.0,
                                "speaker": "A",
                                "text": text,
                            }
                        ]
                    },
                )
            )
            ids[key] = event_id

        photo(
            "keys",
            ASKED - timedelta(hours=1),
            "keys on the kitchen table",
            {"80": 0.91, "60": 0.7, "0": 0.95},
        )
        photo("tv", ASKED - timedelta(minutes=30), "a tv by the couch", {"62": 0.8})
        photo("later", ASKED + timedelta(minutes=30), "keys in a bag", {"80": 0.9})
        photo("yesterday", ASKED - timedelta(days=1), "keys on a shelf", {"80": 0.9})
        talk("said", ASKED - timedelta(minutes=59), "I left the keys by the kettle")
        talk("said_later", ASKED + timedelta(hours=1), "the keys are in my bag")
        db.commit()
    return manager, patient_id, ids


def _use(monkeypatch, model):
    monkeypatch.setattr(lazy_answer, "get_ai", lambda: Models())
    monkeypatch.setattr(lazy_reply, "ask_model", model)
    blurred = []

    def blur_strangers(photo, faces, enrolled):
        blurred.append((faces, len(enrolled)))
        return Image.new("RGB", photo.size, RED), len(faces)

    monkeypatch.setattr(lazy_answer, "blur_strangers", blur_strangers)
    return blurred


def test_the_detector_classes_are_the_glasses_contract():
    names = lazy_reply.CLASS_NAMES
    assert len(names) == 87 and names[0] == "person" and names[67] == "cell phone"
    assert [names[i] for i in range(80, 87)] == [
        "keys",
        "glasses",
        "wallet",
        "pill_box",
        "stove",
        "text",
        "hand",
    ]
    assert lazy_reply.classes_for(["keys on a table"], names) == {80}
    assert lazy_reply.classes_for(["my medicine"], names) == {83}


def test_the_lazy_reply_answers_from_the_days_photos_and_speech(
    client, worker_session, fake_s3, monkeypatch
):
    _, patient_id, ids = _day(client, worker_session, fake_s3)
    model = ScriptedModel(["keys on the kitchen table"])
    blurred = _use(monkeypatch, model)
    with worker_session() as db:
        out = lazy_answer.answer(db, patient_id, "Where are my keys?", asked_at=ASKED)

    assert out["answer"] == "Your keys are on the kitchen table."
    assert out["language"] == "en"
    # the photos and the speech shown, never what came after the question or the day before
    assert set(out["source_event_ids"]) == {ids["keys"], ids["tv"], ids["said"]}

    (decompose, *_), (provider, system, parts, schema) = model.calls
    assert decompose == provider == "gemini" and schema is None
    assert "asked at 12:00" in system and "in English" in system
    texts = [v for kind, v in parts if kind == "text"]
    images = [v for kind, v in parts if kind == "image"]
    assert len(images) == 2
    assert (
        "Photo 1, taken at 11:00:00 (the glasses' detector saw: keys, dining table):"
        in texts
    )
    assert any(
        "[11:01:00] Speaker A: I left the keys by the kettle" in t for t in texts
    )
    assert texts[-1] == "Question: Where are my keys?"
    # every photo sent went through the stranger blur first (D20, D35)
    assert len(blurred) == 2 and all(faces and n == 0 for faces, n in blurred)
    for jpeg in images:
        assert Image.open(io.BytesIO(jpeg)).convert("RGB").getpixel((5, 5))[0] > 240


def test_the_answer_follows_the_questions_language(
    client, worker_session, fake_s3, monkeypatch
):
    _, patient_id, _ = _day(client, worker_session, fake_s3)
    model = ScriptedModel([], reply="مفاتيحك على ترابيزة المطبخ.")
    _use(monkeypatch, model)
    with worker_session() as db:
        out = lazy_answer.answer(db, patient_id, "فين المفاتيح؟", asked_at=ASKED)
    assert out["language"] == "ar"
    assert "in Egyptian Arabic" in model.calls[-1][1]


def test_no_cloud_consent_sends_nothing(client, worker_session, fake_s3, monkeypatch):
    _, patient_id, _ = _day(client, worker_session, fake_s3)
    model = ScriptedModel(["keys"])
    _use(monkeypatch, model)
    with worker_session() as db:
        db.execute(
            update(ConsentRecord)
            .where(ConsentRecord.patient_id == patient_id)
            .values(revoked_at=datetime.now(UTC))
        )
        db.commit()
        out = lazy_answer.answer(db, patient_id, "Where are my keys?", asked_at=ASKED)
    assert out["answer"] == answer_module.NO_CLOUD_CONSENT["en"]
    assert model.calls == []


def test_a_failed_model_call_gives_a_kind_not_sure(
    client, worker_session, fake_s3, monkeypatch
):
    _, patient_id, _ = _day(client, worker_session, fake_s3)
    _use(monkeypatch, ScriptedModel(["keys"], reply=httpx.ConnectError("down")))
    with worker_session() as db:
        out = lazy_answer.answer(db, patient_id, "Where are my keys?", asked_at=ASKED)
    assert out == {
        "answer": answer_module.NOT_SURE["en"],
        "language": "en",
        "source_event_ids": [],
    }


def test_an_empty_day_costs_no_model_call(client, worker_session, monkeypatch):
    manager = register_and_login(client)
    patient_id = uuid.UUID(create_patient(client, manager)["id"])
    model = ScriptedModel(["keys"])
    _use(monkeypatch, model)
    with worker_session() as db:
        out = lazy_answer.answer(db, patient_id, "Where are my keys?", asked_at=ASKED)
    assert out["answer"] == answer_module.NOT_SURE["en"] and model.calls == []


def test_assist_uses_the_answer_mode(client, monkeypatch):
    manager = register_and_login(client)
    patient_id = create_patient(client, manager)["id"]
    called = []
    monkeypatch.setattr(
        lazy_answer,
        "answer",
        lambda db, pid, q: (
            called.append("lazy")
            or {"answer": "lazy", "language": "en", "source_event_ids": []}
        ),
    )
    monkeypatch.setattr(
        answer_module,
        "answer",
        lambda db, pid, q: (
            called.append("agent")
            or {"answer": "agent", "language": "en", "source_event_ids": []}
        ),
    )
    url, body = f"{API}/patients/{patient_id}/assist", {"question": "Where?"}
    assert settings.answer_mode == "lazy"  # the default
    client.post(url, json=body, headers=manager["headers"])
    monkeypatch.setattr(settings, "answer_mode", "agent")
    client.post(url, json=body, headers=manager["headers"])
    assert called == ["lazy", "agent"]


def test_the_journal_does_not_send_frame_vectors(client, worker_session, fake_s3):
    manager, patient_id, ids = _day(client, worker_session, fake_s3)
    response = client.get(
        f"{API}/patients/{patient_id}/journal",
        params={"date": ASKED.date().isoformat()},
        headers=manager["headers"],
    )
    assert response.status_code == 200, response.text
    entry = next(e for e in response.json()["entries"] if e["id"] == str(ids["keys"]))
    assert "frame_vector" not in entry["metadata"]
    assert entry["metadata"]["seen"] == ["keys"]
