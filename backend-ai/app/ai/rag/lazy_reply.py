"""The lazy reply (spec D45): answer a question by looking at the stored photos and what was said
only when it is asked (query-time memory, inspired by Video-RAG, Luo et al. 2024).

This is the research method of `ml/replay/lazy_replay.py`, which imports this module, so the
product and the paper's experiments run the same code: any change here changes the research
results. The product fills `Memory` from the database (`lazy_answer.py`); the research fills it
from SuperMemory-VQA recordings.

1. **Decompose** (one text-only call, Video-RAG's "query decouple"): the model writes what to
   look for: a sentence of speech that would answer it and up to five physical things to see.
2. **Retrieve**, only from memory recorded before the question was asked:
   - speech: 30 s transcript chunks, ranked by text-embedding similarity to the question and the
     speech request;
   - sight: kept photos, ranked by MobileCLIP similarity to "a photo of {thing}" for each thing
     the model named, and to the question itself;
   - time: kept photos taken during the best transcript chunks (what was seen while it was said);
   - objects: photos where the on-glasses YOLO saw a class the request names;
   - read text (research `--ocr` only): photos with read text that look like the question, and
     photos whose text contains one of its words.
   The rankings are fused with reciprocal rank fusion; chosen photos are at least 30 s apart;
   the best K are shown in time order.
3. **Answer** (one multi-image call): the K photos with their times (and the detector's tags)
   plus the transcript chunks.
"""

import base64
import collections
import io
import json
import logging
import time
from datetime import UTC, datetime

import httpx
import numpy as np
from PIL import Image

from app.ai.clients.groq import GROQ_URL, THINK
from app.ai.clients.llm import GEMINI_URL
from app.config import settings

logger = logging.getLogger(__name__)

CHUNK_S = 30.0  # transcript chunk length (Video-RAG: 30 s)
RRF_K = 60
SPREAD_S = 30.0  # chosen photos at least this far apart: top photos otherwise cluster in one moment
TEXT_CLASS = 85  # the detector's "text" class
READING_WORDS = (
    "name",
    "printed",
    "written",
    "label",
    "text",
    "website",
    "address",
    "number",
    "logo",
    "brand",
    "read",
    "say on",
)
PHOTO_SIDE = 768  # pixels of the longest side sent at answer time
DET_MIN = 0.25  # a YOLO class counts as present in a photo at this score
NOT_TAGS = {"person", "hand"}  # in almost every photo: no help for finding one
# words a question or the model may use → the detector's class names
SYNONYMS = {
    "phone": "cell phone",
    "mobile": "cell phone",
    "smartphone": "cell phone",
    "key": "keys",
    "medicine": "pill_box",
    "medication": "pill_box",
    "pill": "pill_box",
    "pills": "pill_box",
    "tablet": "pill_box",
    "fridge": "refrigerator",
    "television": "tv",
    "spectacles": "glasses",
    "mug": "cup",
    "sofa": "couch",
    "purse": "wallet",
    "can": "bottle",
    "soda": "bottle",
}
OCR_CAPTION = 200  # characters of read text shown with a photo at answer time
# question words that say nothing about what is written
STOP = {
    "what",
    "where",
    "when",
    "which",
    "whose",
    "that",
    "this",
    "these",
    "those",
    "with",
    "from",
    "have",
    "after",
    "before",
    "today",
    "earlier",
    "name",
    "called",
    "said",
    "tell",
    "told",
    "many",
    "much",
    "some",
    "were",
    "been",
    "your",
    "would",
    "could",
    "should",
    "will",
    "also",
    "only",
    "time",
    "last",
    "first",
    "place",
    "thing",
    "things",
    "there",
    "their",
    "they",
    "them",
    "then",
    "than",
    "into",
    "about",
    "just",
    "does",
    "doing",
    "printed",
    "written",
    "label",
    "text",
    "read",
}

