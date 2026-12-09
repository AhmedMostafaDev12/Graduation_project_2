"""Answer /assist with the lazy reply (spec D45; `answer_mode` "lazy", the default).

The method is `lazy_reply.py`, the same code the research runs (ml/replay/lazy_replay.py). This
module only fills its memory from the database and shows it the photos:

- memory = the patient's day so far, in their timezone (the journal's day): every kept photo
  (time, the frame vector and detector scores the glasses sent with it) and every transcript,
  cut into 30 s chunks;
- decompose → retrieve → answer with Gemini, K = 32 photos and 6 chunks (the research
  defaults);
- only the photos chosen for the answer are fetched, and faces that match no enrolled person
  are pixelated before any photo leaves the server (D20, D35);
- `source_event_ids` are the events of the photos and speech shown to the model;
- the question, the memory and the photos go to a cloud model, so the `cloud_processing`
  consent is required (spec §9); without it nothing is sent. When the model or a search fails,
  the patient hears a kind "I'm not sure" instead of an error.

Never logs the question, the answer, transcripts or photos (AI_LAYER.md rule 8): only counts.
"""

import base64
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx
import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.clients.embeddings import EmbeddingError
from app.ai.clients.vision import to_jpeg
from app.ai.inference.face_onnx import FaceImageError, load_image
from app.ai.rag import lazy_reply
from app.ai.rag.answer import NO_CLOUD_CONSENT, NOT_SURE
from app.ai.rag.assist_loop import question_language
from app.ai.registry import get_ai
from app.errors import StorageUnavailable, TransientError
from app.integrations import s3
from app.models import Event, MediaAsset, PatientProfile
from app.services.memory_service import cloud_allowed
from app.services.review_service import (
    MAX_PHOTO_BYTES,
    blur_strangers,
    enrolled_vectors,
)

logger = logging.getLogger(__name__)

PROVIDER = "gemini"
K = 32  # photos shown per question (research: --k 32)
N_CHUNKS = 6  # transcript chunks shown per question (research: --chunks 6)
FETCHERS = 8  # photos fetched and blurred in parallel
FAILURES = (
    httpx.HTTPError,
    RuntimeError,
    KeyError,
    IndexError,
    TypeError,
    EmbeddingError,
    TransientError,
    StorageUnavailable,
)


def _photo_vector(meta: dict, dim: int) -> np.ndarray:
    """The frame vector the glasses sent with the photo (float16, base64); zeros without one
    (the photo is then found only by its detections and time)."""
    try:
        vector = np.frombuffer(base64.b64decode(meta["frame_vector"]), dtype="<f2")
    except (KeyError, TypeError, ValueError):
        return np.zeros(dim, dtype=np.float32)
    if vector.shape != (dim,):
        return np.zeros(dim, dtype=np.float32)
    return lazy_reply._unit(vector.astype(np.float32))


def _detections(meta: dict) -> dict[int, float]:
    """Detector class → best score in the photo, as sent by the glasses (at least DET_MIN)."""
    out = {}
    for cls, score in (meta.get("detections") or {}).items():
        try:
            cls, score = int(cls), float(score)
        except (TypeError, ValueError):
            continue
        if score >= lazy_reply.DET_MIN and cls in lazy_reply.CLASS_NAMES:
            out[cls] = score
    return out


def _lines(event: Event) -> list[dict]:
    """A transcript as the method's lines: absolute unix times, speakers as labelled (D36)."""
    t0 = event.occurred_at.timestamp()
    segments = (event.metadata_ or {}).get("segments") or []
    if not segments:
        end = (event.ended_at or event.occurred_at).timestamp()
        return [
            {"start": t0, "end": end, "text": event.transcript_text, "kind": "speech"}
        ]
    return [
        {
            "start": t0 + float(s.get("start_s") or 0.0),
            "end": t0 + float(s.get("end_s") or 0.0),
            "text": s.get("text") or "",
            "kind": "speech",
            "person": f"Speaker {s['speaker']}" if s.get("speaker") else None,
        }
        for s in segments
        if s.get("text")
    ]


