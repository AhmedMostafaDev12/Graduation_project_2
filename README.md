# Remori

**AI memory-assistant smart glasses for people living with Alzheimer's disease, with a companion app for patients and caregivers.**

BSc graduation project · Artificial Intelligence Engineering · Faculty of Engineering, Mansoura University

[Specification](REMORI_SPEC.md) · [Architecture diagrams](docs/diagrams/README.md) · [API contract](docs/API_CONTRACT.md) · [Research plan](docs/RESEARCH_PLAN.md) · [Experiments](ml/replay/EXPERIMENTS.md)

---

## Why Remori

Alzheimer's disease takes recent memory first: who this person is, what was said this morning, where the keys were put down, whether the medicine was taken. Remori is a pair of glasses that keeps that memory for the wearer and gives it back when asked. A caregiver manages the people, reminders and places from the app.

The guiding principle is **support, don't take over**. The glasses answer when the wearer asks, say "I'm not sure" rather than guess, and keep working without a network.

## What it does

- **Recognises people.** Enrolled family and friends are recognised in real time, fully offline. Their name and relationship are spoken once per encounter. A stranger stays a stranger: the glasses never guess a name.
- **Remembers the day.** Conversations become a journal with who said what. The glasses keep the photos that matter (a face, a document, the medicine box, the keys on the table) and discard the rest. Receipts, bills and medication labels become searchable records.
- **Answers questions.** The wearer presses the button and asks. Simple questions are answered on the glasses, offline: who is this, what time is it, did I take my medicine, where am I. Anything else ("Where did I leave my keys?", "What did Ahmed tell me this morning?") is answered from the day's memory with its evidence, or with "I'm not sure" when the memory doesn't support it.
- **Reminds.** Medication and appointment reminders fire on the phone and are spoken by the glasses at the same time. A confirmation on either side silences the other.
- **Companion app (Android + iOS, Arabic + English).** Patient Mode: today, reminders, journal, mind games, in large and simple screens. Caregiver Mode: enrolling people, reviewing unknown faces, reminders, saved places, device status, alerts and activity.

## How it works

Three tiers. Each keeps working when the next one is unreachable.

```mermaid
flowchart LR
  G["<b>Glasses</b><br/>Pi Zero 2W + ESP32-S3<br/>face recognition, capture gate,<br/>voice, reminders (offline)"]
  P["<b>Patient's phone</b> (Android)<br/>relay and offline buffer,<br/>reminders, GPS, Patient Mode"]
  C["<b>Cloud</b><br/>FastAPI + Celery workers<br/>Postgres + pgvector, S3<br/>speech, vision and language models"]
  K["<b>Caregiver app</b><br/>Android or iOS"]
  G <-->|"Bluetooth LE<br/>Wi-Fi burst for video"| P
  P <-->|"HTTPS when online"| C
  K <-->|HTTPS| C
```

| Tier | Role | Needs internet? |
| --- | --- | --- |
| Glasses | Camera and microphone, face recognition, choosing what to keep, push-to-talk questions, spoken answers and reminders | No |
| Phone | Relay and offline buffer (Android), reminder sync and notifications, location, patient and caregiver apps (Android + iOS) | No (syncs when online) |
| Cloud | Transcription, photo review, structured memory, search and answers, caregiver alerts, retention | Yes, whenever available |

### The memory pipeline

```mermaid
flowchart LR
  subgraph Glasses
    CAM["Camera, 1 frame/s"] --> EMB["Frame vector<br/>(every frame)"]
    CAM --> GATE{"Capture gate<br/>faces, text, medication,<br/>important objects, novelty,<br/>30 s look-back"}
    MIC["Microphone"] --> VAD["Speech segments"]
  end
  subgraph Cloud
    GATE -->|kept photos| REV["Photo review<br/>strangers blurred first"]
    VAD --> STT["Speech-to-text<br/>with speakers"]
    EMB --> VIS["Visual memory<br/>scene segments + frame vectors"]
    REV --> MEM["Structured memory<br/>objects, actions, facts,<br/>plans, people and places"]
    STT --> MEM
    Q["Question"] --> ANS["Plan, search, check the evidence,<br/>answer or say 'not sure'"]
    MEM --> ANS
    VIS --> ANS
  end
```

