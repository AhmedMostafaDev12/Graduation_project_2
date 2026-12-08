"""Query-time memory on gated storage: replay SuperMemory-VQA and answer each question by looking
at the stored photos only when asked (inspired by Video-RAG, Luo et al. 2024).

Remori's main pipeline understands every kept photo when it is captured (one vision-model review
per photo) and answers from that memory. This mode keeps the same *storage* (the photos the
gate keeps, one vector per second, the transcript) but spends no AI calls at capture time.
When a question arrives:

1. **Decompose** (one text-only call, Video-RAG's "query decouple"): the model writes what to
   look for: a sentence of speech that would answer it and up to five physical things to see.
2. **Retrieve**, only from memory recorded before the question was asked:
   - speech: 30 s transcript chunks, ranked by text-embedding similarity to the question and the
     speech request (Voyage);
   - sight: kept photos, ranked by MobileCLIP similarity to "a photo of {thing}" for each thing
     the model named, and to the question itself;
   - time: kept photos taken during the best transcript chunks (what was seen while it was said);
   - objects: photos where the on-glasses YOLO saw a class the request names;
   - read text (`--ocr`, the phone reading every kept photo with PaddleOCR's mobile models):
     for a question about a name or writing, photos with read text that look like the question;
     for any question, photos whose text contains one of its words ("Brita").
   The rankings are fused with reciprocal rank fusion; chosen photos are at least 30 s apart;
   the best K are shown in time order.
3. **Answer** (one multi-image call): the K photos with their times (and read text) plus the
   transcript chunks.
   The free answer is mapped to a choice by the same judge as `supermemory.py`.

No database, no photo review, no consolidation. Cost is per question, not per photo.

    cd backend-ai
    .venv/Scripts/python ../ml/replay/lazy_replay.py --person 10 --sessions 3 --plan     # free
    .venv/Scripts/python ../ml/replay/lazy_replay.py --person 10 --sessions 3 --provider gemini

`--plan` makes no language-model calls (retrieval uses the raw question, no decomposition; only
text embeddings of the transcript and questions, a few thousand tokens) and reports how often the
chosen photos include the question's evidence.
Research data only (SuperMemory-VQA, CC BY-NC-SA 4.0); results go to
~/.cache/remori/supermemory/results/.
"""

import argparse
import base64
import collections
import io
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://remori:remori@localhost:5434/remori_test")
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import supermemory as sm  # noqa: E402  (also puts backend-ai and ml/ on sys.path)

import httpx  # noqa: E402
import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

from app.ai.clients.groq import GROQ_URL, THINK  # noqa: E402
from app.ai.clients.llm import GEMINI_URL  # noqa: E402
from app.ai.inference.mobileclip_onnx import OnnxMobileClipText  # noqa: E402
from app.ai.registry import build  # noqa: E402
from app.config import settings  # noqa: E402