# The glasses' detector classes (spec D42): ids 0-79 are COCO's 80 classes in the standard
# order, 80-86 Remori's own. The ids are a contract with the glasses.
CLASS_NAMES: dict[int, str] = dict(
    enumerate(
        (
            "person",
            "bicycle",
            "car",
            "motorcycle",
            "airplane",
            "bus",
            "train",
            "truck",
            "boat",
            "traffic light",
            "fire hydrant",
            "stop sign",
            "parking meter",
            "bench",
            "bird",
            "cat",
            "dog",
            "horse",
            "sheep",
            "cow",
            "elephant",
            "bear",
            "zebra",
            "giraffe",
            "backpack",
            "umbrella",
            "handbag",
            "tie",
            "suitcase",
            "frisbee",
            "skis",
            "snowboard",
            "sports ball",
            "kite",
            "baseball bat",
            "baseball glove",
            "skateboard",
            "surfboard",
            "tennis racket",
            "bottle",
            "wine glass",
            "cup",
            "fork",
            "knife",
            "spoon",
            "bowl",
            "banana",
            "apple",
            "sandwich",
            "orange",
            "broccoli",
            "carrot",
            "hot dog",
            "pizza",
            "donut",
            "cake",
            "chair",
            "couch",
            "potted plant",
            "bed",
            "dining table",
            "toilet",
            "tv",
            "laptop",
            "mouse",
            "remote",
            "keyboard",
            "cell phone",
            "microwave",
            "oven",
            "toaster",
            "sink",
            "refrigerator",
            "book",
            "clock",
            "vase",
            "scissors",
            "teddy bear",
            "hair drier",
            "toothbrush",
            "keys",
            "glasses",
            "wallet",
            "pill_box",
            "stove",
            "text",
            "hand",
        )
    )
)


def classes_for(phrases: list[str], names: dict[int, str]) -> set[int]:
    """Detector classes named by free-text phrases ("keys on a table" → keys, dining table)."""
    out = set()
    for phrase in phrases:
        words = [w.strip(".,?!'\"").lower() for w in phrase.replace("_", " ").split()]
        words = [SYNONYMS.get(w) or SYNONYMS.get(w.rstrip("s")) or w for w in words]
        text = " " + " ".join(words) + " "
        for cid, name in names.items():
            n = name.replace("_", " ").lower()
            if name.lower() in NOT_TAGS:
                continue
            if (
                f" {n} " in text
                or f" {n}s " in text
                or (n.endswith("s") and f" {n[:-1]} " in text)
                or name in words
            ):
                out.add(cid)
    return out


def words_of(text: str) -> set[str]:
    """Lower-case words of at least four letters or digits, without question words."""
    return {
        w
        for w in "".join(ch.lower() if ch.isalnum() else " " for ch in text).split()
        if len(w) >= 4 and w not in STOP
    }


DECOMPOSE_PROMPT = """You help a memory assistant answer a question about the wearer's own day,
recorded by smart glasses. Do not answer the question. Say what to look for in the memory:
- "speech": one sentence describing what someone may have said that answers the question, or
  "" if speech will not help;
- "objects": up to five short names of physical things, people or places that should be visible
  in a photo that answers the question (e.g. "pizza box", "keys on a table", "refrigerator"),
  or [] if nothing visible will help. Name only things that could really be in the wearer's home
  or the place the question mentions; never name people (people cannot be searched by name in
  photos).
Reply with JSON only."""
DECOMPOSE_SCHEMA = {
    "type": "object",
    "properties": {
        "speech": {"type": "string"},
        "objects": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
    },
    "required": ["speech", "objects"],
}

ANSWER_PROMPT = """You are the memory of the person wearing smart glasses. Answer their question
from the evidence below only: photos the glasses kept (with the time each was taken) and
excerpts of what was said (with times and speakers). The question was asked at {asked}.
Answer in one or two short sentences, in {language}, as if speaking to the wearer. If the evidence
does not answer the question, say that you are not sure or have no record of it; never guess.
Use only what happened before the question was asked."""


# ----- memory: what the gate stored -----


