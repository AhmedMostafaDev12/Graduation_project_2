"""Photos, clips and audio in the private S3 bucket (spec D5, §7.2-7.4).

Upload flow: POST /patients/{id}/uploads returns a presigned PUT for a key derived from the
patient, kind and id; the phone PUTs the file to S3 directly; POST /uploads/{id}/complete
checks the object is there and creates the database row. Completing twice is harmless.
"""

import logging
import uuid
from datetime import UTC, datetime

from kombu.exceptions import OperationalError as KombuOperationalError
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.memory import frame_vectors
from app.errors import Conflict, Forbidden, NotFound
from app.integrations import s3
from app.models import (
    AudioSegment,
    AuditLog,
    Encounter,
    EnrolledPerson,
    Event,
    FrameVectorFile,
    MediaAsset,
    User,
)
from app.oauth2 import PatientAccess
from app.schemas.media import (
    CONTENT_TYPES,
    MediaEvent,
    MediaEventPerson,
    MediaOut,
    MediaView,
    UploadComplete,
    UploadDone,
    UploadOut,
    UploadRequest,
)
from app.services import vision_memory

logger = logging.getLogger(__name__)


def storage_key(
    patient_id: uuid.UUID, kind: str, upload_id: uuid.UUID, content_type: str
) -> str:
    folder = kind  # media | audio | frame_vectors
    return f"patients/{patient_id}/{folder}/{upload_id}.{CONTENT_TYPES[content_type]}"


def request_upload(access: PatientAccess, data: UploadRequest) -> UploadOut:
    if data.kind in ("audio", "frame_vectors") and access.permission != "device":
        raise Forbidden(
            f"Only the patient's phone uploads {data.kind}.", code="DEVICE_ONLY"
        )
    key = storage_key(access.patient_id, data.kind, data.id, data.content_type)
    return UploadOut(
        id=data.id,
        key=key,
        upload_url=s3.presign_put(key, data.content_type),
        headers={"Content-Type": data.content_type},
        expires_in=s3.UPLOAD_URL_SECONDS,
    )


def _already_done(db: Session, model, upload_id: uuid.UUID, patient_id: uuid.UUID):
    row = db.get(model, upload_id)
    if row is not None and row.patient_id != patient_id:
        raise Conflict("This id is already used.", code="ID_IN_USE")
    return row


def complete_upload(
    db: Session, access: PatientAccess, upload_id: uuid.UUID, data: UploadComplete
) -> UploadDone:
    patient_id = access.patient_id
    key = storage_key(patient_id, data.kind, upload_id, data.content_type)

    if data.kind == "audio":
        if access.permission != "device":
            raise Forbidden(
                "Only the patient's phone uploads audio.", code="DEVICE_ONLY"
            )
        segment = _already_done(db, AudioSegment, upload_id, patient_id)
        if segment is None:
            if not s3.exists(key):
                raise Conflict(
                    "The file hasn't reached storage yet.", code="UPLOAD_MISSING"
                )
            segment = AudioSegment(
                id=upload_id,
                patient_id=patient_id,
                device_id=access.principal.device.id,
                started_at=data.started_at,
                ended_at=data.ended_at,
                storage_key=key,
                status="uploaded",
            )
            db.add(segment)
            db.commit()
        status = segment.status  # what the phone sees; the task changes it afterwards
        if status == "uploaded":
            # rule 1: enqueue only after the commit, so the worker finds the row
            _enqueue_transcription(segment.id)
        return UploadDone(id=upload_id, kind="audio", status=status)

    if data.kind == "frame_vectors":
        return _complete_frame_vectors(db, access, upload_id, key, data)

    asset = _already_done(db, MediaAsset, upload_id, patient_id)
    if asset is None:
        event = db.get(Event, data.event_id)
        if event is None or event.patient_id != patient_id:
            raise NotFound(
                "Event not found. Send it through events:batch first.",
                code="EVENT_NOT_FOUND",
            )
        if not s3.exists(key):
            raise Conflict(
                "The file hasn't reached storage yet.", code="UPLOAD_MISSING"
            )
        requested = data.trigger == "user_requested"
        asset = MediaAsset(
            id=upload_id,
            patient_id=patient_id,
            event_id=data.event_id,
            asset_type="video" if data.content_type.startswith("video/") else "image",
            storage_key=key,
            trigger=data.trigger,
            duration_seconds=data.duration_seconds,
            # the patient asked for it: no review, kept (spec §7.4); the rest waits for review
            status="confirmed" if requested else "pending_review",
            retention_policy="keep_indefinitely" if requested else None,
        )
        db.add(asset)
        db.commit()
        # rule 1: enqueue only after the commit, so the worker finds the row
        _enqueue_thumbnail(asset.id)
        from app.services.review_service import review_at_capture

        # D45: documents and medication photos now; the others when a search first needs them
        if (
            asset.status == "pending_review"
            and asset.asset_type == "image"
            and review_at_capture(
                data.trigger, (event.metadata_ or {}).get("gate_rule")
            )
        ):
            _enqueue_review(asset.id)
    return UploadDone(id=upload_id, kind="media", status=asset.status)


