"""One frame's work on the glasses, inside the one-second budget (spec D43).

Measured on the Pi Zero 2W (9 Dec 2026): the object detector takes ~235 ms with resizing (NCNN,
185 ms for the model), the face detector 138 ms (SCRFD at 320 px) and the frame embedder
~800 ms (MobileCLIP-S0, float32). All three on every frame take ~1.2 s, so:

- faces are looked for only when the detector sees a person;
- the frame embedder runs only when the scene changed: the frame's colour histogram moved at
  least `scene_change` (L1) away from the last embedded frame, or `max_reuse_s` passed.
  Otherwise the last vector is reused. On a 16-minute SuperMemory-VQA session at 0.08, 57 % of
  frames were embedded, and a reused vector was closer to the frame's own vector (median cosine
  0.949, 5th percentile 0.905) than two frames one second apart are to each other (0.930, 0.787).

Every frame still gets a vector (D34); `FrameResult.vector_reused` says which ones are copies.

    pipeline = FramePipeline(Detector(ncnn_folder, thresholds), FrameEmbedder(fp32_onnx), faces=find_faces)
    result = pipeline.process(rgb, t=seconds)
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np
from PIL import Image

from .important_objects import PERSON, PERSON_THRESHOLD

SCENE_CHANGE = 0.08  # L1 distance between colour histograms that counts as a new scene
MAX_REUSE_S = 10.0  # a fresh vector at least this often, even in a still scene
LIT = 48  # brightness (0-255) below which a pixel's hue and saturation are sensor noise
COLOURED = 48  # saturation below which a pixel's hue is noise (greys)


def colour_histogram(rgb: np.ndarray) -> np.ndarray:
    """3 × 16-bin HSV histogram of the frame at 160 × 160, steady under small head turns, moving
    when the scene changes. Hue counts only lit, coloured pixels and saturation only lit ones:
    on the Pi camera in a dim room, the plain histogram (the replay's) moved by up to 0.59 between
    frames of a still scene, nearly all of it hue and saturation noise in dark pixels. Each part
    is divided by the pixel count, so a dark frame weighs on brightness only."""
    hsv = np.asarray(Image.fromarray(rgb).resize((160, 160)).convert("HSV"))
    h, s, v = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    lit = v >= LIT
    parts = [
        np.histogram(h[lit & (s >= COLOURED)], bins=16, range=(0, 256))[0],
        np.histogram(s[lit], bins=16, range=(0, 256))[0],
        np.histogram(v, bins=16, range=(0, 256))[0],
    ]
    return np.concatenate(parts).astype(np.float32) / (3 * v.size)


def person_in_view(detections: list) -> bool:
    return any(d.cls == PERSON and d.score >= PERSON_THRESHOLD for d in detections)


@dataclass
class FrameResult:
    detections: list
    faces: list | None  # None: not looked for (no person in view)
    vector: np.ndarray
    vector_reused: bool
    ms: dict[str, float] = field(default_factory=dict)  # milliseconds per step that ran


class FramePipeline:
    """detector: `Detector`; embedder: anything with `embed([rgb]) -> (1, dim)` (FrameEmbedder);
    faces: optional `rgb -> list` (the D14 face pipeline), called only with a person in view."""

    def __init__(
        self,
        detector,
        embedder,
        faces: Callable[[np.ndarray], list] | None = None,
        scene_change: float = SCENE_CHANGE,
        max_reuse_s: float = MAX_REUSE_S,
    ):
        self.detector, self.embedder, self.faces = detector, embedder, faces
        self.scene_change, self.max_reuse_s = scene_change, max_reuse_s
        self._hist = self._t = self._vector = None

    def process(self, rgb: np.ndarray, t: float) -> FrameResult:
        """rgb: H × W × 3 uint8; t: the frame's time in seconds (any clock, increasing)."""
        ms = {}
        start = time.perf_counter()
        detections = self.detector.detect(rgb)
        ms["detector"] = (time.perf_counter() - start) * 1000

        faces = None
        if self.faces is not None and person_in_view(detections):
            start = time.perf_counter()
            faces = self.faces(rgb)
            ms["faces"] = (time.perf_counter() - start) * 1000

        hist = colour_histogram(rgb)
        changed = (
            self._vector is None
            or float(np.abs(hist - self._hist).sum()) >= self.scene_change
            or t - self._t >= self.max_reuse_s
        )
        if changed:
            start = time.perf_counter()
            self._vector = self.embedder.embed([rgb])[0]
            ms["embedder"] = (time.perf_counter() - start) * 1000
            self._hist, self._t = hist, t
        return FrameResult(detections, faces, self._vector, not changed, ms)