class Memory:
    """Kept photos + their vectors + 30 s transcript chunks, with absolute unix times."""

    def __init__(self):
        self.photo_t: list[float] = []
        self.photo_src: list = []  # the photo shown at answer time: a file path or JPEG bytes
        self.photo_vec: list[np.ndarray] = []
        self.photo_det: list[
            dict[int, float]
        ] = []  # YOLO class → best score in the photo
        self.photo_ocr: list[
            str
        ] = []  # text read in the photo ("" without OCR or no text)
        self.photo_words: list[set[str]] = []
        self.ocr_idx: list[int] = []  # photos with read text
        self.chunk_t: list[tuple[float, float]] = []
        self.chunk_text: list[str] = []
        self.chunk_vec: np.ndarray | None = None

    def add_photo(self, t, src, vector, detections, text=""):
        """detections: YOLO class → best score in the photo (at least DET_MIN)."""
        self.photo_t.append(t)
        self.photo_src.append(src)
        self.photo_vec.append(vector)
        self.photo_det.append(detections)
        self.photo_ocr.append(text)
        self.photo_words.append(words_of(text))

    def add_lines(self, start_unix, lines, tz):
        """Transcript lines in time order ({start, end, text, kind, person}, seconds after
        start_unix) → chunks of about CHUNK_S seconds."""
        cur, c0 = [], None
        for ln in lines:
            if c0 is None:
                c0 = ln["start"]
            if ln["start"] - c0 >= CHUNK_S and cur:
                self._chunk(start_unix, cur, tz)
                cur, c0 = [], ln["start"]
            cur.append(ln)
        if cur:
            self._chunk(start_unix, cur, tz)

    def _chunk(self, start_unix, lines, tz):
        def fmt(line):
            who = line.get("person") or "?"
            text = (
                line["text"]
                if line.get("kind") == "speech"
                else f"[sound: {line['text']}]"
            )
            return f"{who}: {text}" if line.get("kind") == "speech" else text

        t0, t1 = start_unix + lines[0]["start"], start_unix + lines[-1]["end"]
        when = datetime.fromtimestamp(t0, UTC).astimezone(tz).strftime("%H:%M:%S")
        self.chunk_t.append((t0, t1))
        self.chunk_text.append(f"[{when}] " + " ".join(fmt(x) for x in lines))

    def finish(self, text_embedder):
        self.photo_vec = (
            np.stack(self.photo_vec) if self.photo_vec else np.zeros((0, 512))
        )
        vecs = []
        for i in range(0, len(self.chunk_text), 64):
            vecs.extend(text_embedder.embed(self.chunk_text[i : i + 64]))
        self.chunk_vec = _unit(np.array(vecs, dtype=np.float32))
        self.ocr_idx = [i for i, text in enumerate(self.photo_ocr) if text]


def _unit(m):
    return m / np.maximum(np.linalg.norm(m, axis=-1, keepdims=True), 1e-9)


# ----- retrieval -----


def rrf(rankings: list[list[int]]) -> list[int]:
    score = collections.defaultdict(float)
    for ranked in rankings:
        for r, i in enumerate(ranked):
            score[i] += 1.0 / (RRF_K + r + 1)
    return sorted(score, key=lambda i: -score[i])


def retrieve(
    mem,
    question,
    request,
    asked_unix,
    clip_text,
    text_embedder,
    k,
    n_chunks,
    wanted=frozenset(),
    spread_s=SPREAD_S,
):
    """→ (photo indices in time order, chunk indices in time order). `wanted`: YOLO classes the
    request names; photos where the detector saw them form one more ranking (Video-RAG's DET).
    Chosen photos are at least `spread_s` apart (measured: with 32 photos, evidence for 16 of 21
    visual questions instead of 9 without spreading)."""
    photos = [i for i, t in enumerate(mem.photo_t) if t <= asked_unix]
    chunks = [i for i, (_, t1) in enumerate(mem.chunk_t) if t1 <= asked_unix]
    reading = any(w in question.lower() for w in READING_WORDS)
    objects = [
        o for o in request.get("objects", [])[:5] if not o.lower().startswith("person")
    ]
    rankings = []

    # speech: question (+ speech request) against transcript chunks
    best_chunks = []
    if chunks:
        queries = [question] + ([request["speech"]] if request.get("speech") else [])
        qv = _unit(np.array(text_embedder.embed(queries), dtype=np.float32))
        sims = (mem.chunk_vec[chunks] @ qv.T).max(axis=1)
        best_chunks = [chunks[j] for j in np.argsort(-sims)[:n_chunks]]

    # sight: each named thing, and the question itself, against the kept photos
    if photos:
        pv = mem.photo_vec[photos]
        texts = [f"a photo of {o}" for o in objects] + [question]
        tv = _unit(np.array(clip_text.embed_text(texts), dtype=np.float32))
        sims = pv @ tv.T
        for col in sims.T:  # one ranking per text
            rankings.append([photos[j] for j in np.argsort(-col)[: 4 * k]])
        looks = dict(
            zip(photos, sims.max(axis=1), strict=True)
        )  # best CLIP match per photo

    # objects: photos where the on-glasses YOLO saw a class the request names, best score first
    for cid in wanted:
        seen = sorted(
            (i for i in photos if cid in mem.photo_det[i]),
            key=lambda i: -mem.photo_det[i][cid],
        )
        if seen:
            rankings.append(seen[: 4 * k])

    if mem.ocr_idx:
        # read text (--ocr): a question about a name or writing favours photos with read text that
        # look most like the question (counted twice). Person 10 session 3 found nothing new: the
        # read text was one T-shirt and "Luna" once, and the two extra "evidence" photos were the
        # T-shirt during the door interruption (the worker out of view; his name only in speech) ...
        if reading:
            with_text = sorted(
                (i for i in photos if mem.photo_ocr[i]), key=lambda i: -looks[i]
            )
            if with_text:
                rankings += [with_text[: 4 * k]] * 2
        # ... and any question favours photos whose text contains its words ("Brita", "Advil")
        asked = words_of(" ".join([question, *objects]))
        lexical = sorted(
            (i for i in photos if mem.photo_words[i] & asked),
            key=lambda i: -len(mem.photo_words[i] & asked),
        )
        if lexical:
            rankings.append(lexical[: 4 * k])
    elif reading:
        # without OCR: photos where the on-glasses YOLO saw text (counted twice)
        with_text = sorted(
            (i for i in photos if TEXT_CLASS in mem.photo_det[i]),
            key=lambda i: (
                -(
                    mem.photo_det[i][TEXT_CLASS]
                    + sum(mem.photo_det[i].get(c, 0.0) for c in wanted)
                )
            ),
        )
        if with_text:
            rankings += [with_text[: 4 * k]] * 2

    # time: photos taken while the best chunks were being said (±10 s)
    for c in best_chunks:
        t0, t1 = mem.chunk_t[c]
        near = [i for i in photos if t0 - 10 <= mem.photo_t[i] <= t1 + 10]
        if near:
            rankings.append(near)

    chosen = []
    for i in rrf(rankings):
        if all(abs(mem.photo_t[i] - mem.photo_t[j]) >= spread_s for j in chosen):
            chosen.append(i)
        if len(chosen) == k:
            break
    return sorted(chosen, key=lambda i: mem.photo_t[i]), sorted(
        best_chunks, key=lambda c: mem.chunk_t[c][0]
    )


