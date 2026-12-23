# Internship Task 5 — database, checkout recording and upload

Task 5 is implemented as an isolated workflow. It does not modify Task 3 or Task 4.

## What the branch contains

- `task5_data.py`: selects companies with no non-empty `videos.video_url` and fills only blank address columns from Task 3's `raw_json.postal_address`.
- `task5_capture.py`: detects a visible shipping address form, captures Chromium CDP screencast frames, encodes WebM with FFmpeg, and uploads through the existing `POST /upload` endpoint.
- `task5_discover_magento.py`: read-only homepage scan that identifies Magento shops among eligible companies; it does not add products, open checkout, enter addresses, or write to the database.\n- `capture_address_video.py`: the main one-company runner and required Task 5 entry point. It reuses the Task 4 Magento cart/checkout agent, launches headed Chromium with the unpacked QWFV extension, types address values slowly, and never submits the order.
- Tests: `tests/test_task5_data.py` and `tests/test_task5_capture.py`.

## Safety limits

- The runner refuses batch sizes other than one company.
- It selects only companies without a non-empty uploaded `videos.video_url`.
- It does not overwrite existing address values.
- It stops if the address is incomplete, a non-Magento platform is detected, a Cloudflare/CAPTCHA challenge appears, or the shipping form cannot be identified.
- Recording begins only after the address form is visible.
- The order is never submitted.
- QWFV requests may send the entered address data to the extension's configured QAddress service. Verify that the service and test account are authorized before running.

## Prerequisites

- Python 3.11+ and project requirements installed.
- Docker services running and the existing local web service reachable at `http://127.0.0.1:8000`.
- FFmpeg available on PATH.
- `DEEPSEEK_API_KEY` configured in the private `.env` file.
- QWFV extension unpacked locally, with its `manifest.json` in the extension directory.
- Database environment variables configured in `.env`.

Add this optional setting to `.env` if the upload service uses another address:

```dotenv
TASK5_UPLOAD_URL=http://127.0.0.1:8000/upload
```

## Find a suitable Magento company\n\nThe first database candidate may use another platform. Before running checkout, scan eligible homepages without changing the database:\n\n```bash\npython task5_discover_magento.py --limit 50\n```\n\nUse the exact company name marked `eligible_magento` with the runner below. This scan only visits homepages; it does not add products or proceed to checkout.\n\n## First test — exactly one company

Run from the repository root. Replace the extension path with the actual directory where QWFV was extracted:

```bash
python capture_address_video.py --extension-dir "./extensions/qwfv-integration-chrome-extension-1.0.0" --limit 1
```

To select one specific company:

```bash
python capture_address_video.py --company "Exact Company Name" --extension-dir "./extensions/qwfv-integration-chrome-extension-1.0.0"
```

The runner uses a persistent Chrome profile at `task5_chrome_profile/`. Close other Chrome processes using that profile before running. The recording is saved under `task5_recordings/`; a successful upload must return a non-empty `video_url`.

Do not run repeated tests until the QWFV service response and the resulting address fields have been checked. The extension's QAddress authorization/configuration is external to this repository and is not assumed or hard-coded here.

## Tests

```bash
python -m pytest -v tests/test_task5_data.py tests/test_task5_capture.py
```