CHUNK_S = 30.0  # transcript chunk length (Video-RAG: 30 s)
RRF_K = 60
SPREAD_S = 30.0  # chosen photos at least this far apart: top photos otherwise cluster in one moment
TEXT_CLASS = 85  # the detector's "text" class
READING_WORDS = ("name", "printed", "written", "label", "text", "website", "address", "number", "logo", "brand", "read", "say on")
PHOTO_SIDE = 768  # pixels of the longest side sent at answer time
DET_MIN = 0.25  # a YOLO class counts as present in a photo at this score
DETECTOR = HERE.parent / "remori_objects_v2" / "remori_objects_v2.onnx"
NOT_TAGS = {"person", "hand"}  # in almost every photo: no help for finding one
# words a question or the model may use → the detector's class names
SYNONYMS = {
    "phone": "cell phone", "mobile": "cell phone", "smartphone": "cell phone", "key": "keys",
    "medicine": "pill_box", "medication": "pill_box", "pill": "pill_box", "pills": "pill_box",
    "tablet": "pill_box", "fridge": "refrigerator", "television": "tv", "spectacles": "glasses",
    "mug": "cup", "sofa": "couch", "purse": "wallet", "can": "bottle", "soda": "bottle",
}
# --ocr: PaddleOCR's mobile models through RapidOCR (ONNX), as a phone would run them. Installed
# outside the project environment: pip install --no-deps --target <dir> rapidocr_onnxruntime
# opencv-python-headless pyclipper shapely pyyaml six
OCR_DIR = Path(os.environ.get("REMORI_OCR_DIR", Path.home() / "remori_tools" / "ocr"))
OCR_MIN = 0.5  # line confidence kept (Video-RAG keeps EasyOCR lines above 0.5)
OCR_CAPTION = 200  # characters of read text shown with a photo at answer time
# question words that say nothing about what is written
STOP = {
    "what", "where", "when", "which", "whose", "that", "this", "these", "those", "with", "from",
    "have", "after", "before", "today", "earlier", "name", "called", "said", "tell", "told", "many",
    "much", "some", "were", "been", "your", "would", "could", "should", "will", "also", "only",
    "time", "last", "first", "place", "thing", "things", "there", "their", "they", "them", "then",
    "than", "into", "about", "just", "does", "doing", "printed", "written", "label", "text", "read",
}


def class_names() -> dict[int, str]:
    """The 87 class names, from the detector's own YAML (ids 0-79 COCO, 80-86 Remori)."""
    names, inside = {}, False
    for line in (DETECTOR.parent / "remori_objects.yaml").read_text(encoding="utf-8").splitlines():
        if line.strip() == "names:":
            inside = True
        elif inside and ":" in line and line.startswith(" "):
            k, v = line.split(":", 1)
            names[int(k)] = v.strip()
        elif inside and line and not line.startswith(" "):
            break
    return names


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
            if f" {n} " in text or f" {n}s " in text or (n.endswith("s") and f" {n[:-1]} " in text) or name in words:
                out.add(cid)
    return out


def load_detections(video_id: str, frames: list, every: float) -> list:
    """Per-frame YOLO detections, cached by supermemory.py's gate (run them if missing)."""
    import pickle

    cache = sm.CACHE / "detections" / f"{video_id}_{DETECTOR.stem}_every{every:g}.pkl"
    if cache.exists():
        return pickle.loads(cache.read_bytes())
    from edge.important_objects import Detector

    det = Detector(DETECTOR, DETECTOR.with_name("thresholds.json"))
    out = [det.detect(np.asarray(Image.open(p).convert("RGB"))) for _, p in frames]
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(pickle.dumps(out))
    return out


def load_ocr(video_id: str, kept: list, every: float) -> dict[int, list]:
    """Every text line read in each kept photo: {frame index: [(text, confidence, box)]}, box in
    frame pixels. Cached per video; only photos not read yet are run."""
    cache = sm.CACHE / "ocr" / f"{video_id}_every{every:g}.json"
    done = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else {}
    todo = [(int(round(o / every)), p) for o, p in kept if str(int(round(o / every))) not in done]
    if todo:
        sys.path.insert(0, str(OCR_DIR))
        from rapidocr_onnxruntime import RapidOCR

        engine, started = RapidOCR(), time.perf_counter()
        cache.parent.mkdir(parents=True, exist_ok=True)
        for n, (idx, path) in enumerate(todo, 1):
            result, _ = engine(str(path))
            done[str(idx)] = [
                [text, float(score), [min(x for x, _ in box), min(y for _, y in box), max(x for x, _ in box), max(y for _, y in box)]]
                for box, text, score in result or []
            ]
            if n % 200 == 0 or n == len(todo):
                cache.write_text(json.dumps(done), encoding="utf-8")
                print(f"  ocr {video_id}: {n}/{len(todo)} photos, {(time.perf_counter() - started) / n:.2f} s each", flush=True)
    return {int(k): v for k, v in done.items()}


