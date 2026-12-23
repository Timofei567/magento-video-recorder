# Internship Task 5 — address video capture

## Main deliverable

`capture_address_video.py` is the single Task 5 tool. It handles:
- selecting companies that do not yet have a non-empty `videos.video_url`;
- filling only missing address columns from Task 3's existing `raw_json`, then running Impressum extraction when needed;
- opening a Magento cart and checkout using the existing Task 4 browser agent;
- launching headed Chromium with the unpacked QWFV extension and a company-specific persistent profile;
- waiting for the visible checkout address form before recording;
- typing and validating postcode, city, street and house number;
- checking QWFV/QAddress HTTP responses;
- recording the visible browser with the cursor, encoding WebM and uploading it to `POST /upload`;
- saving per-company results to `task5_results.json`.

Task 3 and Task 4 source files are reused and are not modified by Task 5.

## Prerequisites

- Python 3.11+ and dependencies from `requirements.txt`.
- Docker services running; upload service available at `http://127.0.0.1:8000`.
- PostgreSQL credentials and `DEEPSEEK_API_KEY` in the private `.env`.
- FFmpeg available on PATH.
- QWFV Chrome extension unpacked locally, with `manifest.json` in its directory.

Optional upload URL in `.env`:

```dotenv
TASK5_UPLOAD_URL=http://127.0.0.1:8000/upload
QWFV_EXTENSION_DIR=./extensions/qwfv-integration-chrome-extension-1.0.0
```

## Run one company

```bash
source .venv/bin/activate
python capture_address_video.py \
  --company "Exact Company Name" \
  --extension-dir "./extensions/qwfv-integration-chrome-extension-1.0.0" \
  --limit 1
```

The default results file is `task5_results.json`. It stores one latest result per company, including status, video path and URLs, entered address, address-match outcome, and QWFV autocomplete request outcome. A representative sample is committed as `task5_results.example.json`. Override the output path with `--results-file`.

The Chrome profile is stored under `task5_chrome_profile/<company>/`; close Chrome instances using that profile before running again. Local recordings are stored under `task5_recordings/`.

## Safety

- Companies are processed sequentially. The default is `--limit 1`; increase the limit only after reviewing the one-company result.
- It selects only companies without a non-empty source `video_url`.
- Existing non-empty address values are never overwritten by the Task 3 fallback.
- It stops on non-Magento platforms, Cloudflare/CAPTCHA challenges, missing checkout forms, failed QWFV responses or address mismatches.
- Recording starts only after the shipping address form is visible.
- It never submits an order.
- QWFV may send entered address data to its configured QAddress service. Confirm authorization before use.

## Tests

```bash
python -m py_compile capture_address_video.py
python -m pytest -v tests/test_capture_address_video.py
```