1. **Capture.** The glasses look at about one frame a second. Every frame becomes a small vector (MobileCLIP-S0). A gate decides which frames are worth keeping as photos: a face, readable text, a medicine box, an important object (keys, glasses, wallet, phone, stove) from an 87-class detector, or a change of scene. When a rule fires, a few frames from the previous 30 s are kept too, because the moment that matters (keys put down) often comes just before the trigger. Frames nobody claims never leave the glasses. Speech is cut into segments on the device.
2. **Understand.** In the cloud, speech is transcribed with speaker labels. Each kept photo is reviewed by a vision model (people who aren't enrolled are blurred first): keep or discard, read documents, note where objects are. A consolidation job turns the day into five structures, each linked to its evidence: object sightings, actions, facts with exact quotes, plans and whether they happened, and an index of every person, object and place.
3. **Answer.** A question is planned, then answered with up to three hybrid searches (time window in SQL, then vector similarity over text and frames). The answer must be supported by the evidence it cites; otherwise Remori says it isn't sure.

Models are chosen by configuration, so the same memory engine runs with cloud APIs in the product and with small open models in experiments.

## Research: gated memory

Remori decides **at capture time** what to remember, on the device. Published memory systems for smart glasses either store the whole video and search it at question time (Video-RAG) or caption everything as it is recorded (EgoButler). Our research compares these choices by accuracy, storage per hour and cost per day of wearing.

We evaluate on [SuperMemory-VQA](https://huggingface.co/datasets/OSU-AIoT-MLSys-Lab/SuperMemory-VQA) (10 people, 52.9 hours of smart-glasses video, 4,853 questions), replayed through Remori's real pipeline by [`ml/replay/`](ml/replay/README.md). We are also recording our own benchmark in Egyptian Arabic and English, with head-mounted cameras and the participants' consent.

First pilot, one 16-minute session (Person 10, session 3, 32 questions):

| Run | What changed | Accuracy |
| --- | --- | --- |
| A | Novelty gate, text-only memory | 38 % (12/32) |
| B | + the 87-class detector and the 30 s look-back | 41 % (13/32) |
| C | + a memory search fix (printed text first) | 41 % (13/32) |
| D | + the visual memory tier (frame vectors, scene segments) | 44 % (14/32) |

For context, the dataset's authors report 45.5 % (Video-RAG) and 39.1 % (EgoButler) with Qwen-3-VL 30B over all 4,853 questions. One session is a probe, not a benchmark score: one question is about 3 points. The full evaluation (about 20 hours, four model backbones) is in progress. Details: [`ml/replay/EXPERIMENTS.md`](ml/replay/EXPERIMENTS.md) and [`docs/RESEARCH_PLAN.md`](docs/RESEARCH_PLAN.md).

## Tech stack

| | |
| --- | --- |
| Glasses hardware | Raspberry Pi Zero 2W (inference, Bluetooth LE, Wi-Fi), ESP32-S3 (button, battery, status LED, power, clock), OV5647 camera, I²S microphone and speaker, Li-Po battery |
| On-device AI (ONNX Runtime) | SCRFD-500M face detection + MobileFaceNet (`w600k_mbf`) embeddings, 87-class YOLO object detector at 320 px, MobileCLIP-S0 frame embeddings, Silero VAD, an Arabic/English intent classifier, Piper text-to-speech |
| Cloud AI | Deepgram Nova-3 (speech-to-text), Gemini Flash (photo review, memory, answers), Voyage `voyage-4` (text embeddings). Small open models (Qwen, Gemma) for experiments |
| Backend | Python 3.12, FastAPI, SQLAlchemy 2 + Alembic, Celery + Redis, PostgreSQL 17 + pgvector (Supabase), Amazon S3, Docker on AWS EC2 behind nginx |
| App | Flutter (Dart), Riverpod, GoRouter, dio, drift (SQLite), flutter_blue_plus, Firebase Cloud Messaging |

## Status

| Area | Where it stands |
| --- | --- |
| Backend | Deployed on AWS since October 2026: sign-in, every endpoint the app's 42 screens need, and background jobs (caregiver alerts, retention, previews). The memory pipeline is being built: photo review, structured memory, search with evidence and the visual memory tier work on recorded data |
| App | Being built against the live API: sign-in, glasses pairing, people and enrollment, reminders, places, journal, mind games |
| Glasses | Hardware prototype and mechanical design in progress. The on-device decision logic (capture gate, frame embedder, look-back) is ready in [`ml/edge/`](ml/edge/) for the Pi runtime |
| Models | 87-class object detector trained and evaluated on glasses footage; face and frame models exported to ONNX |
| Research | Pilot on SuperMemory-VQA done; recording of our own benchmark under way |

## Repository

```
├── backend-ai/        API, database and migrations, background workers, and all AI that serves requests
│                      (model clients, structured memory, search, answering)
├── flutter/           companion app: Patient Mode + Caregiver Mode, Android + iOS, glasses relay on Android
├── ml/                training, evaluation and exported models
│   ├── edge/          the glasses' decision logic, shared by the Pi and the research replay
│   ├── capture_gate/  the 87-class important-object detector (training guide)
│   ├── replay/        research harness: replays datasets through the real pipeline
│   └── rag_eval/      question-answer evaluation sets
├── hardware/          Raspberry Pi runtime and ESP32 firmware
├── docs/              API contract, team workflow, research plan, diagrams
└── REMORI_SPEC.md     the specification: decision log, data model, contracts
```

## Getting started

Backend (needs Docker):

```bash
cd backend-ai
docker compose -f docker-compose.dev.yml up --build
# API docs: http://localhost:8000/docs
```

App (needs Flutter):

```bash
cd flutter
flutter pub get
flutter run
```

Checks, deployment and the research replay are described in [`backend-ai/README.md`](backend-ai/README.md), [`flutter/README.md`](flutter/README.md) and [`ml/replay/README.md`](ml/replay/README.md). Contributors read [`AGENTS.md`](AGENTS.md) and [`docs/TEAM_WORKFLOW.md`](docs/TEAM_WORKFLOW.md) first.

## Privacy

Remori listens and looks all day, so privacy is a requirement, not a feature.

- Video is never streamed. Frames the gate doesn't keep never leave the glasses; only a small vector does.
- Raw audio is deleted once it has been transcribed.
- People who aren't enrolled are blurred before any photo reaches a cloud model. Unknown-face samples are kept for caregiver review for at most 30 days.
- Photos of other people expire after 30 days unless pinned.
- A visible listening light, a button gesture to pause memory, household consent, encryption on the glasses and an audit log.
- This repository holds no personal data, recordings or keys. Research datasets are used for evaluation only, never in the product.

## Team

| # | Name | |
| --- | --- | --- |
| 1 | Ahmed Mostafa | احمد مصطفى جمال الدين عبدالهادي (team leader) |
| 2 | Ahmed Kamal | أحمد محمد كمال زهر |
| 3 | Abdelrahman Osama | عبدالرحمن أسامه السيد محمد |
| 4 | Nouran Ismail | نوران محمد محمد احمد اسماعيل |
| 5 | Malak Sadr El-Din | ملك صدرالدين حسن عبدالرحمن |
| 6 | Malak Mohamed | ملك محمد حسن الشرقاوي |
| 7 | Aya Waleed | آية وليد محمد محمد شحاتة |
| 8 | Mohamed Hesham | محمد هشام احمد الشربيني |

### Supervisors

- Dr. Doaa Adel Al-Tantawy (د/ دعاء الطنطاوي)
- Eng. Ahmed Semida (م/ احمد صميدة)
