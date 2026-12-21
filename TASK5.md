# Internship Task 5 — database foundation

This initial patch adds a separate Task 5 database module and unit tests.

- Selects companies without a non-empty `videos.processed_video_url`.
- Defaults to one eligible company and supports an exact company-name filter.
- Fills only blank `postcode`, `city`, `street`, and `house_no` columns from
  `raw_json.postal_address`, preserving every existing nonblank value.
- Does not change Task 3, Task 4, the database schema, or existing video records.

The browser/QWFV/video-capture workflow is not part of this initial database
commit. It will be added after the QWFV service response and extension behavior
are verified. Do not run a batch job until the one-company test is complete.