def read_text(lines: list) -> str:
    """The OCR lines worth keeping for one photo: confident, at least two letters or digits, no
    CJK characters, each once.

    Not the gate's clothing rule: a box someone holds out to the wearer is inside their person box
    too (measured: it dropped the only "Luna" read on the pizza box). Text on clothes costs a few
    words in a caption here, not a kept photo. CJK: the default recogniser reads Chinese and
    English and invents Chinese characters on texture; SuperMemory-VQA is in English (Remori
    would load PaddleOCR's Arabic recogniser instead)."""
    out, seen = [], set()
    for text, score, _ in lines:
        text = " ".join(text.split())
        if score < OCR_MIN or sum(ch.isalnum() for ch in text) < 2 or text.lower() in seen:
            continue
        if any("⺀" <= ch <= "鿿" or "가" <= ch <= "힯" or "豈" <= ch <= "﫿" for ch in text):
            continue
        seen.add(text.lower())
        out.append(text)
    return " | ".join(out)


def words_of(text: str) -> set[str]:
    """Lower-case words of at least four letters or digits, without question words."""
    return {w for w in "".join(ch.lower() if ch.isalnum() else " " for ch in text).split() if len(w) >= 4 and w not in STOP}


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
Answer in one or two short sentences, in English, as if speaking to the wearer. If the evidence
does not answer the question, say that you are not sure or have no record of it; never guess.
Use only what happened before the question was asked."""


# ----- memory: what the gate stored -----


class Memory:
    """Kept photos + their vectors + 30 s transcript chunks, with absolute unix times."""

    def __init__(self):
        self.photo_t: list[float] = []
        self.photo_path: list[Path] = []
        self.photo_vec: list[np.ndarray] = []
        self.photo_det: list[dict[int, float]] = []  # YOLO class → best score in the photo
        self.photo_ocr: list[str] = []  # text read in the photo ("" without --ocr or no text)
        self.photo_words: list[set[str]] = []
        self.ocr_idx: list[int] = []  # photos with read text
        self.chunk_t: list[tuple[float, float]] = []
        self.chunk_text: list[str] = []
        self.chunk_vec: np.ndarray | None = None

    def add_video(self, start_unix, kept, vectors, transcript, tz, detections, every, ocr=None):
        for offset, path in kept:
            idx = int(round(offset / every))
            self.photo_t.append(start_unix + offset)
            self.photo_path.append(path)
            self.photo_vec.append(vectors[idx])
            best: dict[int, float] = {}
            for d in detections[idx]:
                if d.score >= DET_MIN and d.score > best.get(d.cls, 0.0):
                    best[d.cls] = float(d.score)
            self.photo_det.append(best)
            text = read_text(ocr.get(idx, [])) if ocr else ""
            self.photo_ocr.append(text)
            self.photo_words.append(words_of(text))
        lines = transcript["transcript"]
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
            text = line["text"] if line.get("kind") == "speech" else f"[sound: {line['text']}]"
            return f"{who}: {text}" if line.get("kind") == "speech" else text

        t0, t1 = start_unix + lines[0]["start"], start_unix + lines[-1]["end"]
        when = datetime.fromtimestamp(t0, UTC).astimezone(tz).strftime("%H:%M:%S")
        self.chunk_t.append((t0, t1))
        self.chunk_text.append(f"[{when}] " + " ".join(fmt(x) for x in lines))

    def finish(self, text_embedder):
        self.photo_vec = np.stack(self.photo_vec) if self.photo_vec else np.zeros((0, 512))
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


def retrieve(mem, question, request, asked_unix, clip_text, text_embedder, k, n_chunks, wanted=frozenset(), spread_s=SPREAD_S):
    """→ (photo indices in time order, chunk indices in time order). `wanted`: YOLO classes the
    request names; photos where the detector saw them form one more ranking (Video-RAG's DET).
    Chosen photos are at least `spread_s` apart (measured: with 32 photos, evidence for 16 of 21
    visual questions instead of 9 without spreading)."""
    photos = [i for i, t in enumerate(mem.photo_t) if t <= asked_unix]
    chunks = [i for i, (_, t1) in enumerate(mem.chunk_t) if t1 <= asked_unix]
    reading = any(w in question.lower() for w in READING_WORDS)
    objects = [o for o in request.get("objects", [])[:5] if not o.lower().startswith("person")]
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
        looks = dict(zip(photos, sims.max(axis=1), strict=True))  # best CLIP match per photo

    # objects: photos where the on-glasses YOLO saw a class the request names, best score first
    for cid in wanted:
        seen = sorted((i for i in photos if cid in mem.photo_det[i]), key=lambda i: -mem.photo_det[i][cid])
        if seen:
            rankings.append(seen[: 4 * k])

    if mem.ocr_idx:
        # read text (--ocr): a question about a name or writing favours photos with read text that
        # look most like the question (counted twice). Person 10 session 3 found nothing new: the
        # read text was one T-shirt and "Luna" once, and the two extra "evidence" photos were the
        # T-shirt during the door interruption (the worker out of view; his name only in speech) ...
        if reading:
            with_text = sorted((i for i in photos if mem.photo_ocr[i]), key=lambda i: -looks[i])
            if with_text:
                rankings += [with_text[: 4 * k]] * 2
        # ... and any question favours photos whose text contains its words ("Brita", "Advil")
        asked = words_of(" ".join([question, *objects]))
        lexical = sorted((i for i in photos if mem.photo_words[i] & asked), key=lambda i: -len(mem.photo_words[i] & asked))
        if lexical:
            rankings.append(lexical[: 4 * k])
    elif reading:
        # without OCR: photos where the on-glasses YOLO saw text (counted twice)
        with_text = sorted(
            (i for i in photos if TEXT_CLASS in mem.photo_det[i]),
            key=lambda i: -(mem.photo_det[i][TEXT_CLASS] + sum(mem.photo_det[i].get(c, 0.0) for c in wanted)),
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
    return sorted(chosen, key=lambda i: mem.photo_t[i]), sorted(best_chunks, key=lambda c: mem.chunk_t[c][0])


# ----- model calls -----


def _jpeg(src) -> str:
    """A photo (path) or an already-built image (PIL) → base64 JPEG."""
    im = src.convert("RGB") if isinstance(src, Image.Image) else Image.open(src).convert("RGB")
    if not isinstance(src, Image.Image):
        im.thumbnail((PHOTO_SIDE, PHOTO_SIDE))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode("ascii")


GRID_TILE = 512  # pixels per photo in a grid
GROQ_MAX_IMAGES = 3  # Groq's Qwen3.6-27B accepts at most 3 images per request


def grid(paths: list[Path], labels: list[str]) -> Image.Image:
    """Up to 4 photos as one 2×2 image, each tile labelled (for providers that cap images)."""
    from PIL import ImageDraw, ImageFont

    cell = GRID_TILE
    out = Image.new("RGB", (2 * cell, 2 * cell), "black")
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/arialbd.ttf", 26)
    except OSError:
        font = ImageFont.load_default()
    for n, (path, label) in enumerate(zip(paths, labels, strict=True)):
        im = Image.open(path).convert("RGB")
        im.thumbnail((cell, cell))
        x, y = (n % 2) * cell + (cell - im.width) // 2, (n // 2) * cell + (cell - im.height) // 2
        out.paste(im, (x, y))
        d = ImageDraw.Draw(out)
        d.rectangle((x, y, x + d.textlength(label, font=font) + 12, y + 34), fill="black")
        d.text((x + 6, y + 3), label, font=font, fill="yellow")
    return out


def ask_model(provider, system, parts, json_schema=None, timeout_s=120.0):
    """One call with text and images. parts: list of ("text", str) or ("image", Path)."""
    for attempt in range(3):
        try:
            if provider == "gemini":
                content = [
                    {"inlineData": {"mimeType": "image/jpeg", "data": _jpeg(v)}} if kind == "image" else {"text": v}
                    for kind, v in parts
                ]
                body = {
                    "systemInstruction": {"parts": [{"text": system}]},
                    "contents": [{"role": "user", "parts": content}],
                    "generationConfig": {"temperature": 0.0, "thinkingConfig": {"thinkingLevel": "low"}},
                }
                if json_schema:
                    body["generationConfig"]["responseMimeType"] = "application/json"
                    body["generationConfig"]["responseJsonSchema"] = json_schema
                r = httpx.post(GEMINI_URL, params={"key": settings.gemini_api_key}, json=body, timeout=timeout_s)
                r.raise_for_status()
                cand = r.json()["candidates"][0]["content"]["parts"]
                return "".join(p.get("text", "") for p in cand).strip()
            content = [
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + _jpeg(v)}}
                if kind == "image" else {"type": "text", "text": v}
                for kind, v in parts
            ]
            body = {
                "model": settings.groq_model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
                "temperature": 0,
                "reasoning_format": "hidden",
            }
            if json_schema:
                body["response_format"] = {"type": "json_schema", "json_schema": {"name": "answer", "schema": json_schema}}
            r = httpx.post(GROQ_URL, headers={"Authorization": f"Bearer {settings.groq_api_key}"}, json=body, timeout=timeout_s)
            if r.status_code >= 400:
                raise RuntimeError(f"groq {r.status_code}: {r.text[:300]}")
            return THINK.sub("", r.json()["choices"][0]["message"].get("content") or "").strip()
        except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError, RuntimeError) as exc:
            if attempt == 2:
                raise
            print(f"      retry after {type(exc).__name__}: {str(exc)[:160]}", flush=True)
            time.sleep(5 * (attempt + 1))
    return ""


def decompose(provider, question):
    raw = ask_model(provider, DECOMPOSE_PROMPT, [("text", "Question: " + question)], DECOMPOSE_SCHEMA)
    try:
        data = json.loads(raw)
        return {"speech": str(data.get("speech") or ""), "objects": [str(o) for o in data.get("objects", [])][:5]}
    except (ValueError, AttributeError):
        return {"speech": "", "objects": []}


def answer(provider, mem, question, photos, chunks, asked_unix, tz, names):
    asked = datetime.fromtimestamp(asked_unix, UTC).astimezone(tz).strftime("%H:%M")
    parts = [("text", "Photos the glasses kept:")]
    captions = []
    for n, i in enumerate(photos, 1):
        when = datetime.fromtimestamp(mem.photo_t[i], UTC).astimezone(tz).strftime("%H:%M:%S")
        tags = [names[c] for c in sorted(mem.photo_det[i], key=lambda c: -mem.photo_det[i][c]) if names.get(c) not in NOT_TAGS]
        notes = [f"the glasses' detector saw: {', '.join(tags[:6])}"] if tags else []
        if mem.photo_ocr[i]:
            text = mem.photo_ocr[i] if len(mem.photo_ocr[i]) <= OCR_CAPTION else mem.photo_ocr[i][:OCR_CAPTION] + "…"
            notes.append(f'text read in it: "{text}"')
        seen = f" ({'; '.join(notes)})" if notes else ""
        captions.append((f"Photo {n}, taken at {when}{seen}", f"{n} · {when}"))
    if provider == "groq":  # at most 3 images per request: 4 photos per labelled 2×2 grid
        parts.append(("text", "\n".join(c for c, _ in captions)))
        for g in range(0, len(photos), 4):
            ids = photos[g : g + 4]
            parts += [
                ("text", f"Image {g // 4 + 1}: photos {g + 1}–{g + len(ids)} (left to right, top to bottom; each tile is labelled with its photo number and time):"),
                ("image", grid([mem.photo_path[i] for i in ids], [s for _, s in captions[g : g + 4]])),
            ]
    else:
        for (caption, _), i in zip(captions, photos, strict=True):
            parts += [("text", caption + ":"), ("image", mem.photo_path[i])]
    if chunks:
        parts.append(("text", "What was said (excerpts, in time order):\n" + "\n".join(mem.chunk_text[c] for c in chunks)))
    parts.append(("text", "Question: " + question))
    return ask_model(provider, ANSWER_PROMPT.format(asked=asked), parts)


# ----- main -----


def evidence_seconds(q, videos_start):
    """Absolute unix seconds covered by the question's evidence spans (for the recall check)."""
    out = set()
    for e in (q.get("answer_evidence") or {}).get("evidence_list", []):
        span, start = e.get("time_span") or {}, videos_start.get(e["video_id"])
        if start is not None and "start_time" in span:
            out.update(range(int(start + span["start_time"]), int(start + span["end_time"]) + 1))
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--person", type=int, default=10)
    p.add_argument("--sessions", type=int, nargs="+", default=[3])
    p.add_argument("--every", type=float, default=1.0, help="seconds between frames (the glasses' capture rate)")
    p.add_argument("--novelty", type=float, default=0.2, help="scene-change gate threshold (0 = keep every frame)")
    p.add_argument("--max-gap", type=float, default=10.0)
    p.add_argument("--k", type=int, default=32, help="photos shown per question (Groq: at most 12, in 3 grids)")
    p.add_argument("--spread", type=float, default=SPREAD_S, help="seconds between chosen photos")
    p.add_argument("--chunks", type=int, default=6, help="transcript chunks shown per question")
    p.add_argument("--provider", choices=["gemini", "groq"], default="gemini")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--plan", action="store_true", help="no paid calls: retrieval with the raw question, report evidence recall")
    p.add_argument("--ocr", action="store_true", help="read the text in every kept photo (as the phone would) and use it")
    p.add_argument("--requests", type=Path, help="reuse the decompositions saved in an earlier results file (with --plan: retrieval as a paid run, free)")
    args = p.parse_args()
    tz = ZoneInfo(sm.TIMEZONE)

    qa = json.loads(sm.fetch(f"json/qa_person_{args.person}.json", sm.CACHE / f"person_{args.person}" / f"qa_person_{args.person}.json").read_text(encoding="utf-8"))
    videos = sorted({v for q in qa for v in q["video_ids"] if any(v.startswith(f"Person_{args.person}_session_{s}_") for s in args.sessions)})
    questions = sm.select_questions(qa, set(videos))
    if args.limit:
        questions = questions[: args.limit]

    ai = build("stub", {"text_embedder": "voyage-4"})
    clip_text = OnnxMobileClipText()
    names = class_names()
    mem, starts, kept_total, frames_total = Memory(), {}, 0, 0
    for vid in videos:
        files = sm.session_files(args.person, vid)
        start = sm.session_start(qa, vid)
        starts[vid] = start
        frames = sm.extract_frames(files["video"], args.every, sm.CACHE / "frames" / vid / f"every_{args.every:g}")
        kept = sm.changed_frames(frames, args.novelty, args.max_gap)
        vectors = sm.frame_embeddings(vid, frames, args.every)
        transcript = json.loads(files["transcript"].read_text(encoding="utf-8"))
        detections = load_detections(vid, frames, args.every)
        ocr = load_ocr(vid, kept, args.every) if args.ocr else None
        mem.add_video(start, kept, vectors, transcript, tz, detections, args.every, ocr)
        kept_total += len(kept)
        frames_total += len(frames)
    mem.finish(ai.text_embedder)
    read = f" · text read in {len(mem.ocr_idx)} photos" if args.ocr else ""
    print(f"sessions {videos} · {len(questions)} questions · kept {kept_total}/{frames_total} photos · {len(mem.chunk_text)} transcript chunks{read}", flush=True)

    saved = {}
    if args.requests:
        saved = {r["id"]: r["request"] for r in json.loads(args.requests.read_text(encoding="utf-8"))["rows"]}
    rows, hits = [], 0
    for q in questions:
        asked_unix = sm.asked_at(q).timestamp()
        if q["question_id"] in saved:
            request = saved[q["question_id"]]
        else:
            request = {"speech": "", "objects": []} if args.plan else decompose(args.provider, q["question"])
        # the classes the request names; without a model call (--plan), the ones the question names
        wanted = classes_for(request["objects"] or [q["question"]], names)
        photos, chunks = retrieve(mem, q["question"], request, asked_unix, clip_text, ai.text_embedder, args.k, args.chunks, wanted, args.spread)
        ev = evidence_seconds(q, starts)
        hit = bool(ev & {int(mem.photo_t[i]) for i in photos}) if ev else None
        heard = any(ev & set(range(int(mem.chunk_t[c][0]), int(mem.chunk_t[c][1]) + 1)) for c in chunks) if ev else None
        hits += bool(hit)
        row = {"id": q["question_id"], "skill": q["metadata"]["skill"], "answerable": q["is_answerable"],
               "question": q["question"], "request": request, "yolo_classes": sorted(names[c] for c in wanted),
               "photos": len(photos), "chunks": len(chunks),
               "evidence_in_photos": hit, "evidence_in_speech": heard}
        if args.ocr and q["is_answerable"]:
            # words only the correct choice has ("Domino's" vs "Pizza Hut"): read in a shown photo?
            others = set().union(*(words_of(c) for n, c in enumerate(q["choices"]) if n != q["correct_option_index"]))
            key = words_of(q["choices"][q["correct_option_index"]]) - others
            before = [i for i, t in enumerate(mem.photo_t) if t <= asked_unix]
            row["answer_words"] = sorted(key)
            row["answer_read_shown"] = bool(key) and any(mem.photo_words[i] & key for i in photos)
            row["answer_read_anywhere"] = bool(key) and any(mem.photo_words[i] & key for i in before)
        if not args.plan:
            started = time.perf_counter()
            out = answer(args.provider, mem, q["question"], photos, chunks, asked_unix, tz, names)
            row["seconds"] = round(time.perf_counter() - started, 1)
            row["answer"] = out
            row["chosen"] = sm.judge(ai_judge(args.provider), q, out)
            row["correct_index"] = q["correct_option_index"]
            row["correct"] = row["chosen"] == q["correct_option_index"]
            mark = "✓" if row["correct"] else "✗"
            print(f"  {mark} [{row['skill']}] {q['question'][:80]}\n      → {out[:150]}", flush=True)
        rows.append(row)

    with_ev = [r for r in rows if r["evidence_in_photos"] is not None]
    n_photo = sum(bool(r["evidence_in_photos"]) for r in with_ev)
    n_speech = sum(bool(r["evidence_in_speech"]) for r in with_ev)
    n_any = sum(bool(r["evidence_in_photos"] or r["evidence_in_speech"]) for r in with_ev)
    print(f"\nevidence shown, of {len(with_ev)} questions with marked evidence: in the {args.k} photos {n_photo} · "
          f"in the {args.chunks} speech excerpts {n_speech} · in either {n_any}")
    if args.ocr:
        shown = sum(bool(r.get("answer_read_shown")) for r in rows)
        anywhere = sum(bool(r.get("answer_read_anywhere")) for r in rows)
        print(f"correct answer's own words read in a shown photo: {shown} questions (in any kept photo: {anywhere})")
    if not args.plan:
        print(sm.report(f"query-time ({args.provider}, k={args.k})", rows))
    out = sm.CACHE / "results" / f"lazy_person_{args.person}_sessions_{'_'.join(map(str, args.sessions))}_{datetime.now():%Y%m%d_%H%M}{'_ocr' if args.ocr else ''}{'_plan' if args.plan else ''}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"args": vars(args), "kept": kept_total, "frames": frames_total, "rows": rows}, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"results: {out}")
    return 0


_JUDGES = {}


def ai_judge(provider):
    """The judge model: the same provider as the answer, as in supermemory.py."""
    if provider not in _JUDGES:
        name = {"gemini": "gemini-flash", "groq": "groq-qwen"}[provider]
        _JUDGES[provider] = build("stub", {"llm": name}).llm
    return _JUDGES[provider]


if __name__ == "__main__":
    sys.exit(main())