def build_memory(
    db: Session, patient_id: uuid.UUID, start: datetime, end: datetime, tz, dim: int
) -> tuple[
    lazy_reply.Memory,
    list[tuple[uuid.UUID, str]],
    list[tuple[float, float, uuid.UUID]],
]:
    """The method's memory for [start, end), with each photo's (event id, storage key) and each
    transcript's (start, end, event id) for the sources."""
    mem = lazy_reply.Memory()
    photos = []
    for media, event in db.execute(
        select(MediaAsset, Event)
        .join(Event, Event.id == MediaAsset.event_id)
        .where(
            MediaAsset.patient_id == patient_id,
            MediaAsset.asset_type == "image",
            MediaAsset.deleted_at.is_(None),
            MediaAsset.status != "discarded",
            Event.deleted_at.is_(None),
            Event.occurred_at >= start,
            Event.occurred_at < end,
        )
        .order_by(Event.occurred_at)
    ).all():
        meta = event.metadata_ or {}
        mem.add_photo(
            event.occurred_at.timestamp(),
            None,  # fetched only if chosen (load_photos)
            _photo_vector(meta, dim),
            _detections(meta),
        )
        photos.append((event.id, media.storage_key))

    lines, talks = [], []
    for event in db.scalars(
        select(Event)
        .where(
            Event.patient_id == patient_id,
            Event.event_type == "conversation_segment",
            Event.deleted_at.is_(None),
            Event.transcript_text.is_not(None),
            Event.occurred_at >= start,
            Event.occurred_at < end,
        )
        .order_by(Event.occurred_at)
    ):
        lines += _lines(event)
        ended = event.ended_at or event.occurred_at
        talks.append((event.occurred_at.timestamp(), ended.timestamp(), event.id))
    lines.sort(key=lambda line: line["start"])
    mem.add_lines(0.0, lines, tz)
    return mem, photos, talks


def load_photos(db, patient_id, mem, chosen, photos) -> list[int]:
    """Fetch the chosen photos and pixelate strangers' faces (D20, D35); → the ones loaded."""
    ai = get_ai()
    enrolled = enrolled_vectors(db, patient_id, ai.face.model_id)

    def one(i: int) -> bytes | None:
        try:
            data = s3.get_bytes(photos[i][1], MAX_PHOTO_BYTES)
            if data is None:
                return None
            blurred, _ = blur_strangers(load_image(data), ai.face.faces(data), enrolled)
        except (StorageUnavailable, FaceImageError):  # a missing photo is left out
            return None
        return to_jpeg(blurred)

    with ThreadPoolExecutor(max_workers=FETCHERS) as pool:
        for i, jpeg in zip(chosen, pool.map(one, chosen), strict=True):
            mem.photo_src[i] = jpeg
    return [i for i in chosen if mem.photo_src[i] is not None]


def answer(
    db: Session,
    patient_id: uuid.UUID,
    question: str,
    asked_at: datetime | None = None,
) -> dict:
    """asked_at: now, unless an evaluation replays a question at its own time."""
    language = question_language(question)
    code = "en" if language == "English" else "ar"
    not_sure = {"answer": NOT_SURE[code], "language": code, "source_event_ids": []}
    if not cloud_allowed(db, patient_id):
        return {**not_sure, "answer": NO_CLOUD_CONSENT[code]}

    started = time.perf_counter()
    profile = db.get(PatientProfile, patient_id)
    tz = ZoneInfo(profile.timezone if profile else "Africa/Cairo")
    asked_at = asked_at or datetime.now(UTC)
    day = datetime.combine(
        asked_at.astimezone(tz).date(), datetime.min.time(), tzinfo=tz
    )
    ai = get_ai()
    try:
        mem, photos, talks = build_memory(
            db, patient_id, day.astimezone(UTC), asked_at, tz, ai.visual.dim
        )
        if not mem.photo_t and not mem.chunk_t:
            return not_sure  # nothing recorded today: no model call
        mem.finish(ai.text_embedder)
        asked_unix = asked_at.timestamp()
        request = lazy_reply.decompose(PROVIDER, question)
        wanted = lazy_reply.classes_for(
            request["objects"] or [question], lazy_reply.CLASS_NAMES
        )
        chosen, chunks = lazy_reply.retrieve(
            mem,
            question,
            request,
            asked_unix,
            ai.visual,
            ai.text_embedder,
            K,
            N_CHUNKS,
            wanted,
        )
        shown = load_photos(db, patient_id, mem, chosen, photos)
        reply = lazy_reply.answer(
            PROVIDER,
            mem,
            question,
            shown,
            chunks,
            asked_unix,
            tz,
            lazy_reply.CLASS_NAMES,
            language,
        )
    # the patient hears "not sure", never an error: a provider or storage failure, or a
    # model reply of an unexpected shape
    except FAILURES as exc:
        logger.warning("lazy reply failed: %s", type(exc).__name__)
        return not_sure
    # counts and timings only, never the question or what was found
    logger.info(
        "lazy reply: %d photos, %d chunks in memory; showed %d photos, %d chunks; %.1fs",
        len(mem.photo_t),
        len(mem.chunk_t),
        len(shown),
        len(chunks),
        time.perf_counter() - started,
    )
    if not reply:
        return not_sure
    sources = [photos[i][0] for i in shown]
    for c in chunks:
        t0, t1 = mem.chunk_t[c]
        # the transcripts this chunk's lines came from
        sources += [
            event_id for start, end, event_id in talks if start <= t1 and end >= t0
        ]
    return {
        "answer": reply,
        "language": code,
        "source_event_ids": list(dict.fromkeys(sources)),
    }
