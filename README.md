# SYSTEM://GRASS

A **local-first outdoor quest game**. An AI "System" assigns you one outdoor
micro-quest per day, judges your photo evidence, narrates the verdict, and
tracks your rank from F to S - with real penalties for ignoring it.

Built for the **Hacktoberfest 2026 Open-Source AI Challenge: Week 1
("Touch Grass")**. Submission post tagged `#hf26challenge`.

## What makes it different

- **100% local.** Quest generation and judgment run on your own machine via
  Ollama (Gemma). No cloud, no accounts, no API keys. Your photos never leave
  your laptop.
- **Phone = terminal.** A mobile web app on your LAN captures evidence; the
  brain stays home. The screen is the shortest part of the experience.
- **Consequences, not confetti.** Ranks, XP, streaks, demotions. The System
  is harsh but recovery is always one quest away.
- **System-window aesthetic.** Isekai-inspired interface. Original names and
  lore - not affiliated with any rights holder.

## Docs

- [docs/design.md](docs/design.md) - frozen v1 design
- [docs/research.md](docs/research.md) - competitive/technical research
- [docs/concept.md](docs/concept.md) - original concept notes
- [docs/challenge-week1.md](docs/challenge-week1.md) - challenge brief

## Run (dev)

```
ollama pull gemma3:4b
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Open `http://<your-laptop-ip>:8000` on your phone (same Wi-Fi).

To try it without Ollama, set `GRASS_MOCK=1` (scripted quests and verdicts) and `GRASS_VISION=off`.

Tests and lint:

```
pip install -r requirements-dev.txt
python -m pytest        # backend (Ollama and CLIP are mocked)
ruff check .
node --test tests/js/*.test.js   # frontend upload-outcome logic
```

CI (`.github/workflows/ci.yml`) runs the same on every push and pull request.

## API

- `GET /api/state` - today's quest, player, latest verdict
- `POST /api/evidence` - multipart `quest_id`, `captured_at` (ISO-8601), `files`
- `GET /api/log?limit=50&offset=0&passed=true|false` - verdict history (`limit` 1-200), with `total`
- `GET /api/stats` - lifetime pass/fail/ignored counts, best streak, XP to next rank
- `GET /api/quests/{id}` - one quest with its verdict and evidence count (404 if unknown)
- `GET /api/health` - Ollama reachability and mode

Upload limits: `GRASS_MAX_FILES` (default 20 per submission) and
`GRASS_MAX_UPLOAD_MB` (default 25 per file); over the limit returns 413.
The page treats any 4xx other than 409 as final: the buffered photos are
dropped and the reason is shown so you can capture again. A quest closes at
the end of its deadline hour on the day it was issued.

## License

The project is governed by the MIT license. This section directs users to the LICENSE file for complete details regarding the terms of use.