# ----- model calls -----


def _open(src) -> Image.Image:
    """A photo from a file path or JPEG bytes."""
    return Image.open(io.BytesIO(src) if isinstance(src, bytes) else src)


def _jpeg(src) -> str:
    """A photo (path or bytes) or an already-built image (PIL) → base64 JPEG."""
    im = (
        src.convert("RGB")
        if isinstance(src, Image.Image)
        else _open(src).convert("RGB")
    )
    if not isinstance(src, Image.Image):
        im.thumbnail((PHOTO_SIDE, PHOTO_SIDE))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode("ascii")


GRID_TILE = 512  # pixels per photo in a grid
GROQ_MAX_IMAGES = 3  # Groq's Qwen3.6-27B accepts at most 3 images per request


def grid(paths: list, labels: list[str]) -> Image.Image:
    """Up to 4 photos as one 2×2 image, each tile labelled (for providers that cap images)."""
    from PIL import ImageDraw, ImageFont

    cell = GRID_TILE
    out = Image.new("RGB", (2 * cell, 2 * cell), "black")
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/arialbd.ttf", 26)
    except OSError:
        font = ImageFont.load_default()
    for n, (path, label) in enumerate(zip(paths, labels, strict=True)):
        im = _open(path).convert("RGB")
        im.thumbnail((cell, cell))
        x, y = (
            (n % 2) * cell + (cell - im.width) // 2,
            (n // 2) * cell + (cell - im.height) // 2,
        )
        out.paste(im, (x, y))
        d = ImageDraw.Draw(out)
        d.rectangle(
            (x, y, x + d.textlength(label, font=font) + 12, y + 34), fill="black"
        )
        d.text((x + 6, y + 3), label, font=font, fill="yellow")
    return out


def ask_model(provider, system, parts, json_schema=None, timeout_s=120.0):
    """One call with text and images. parts: list of ("text", str) or ("image", path or bytes)."""
    for attempt in range(3):
        try:
            if provider == "gemini":
                content = [
                    {"inlineData": {"mimeType": "image/jpeg", "data": _jpeg(v)}}
                    if kind == "image"
                    else {"text": v}
                    for kind, v in parts
                ]
                body = {
                    "systemInstruction": {"parts": [{"text": system}]},
                    "contents": [{"role": "user", "parts": content}],
                    "generationConfig": {
                        "temperature": 0.0,
                        "thinkingConfig": {"thinkingLevel": "low"},
                    },
                }
                if json_schema:
                    body["generationConfig"]["responseMimeType"] = "application/json"
                    body["generationConfig"]["responseJsonSchema"] = json_schema
                r = httpx.post(
                    GEMINI_URL,
                    params={"key": settings.gemini_api_key},
                    json=body,
                    timeout=timeout_s,
                )
                r.raise_for_status()
                cand = r.json()["candidates"][0]["content"]["parts"]
                return "".join(p.get("text", "") for p in cand).strip()
            content = [
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/jpeg;base64," + _jpeg(v)},
                }
                if kind == "image"
                else {"type": "text", "text": v}
                for kind, v in parts
            ]
            body = {
                "model": settings.groq_model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": content},
                ],
                "temperature": 0,
                "reasoning_format": "hidden",
            }
            if json_schema:
                body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": "answer", "schema": json_schema},
                }
            r = httpx.post(
                GROQ_URL,
                headers={"Authorization": f"Bearer {settings.groq_api_key}"},
                json=body,
                timeout=timeout_s,
            )
            if r.status_code >= 400:
                raise RuntimeError(f"groq {r.status_code}: {r.text[:300]}")
            return THINK.sub(
                "", r.json()["choices"][0]["message"].get("content") or ""
            ).strip()
        except (
            httpx.TimeoutException,
            httpx.TransportError,
            httpx.HTTPStatusError,
            RuntimeError,
        ) as exc:
            if attempt == 2:
                raise
            # the error type and status only: a provider's error text can quote the request
            logger.warning("lazy reply: retry after %s", type(exc).__name__)
            time.sleep(5 * (attempt + 1))
    return ""


