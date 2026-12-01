# Magento Video Recorder

This repository contains three retained parts of the project:

- the original Python/Playwright browser recorder;
- the C#/.NET implementation from the earlier test task (`csharp/`);
- the Dockerized Flask/PostgreSQL service and the zoom-processing feature for Internship Task 2.

## Internship Task 2 — Zoom effect

The Python recorder captures zoom toggle events while recording a browser session. The events are written to a JSON sidecar file next to the recorded video. `apply_zoom.py` uses FFmpeg to render a smooth zoom-in, hold, and zoom-out effect around the recorded cursor position.

### How zoom capture works

- Press `F5` during a recording to toggle zoom at the current cursor position.
- `window.__zoomAt(x, y)` is also exposed in the browser page for programmatic toggling.
- A colored ring briefly indicates the toggle in the browser recording.
- Zoom events are stored in `<video-name>.webm.zoom.json` (the sidecar filename is the complete video filename followed by `.zoom.json`).
- If no zoom events were recorded, no sidecar is created.

The existing `qscript.py` scenario also uses `window.__zoomAt(x, y)` to demonstrate a zoom around the first search result.

### Apply zoom locally

FFmpeg and `ffprobe` must be available on `PATH`.

```bash
python apply_zoom.py --video ./video/Example_Company.webm
```

The processor reads `./video/Example_Company.webm.zoom.json` automatically and writes a processed file beside the source video. Use `--output` to choose another output path:

```bash
python apply_zoom.py \
  --video ./video/Example_Company.webm \
  --output ./video/Example_Company_zoomed.webm
```

When the sidecar is missing or its `events` array is empty, the processor makes an unchanged file copy rather than re-encoding the video. For videos with zoom events, it applies the FFmpeg `zoompan` filter and writes a processed WebM file.

## Internship Task 1 — Docker, Apache, Flask and PostgreSQL

The web application runs two services with Docker Compose:

- `web`: Apache + mod_wsgi + Flask, exposed at `http://localhost:8000`;
- `db`: PostgreSQL 16.

The Docker image installs FFmpeg for server-side video processing. The web service waits for the PostgreSQL healthcheck and initializes/migrates the `videos` table when it starts.

### Storage model

Video files and their optional zoom sidecars are stored in the Docker named volume mounted at `/app/uploads`. PostgreSQL stores video metadata and URLs, including `video_url` and `processed_video_url`; the video binary data itself is not stored inside PostgreSQL.

The database and uploaded files survive container recreation as long as the named volumes are not deleted.

### Requirements

- Docker Engine
- Docker Compose v2

### Configure and start

Copy the example environment file and set a private database password:

```bash
cp .env.example .env
```

Set `DB_PASSWORD` in `.env`, then build and start the services:

```bash
docker compose up --build -d
docker compose ps
```

Check the service status:

```bash
curl http://localhost:8000/
```

### API

- `POST /upload` — multipart upload. Required fields: `company_name` and `file`. Optional field: `zoom_sidecar` (JSON sidecar file). The service saves the source video and sidecar, processes the video, and returns both `video_url` and `processed_video_url`.
- `POST /process?company_name=...` — reprocesses the saved source video for a company and updates `processed_video_url`.
- `GET /get_video_url?company_name=...` — returns the source and processed video URLs for a company.
- `GET /media/<filename>` — serves a source or processed video with HTTP byte-range support.
- `GET /videos` — lists video records and their metadata.
- `GET /` — service status and endpoint list.

Example upload with a zoom sidecar:

```bash
curl -X POST http://localhost:8000/upload \
  -F "company_name=Example Company" \
  -F "file=@./video/Example_Company.webm" \
  -F "zoom_sidecar=@./video/Example_Company.webm.zoom.json;type=application/json"
```

For a video without zoom events, omit the `zoom_sidecar` field:

```bash
curl -X POST http://localhost:8000/upload \
  -F "company_name=Example Company" \
  -F "file=@./video/Example_Company.webm"
```

Retrieve the saved URLs:

```bash
curl "http://localhost:8000/get_video_url?company_name=Example%20Company"
```

Re-run processing:

```bash
curl -X POST \
  "http://localhost:8000/process?company_name=Example%20Company"
```

### Persistence

Stop and recreate the containers without deleting the named volumes:

```bash
docker compose down
docker compose up -d
```

The database records and uploaded files remain available. Do not use `docker compose down -v` if you want to preserve the data; `-v` removes the named volumes.

Stop the services:

```bash
docker compose down
```

### Configuration and secrets

Database connection settings are supplied through environment variables. Keep the real `.env` file private and do not commit it. `.env.example` is the safe template.

## Python — Browser recorder

The original Python CSV-driven Playwright implementation remains available.

### Requirements

- Python 3.9+
- Chromium installed through Playwright

### Setup

```bash
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
```

Put data in `input.csv` using a semicolon delimiter and this exact header:

```text
URL;Company Name;Language;Country;Postcode;City;Street;HouseNo
```

Run the recorder:

```bash
python capture_video.py
```

Videos and zoom sidecars are saved under `./video/`.

## Tests

Install pytest in the active Python environment if it is not already installed:

```bash
python -m pip install pytest
```

Run the automated tests from the repository root:

```bash
python -m pytest -v
```

The tests cover zoom event capture, zoom-pair/filter construction, no-event copy behavior, and selected Docker/service integration contracts.

## Earlier C# implementation

The C#/.NET 8 implementation is retained in `csharp/`. It includes the ASP.NET Core web service, SQLite metadata storage, video upload, and Chromium preview.

See [C# implementation instructions](csharp/README.md) for setup and usage.
