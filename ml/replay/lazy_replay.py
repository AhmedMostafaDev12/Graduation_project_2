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

The method itself (memory, retrieval, prompts, model calls) is the product's lazy reply,
`backend-ai/app/ai/rag/lazy_reply.py` (spec D45), imported here so the product and the
research run the same code. This script adds what only the research needs: loading
SuperMemory-VQA, OCR, the evidence check and the judge.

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
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://remori:remori@localhost:5434/remori_test")
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import supermemory as sm  # noqa: E402  (also puts backend-ai and ml/ on sys.path)

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

from app.ai.inference.mobileclip_onnx import OnnxMobileClipText  # noqa: E402
from app.ai.rag import lazy_reply  # noqa: E402
from app.ai.rag.lazy_reply import DET_MIN, SPREAD_S, answer, classes_for, decompose, retrieve, words_of  # noqa: E402
from app.ai.registry import build  # noqa: E402

DETECTOR = HERE.parent / "remori_objects_v2" / "remori_objects_v2.onnx"
# --ocr: PaddleOCR's mobile models through RapidOCR (ONNX), as a phone would run them. Installed
# outside the project environment: pip install --no-deps --target <dir> rapidocr_onnxruntime
# opencv-python-headless pyclipper shapely pyyaml six
OCR_DIR = Path(os.environ.get("REMORI_OCR_DIR", Path.home() / "remori_tools" / "ocr"))
OCR_MIN = 0.5  # line confidence kept (Video-RAG keeps EasyOCR lines above 0.5)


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


# ----- memory: what the gate stored -----


class Memory(lazy_reply.Memory):
    """The product's memory, filled from SuperMemory-VQA recordings."""

    def add_video(self, start_unix, kept, vectors, transcript, tz, detections, every, ocr=None):
        for offset, path in kept:
            idx = int(round(offset / every))
            best: dict[int, float] = {}
            for d in detections[idx]:
                if d.score >= DET_MIN and d.score > best.get(d.cls, 0.0):
                    best[d.cls] = float(d.score)
            text = read_text(ocr.get(idx, [])) if ocr else ""
            self.add_photo(start_unix + offset, path, vectors[idx], best, text)
        self.add_lines(start_unix, transcript["transcript"], tz)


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