def decompose(provider, question):
    raw = ask_model(
        provider,
        DECOMPOSE_PROMPT,
        [("text", "Question: " + question)],
        DECOMPOSE_SCHEMA,
    )
    try:
        data = json.loads(raw)
        return {
            "speech": str(data.get("speech") or ""),
            "objects": [str(o) for o in data.get("objects", [])][:5],
        }
    except (ValueError, AttributeError):
        return {"speech": "", "objects": []}


def answer(
    provider, mem, question, photos, chunks, asked_unix, tz, names, language="English"
):
    asked = datetime.fromtimestamp(asked_unix, UTC).astimezone(tz).strftime("%H:%M")
    parts = [("text", "Photos the glasses kept:")]
    captions = []
    for n, i in enumerate(photos, 1):
        when = (
            datetime.fromtimestamp(mem.photo_t[i], UTC)
            .astimezone(tz)
            .strftime("%H:%M:%S")
        )
        tags = [
            names[c]
            for c in sorted(mem.photo_det[i], key=lambda c: -mem.photo_det[i][c])
            if names.get(c) not in NOT_TAGS
        ]
        notes = [f"the glasses' detector saw: {', '.join(tags[:6])}"] if tags else []
        if mem.photo_ocr[i]:
            text = (
                mem.photo_ocr[i]
                if len(mem.photo_ocr[i]) <= OCR_CAPTION
                else mem.photo_ocr[i][:OCR_CAPTION] + "…"
            )
            notes.append(f'text read in it: "{text}"')
        seen = f" ({'; '.join(notes)})" if notes else ""
        captions.append((f"Photo {n}, taken at {when}{seen}", f"{n} · {when}"))
    if (
        provider == "groq"
    ):  # at most 3 images per request: 4 photos per labelled 2×2 grid
        parts.append(("text", "\n".join(c for c, _ in captions)))
        for g in range(0, len(photos), 4):
            ids = photos[g : g + 4]
            parts += [
                (
                    "text",
                    f"Image {g // 4 + 1}: photos {g + 1}–{g + len(ids)} (left to right, top to bottom; each tile is labelled with its photo number and time):",
                ),
                (
                    "image",
                    grid(
                        [mem.photo_src[i] for i in ids],
                        [s for _, s in captions[g : g + 4]],
                    ),
                ),
            ]
    else:
        for (caption, _), i in zip(captions, photos, strict=True):
            parts += [("text", caption + ":"), ("image", mem.photo_src[i])]
    if chunks:
        parts.append(
            (
                "text",
                "What was said (excerpts, in time order):\n"
                + "\n".join(mem.chunk_text[c] for c in chunks),
            )
        )
    parts.append(("text", "Question: " + question))
    return ask_model(
        provider, ANSWER_PROMPT.format(asked=asked, language=language), parts
    )
