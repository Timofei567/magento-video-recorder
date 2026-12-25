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


## Internship Task 3 — Company data and Impressum enrichment

Task 3 adds a PostgreSQL `companies` table, a browser-based CSV import page, JSON read endpoints, and a standalone DeepSeek enrichment worker.

### Configure DeepSeek

Set `DEEPSEEK_API_KEY` in the local `.env` file. The key is passed to the web container as an environment variable and is never stored in source code. The default model is `deepseek-chat`; override it with `DEEPSEEK_MODEL` if required.

### Import companies

Open `http://localhost:8000/upload_companies` and upload a UTF-8 semicolon-delimited CSV with the header `URL;Company Name;Language;Country;Postcode;City;Street;HouseNo;Web`. A sample is provided in `companies.sample.csv`.

The importer inserts new companies and updates only CSV-sourced columns on re-import. It does not clear enrichment results or statuses.

### Read company data

- `GET /companies` — all company records; optional `?status=0` through `?status=5` filter.
- `GET /companies/<company_name>` — one company including extracted fields and `raw_json`.

### Run enrichment

Run inside the web container (or in a Python environment with the project requirements installed):

```bash
docker compose exec web python enrich_companies.py
# Optional filters:
docker compose exec web python enrich_companies.py --company "nutrimmun GmbH"
docker compose exec web python enrich_companies.py --limit 10
docker compose exec web python enrich_companies.py --status 3
```

The worker discovers Impressum/Imprint links, extracts visible text, removes page chrome, and applies a head-and-tail legal-anchor reduction before calling DeepSeek. It logs approximate token counts before and after reduction. Status codes follow the internship specification: 0 OK, 1 no Impressum link, 2 parsing failed, 3 incomplete address, 4 transport/API error, 5 no website.

Run the Task 3 tests with `python -m pytest -v`.


## Internship Task 4 — AI browser agent

`magento_cart_agent.py` launches a persistent Playwright Chromium profile, exposes it over CDP, and attaches Browser-Use 1.0.6 to that same browser. The agent inspects each shop, dismisses consent overlays, attempts to add a product, verifies Magento cart state independently through `mage-cache-storage`, and captures the checkout shipping form when it reaches it.

Cloudflare challenges and CAPTCHA pages are recorded as blocked. The agent does not try to bypass anti-bot protection. Non-Magento platforms are identified and reported as platform mismatches; the Magento cart key is not expected on those platforms.

### Setup

Use Python 3.11+ and install the pinned dependencies:

```bash
python -m venv .venv
source .venv/bin/activate
# Windows: .venv\\Scripts\\activate
pip install -r requirements.txt
python -m playwright install chromium
```

Set `DEEPSEEK_API_KEY` in the local `.env` file. Keep `.env` private; only the blank `.env.example` template belongs in Git. The default agent model is `deepseek:deepseek-flash` (overridable with `MAGENTO_MODEL` or `--model`).

### Run

The sample `urls.txt` contains the six test shops from the task. It accepts one URL per line, ignores blank lines and `#` comments, and adds `https://` to bare domains.

```bash
python magento_cart_agent.py --urls urls.txt
```

If Playwright's Chromium is unavailable, use an installed browser:

```bash
python magento_cart_agent.py --urls urls.txt --channel chrome
# or:
python magento_cart_agent.py --urls urls.txt --channel msedge
```

Useful options include `--headless`, `--proxy`, `--user-agent`, `--cookies`, `--stealth-js`, `--profile-dir`, `--max-steps`, `--timeout`, `--stop-on-success`, `--screenshot-dir` and `--output`. Proxy URLs may include credentials; prefer environment variables for API keys rather than command-line arguments.

The script writes per-URL status, detected platform, Cloudflare markers, agent result, independently read cart data, and screenshot path to `magento_cart_results.json`. Checkout screenshots are written under `checkout_screenshots/`. These runtime artifacts are ignored by Git.

### Task 4 tests

Run the repository tests with:

```bash
python -m pytest -v
```


## Internship Task 5 — checkout address video

The Task 5 main tool is `capture_address_video.py`. It selects companies that do not yet have a non-empty `videos.video_url`, fills only missing address fields using the existing Task 3 enrichment logic, and runs a Magento checkout address-entry scenario using the browser automation approach from Task 4. Task 3 and Task 4 source files are reused without modification.

### What it does

- Selects companies without a ready source video (`videos.video_url`).
- Fills missing `postcode`, `city`, `street` and `house_no` values from existing company data or Task 3 Impressum extraction; existing non-empty values are not overwritten.
- Opens the Magento shop, cart and checkout.
- Launches headed Chromium with the unpacked QWFV extension and a persistent profile per company.
- Waits until the shipping address form is visible before starting the recording.
- Enters and validates the address, and checks QWFV/QAddress autocomplete responses.
- Records the browser session with the visible cursor, saves WebM and uploads it to `POST /upload`.
- Saves per-company status, address/autocomplete outcome, local video path and upload URLs to `task5_results.json`.