def _complete_frame_vectors(
    db: Session,
    access: PatientAccess,
    upload_id: uuid.UUID,
    key: str,
    data: UploadComplete,
) -> UploadDone:
    """An hour of every frame's vector (spec D41, tier 2): the file is checked, not stored in
    Postgres; the row points at it. One file per device and hour."""
    if access.permission != "device":
        raise Forbidden(
            "Only the patient's phone uploads frame_vectors.", code="DEVICE_ONLY"
        )
    patient_id = access.patient_id
    row = _already_done(db, FrameVectorFile, upload_id, patient_id)
    if row is None:
        content = s3.get_bytes(key, frame_vectors.MAX_BYTES) if s3.exists(key) else None
        if content is None:
            raise Conflict(
                "The file hasn't reached storage yet.", code="UPLOAD_MISSING"
            )
        try:
            found = frame_vectors.unpack(content)
        except frame_vectors.BadFrameVectorFile as exc:
            s3.delete(key)
            raise Conflict(f"Not a frame-vector file: {exc}", code="BAD_FILE") from exc
        if found.hour_start != data.hour_start:
            s3.delete(key)
            raise Conflict("The file's hour doesn't match hour_start.", code="BAD_FILE")
        device_id = access.principal.device.id
        taken = db.scalars(
            select(FrameVectorFile.id).where(
                FrameVectorFile.patient_id == patient_id,
                FrameVectorFile.device_id == device_id,
                FrameVectorFile.hour_start == data.hour_start,
            )
        ).first()
        if taken is not None:
            raise Conflict("This hour already has a file.", code="HOUR_STORED")
        db.add(
            FrameVectorFile(
                id=upload_id,
                patient_id=patient_id,
                device_id=device_id,
                hour_start=data.hour_start,
                frame_count=len(found.seconds),
                model_id=found.model_id,
                dim=int(found.vectors.shape[1]),
                storage_key=key,
            )
        )
        db.commit()
    return UploadDone(id=upload_id, kind="frame_vectors", status="stored")


def _enqueue_thumbnail(media_id: uuid.UUID) -> None:
    """Never fails the upload: if Redis is down, the media.backfill_thumbnails sweep
    picks the item up later."""
    from app.workers.tasks.media import make_thumbnail  # the API only needs it here

    try:
        make_thumbnail.delay(str(media_id))  # IDs only (rule 2)
    except (KombuOperationalError, RedisError):
        logger.warning("thumbnail not queued; the backfill sweep will retry")


def _enqueue_review(media_id: uuid.UUID) -> None:
    """Never fails the upload: if Redis is down, the review.backfill sweep picks the photo
    up later (phase 8.3)."""
    from app.workers.tasks.review import review_media

    try:
        review_media.delay(str(media_id))  # IDs only (rule 2)
    except (KombuOperationalError, RedisError):
        logger.warning("review not queued; the backfill sweep will retry")


def _enqueue_transcription(segment_id: uuid.UUID) -> None:
    """Never fails the upload: if Redis is down, the transcribe.backfill sweep picks the
    segment up later (phase 7.4)."""
    from app.workers.tasks.transcription import transcribe_segment

    try:
        transcribe_segment.delay(str(segment_id))  # IDs only (rule 2)
    except (KombuOperationalError, RedisError):
        logger.warning("transcription not queued; the backfill sweep will retry")


def audit(db: Session, access: PatientAccess, action: str, media_ids: list) -> None:
    """Who looked at or removed photos: one row per photo, added in one bulk insert.
    A phone acts on behalf of its patient. The caller commits."""
    actor = access.principal.user.id if access.principal.user else access.patient_id
    db.add_all(
        AuditLog(
            actor_user_id=actor, action=action, entity_type="media", entity_id=media_id
        )
        for media_id in media_ids
    )


def _audit(db: Session, access: PatientAccess, action: str, media: MediaAsset) -> None:
    audit(db, access, action, [media.id])


def get_media(db: Session, patient_id: uuid.UUID, media_id: uuid.UUID) -> MediaAsset:
    media = db.get(MediaAsset, media_id)
    if media is None or media.patient_id != patient_id or media.deleted_at is not None:
        raise NotFound("Media not found.", code="MEDIA_NOT_FOUND")
    return media


def view(db: Session, access: PatientAccess, media_id: uuid.UUID) -> MediaView:
    media = get_media(db, access.patient_id, media_id)
    url = s3.presign_get(media.storage_key)
    _audit(db, access, "media.view", media)
    db.commit()
    return MediaView(
        **MediaOut.model_validate(media, from_attributes=True).model_dump(),
        url=url,
        url_expires_in=s3.VIEW_URL_SECONDS,
        event=_event_summary(db, media.event_id),
    )


def _event_summary(db: Session, event_id: uuid.UUID) -> MediaEvent | None:
    """C13 "Encounter with Ahmed (son) · Thu 1 Oct 09:15", wherever the photo is opened."""
    event = db.get(Event, event_id)
    if event is None:
        return None
    person_id = event.person_id
    if person_id is None and event.encounter_id:
        person_id = db.scalar(
            select(Encounter.person_id).where(Encounter.id == event.encounter_id)
        )
    person = db.get(EnrolledPerson, person_id) if person_id else None
    return MediaEvent(
        id=event.id,
        event_type=event.event_type,
        occurred_at=event.occurred_at,
        person=MediaEventPerson(
            id=person.id, name=person.name, relationship=person.relationship
        )
        if person
        else None,
    )


def pin(db: Session, media: MediaAsset, caregiver: User) -> MediaOut:
    """Keep this photo for good (spec D10): no 30-day expiry."""
    media.retention_policy = "keep_indefinitely"
    media.expires_at = None
    media.pinned_by = caregiver.id
    if media.status == "pending_review":
        media.status = "confirmed"
        media.reviewed_at = datetime.now(UTC)
    db.commit()
    db.refresh(media)
    return MediaOut.model_validate(media, from_attributes=True)


def delete(db: Session, access: PatientAccess, media: MediaAsset) -> None:
    s3.delete(media.storage_key)
    if media.thumbnail_key:
        s3.delete(media.thumbnail_key)
    media.deleted_at = datetime.now(UTC)
    vision_memory.forget_media(db, [media.id], media.deleted_at)  # spec §8
    _audit(db, access, "media.delete", media)
    db.commit()