The tool stops on non-Magento platforms, Cloudflare/CAPTCHA challenges, missing checkout forms, failed QWFV responses or address mismatches. **It never submits an order.**

### Requirements and configuration

- Python 3.11+ and dependencies from `requirements.txt`.
- Docker services running, with PostgreSQL and the Flask upload endpoint available at `http://127.0.0.1:8000/upload`.
- FFmpeg available on `PATH`.
- The supplied QWFV Chrome extension unpacked locally; its directory must contain `manifest.json`.

Copy the example environment file if you have not already done so:

```bash
cp .env.example .env
```

Set the database credentials and `DEEPSEEK_API_KEY` in the private `.env` file. Configure the extension directory and upload endpoint:

```dotenv
QWFV_EXTENSION_DIR=./extensions/qwfv-integration-chrome-extension-1.0.0
TASK5_UPLOAD_URL=http://127.0.0.1:8000/upload
```

Keep `.env` private; never commit real credentials.

### Run

Start the Docker services, activate the virtual environment, and run one company first:

```bash
docker compose up -d
source .venv/bin/activate
python capture_address_video.py --limit 1
```

To target a specific company:

```bash
python capture_address_video.py --company "Exact Company Name" --limit 1
```

The default limit is one company. Review `task5_results.json` before increasing it. The Chrome profile is stored under `task5_chrome_profile/<company>/`; close any Chrome process using that profile before rerunning. Local recordings are stored under `task5_recordings/`. These runtime files are ignored by Git.

A representative per-company result is provided in [task5_results.example.json](task5_results.example.json). It includes status, video path and URLs, entered address, address-match outcome and QWFV autocomplete request outcome.

### Safety and tests

- Companies are processed sequentially; keep the initial run limited to one company and review its result.
- Existing non-empty address values are never overwritten by the Task 3 fallback.
- Companies with a non-empty `videos.video_url` are skipped.
- Recording starts only after the checkout shipping address form is visible.
- QWFV may send entered address data to its configured QAddress service; confirm authorization before use.
- The script does not place or submit orders.

Run the Task 5 checks:

```bash
python -m py_compile capture_address_video.py
python -m pytest -v tests/test_capture_address_video.py
```


## Internship Task 6 — shareable HTML5 video player

Task 6 adds opaque, shareable video links to the existing Flask service. The real sequential \`companies.id\` is never placed in the URL. Each token is an HMAC-SHA256 digest generated with the private \`VIDEO_LINK_SECRET\`.

### Configuration

Add a long, random \`VIDEO_LINK_SECRET\` to the private \`.env\` file. Do not commit the real value. The \`.env.example\` value is only a placeholder. Set \`VIDEO_BASE_URL\` to the externally reachable base URL used when printing links (for example \`http://localhost:8000\` for local testing).

\`\`\`bash
# Example: generate a secret locally, then paste it into .env.
python -c "import secrets; print(secrets.token_urlsafe(48))"
docker compose up -d --build
\`\`\`

The web container receives \`VIDEO_LINK_SECRET\` from \`.env\`. Existing databases are migrated automatically on service startup; \`schema.sql\` also contains the idempotent \`link_token\` and \`video_opened\` changes.

### Generate shareable links

After companies have uploaded videos, generate links for companies that do not have a token yet:

\`\`\`bash
source .venv/bin/activate
python make_video_links.py
\`\`\`

Useful options:

\`\`\`bash
python make_video_links.py --company "Exact Company Name"
python make_video_links.py --base-url https://videos.example.com
python make_video_links.py --force
\`\`\`

The script joins \`companies\` to \`videos\`, skips empty video URLs, stores each token and prints \`/watch?id=<token>\`. It is idempotent unless \`--force\` is supplied. If \`VIDEO_LINK_SECRET\` changes, regenerate all links with \`--force\`.

### Player and view tracking

Open a printed link in a browser. \`GET /watch?id=<token>\` renders the company's native HTML5 \`<video controls>\` player using \`videos.video_url\`. Missing tokens return HTTP 400; unknown tokens return a generic HTTP 404. The page does not expose the internal company id.

The player measures actual playback time only: paused, seeking and buffering periods are excluded. It reports on playback completion and when the page is hidden/closed, using \`navigator.sendBeacon\` with a keepalive fetch fallback. \`POST /watch_progress\` ignores views of 5 seconds or less, validates and caps unreasonable durations, and stores the longest observed duration in \`companies.video_opened\` using SQL \`GREATEST\`. The duration is stored as integer seconds.

When playback ends, the page displays **Try our Demo Shop**, linking to https://demo.magento.qaddress.com in a new tab. No third-party player or JavaScript framework is used.

### Task 6 tests

\`\`\`bash
python -m py_compile make_video_links.py web_service.py
python -m pytest -v tests/test_task6_video_links.py
\`\`\`
