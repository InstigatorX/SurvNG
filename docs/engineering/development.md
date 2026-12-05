# Testing and CI

Developer notes for running SurvNG's tests and looking after the CI runner.
The end-to-end pipeline is described in [VIDEO_PIPELINE.md](../../VIDEO_PIPELINE.md).

## Python tests

Run tests through the bounded wrapper, so an interrupted or wedged native
worker cannot stay resident after the run:

```bash
scripts/run-tests.sh -q
scripts/run-tests.sh -q tests/test_docker_packaging.py
```

A run is limited to 180 seconds; set `SURVNG_TEST_TIMEOUT_SECONDS` for a
deliberately long campaign. Runs are serialized with a lock file
(`SURVNG_TEST_LOCK_FILE`, default `/tmp/survng-pytest.lock`).

`scripts/verify-architecture.sh` checks one boundary at a time:

| Suite | Checks |
| --- | --- |
| `static` (default) | Codex guidance, CI test assignment and the dependency lock |
| `lifecycle` | Manager reload, worker startup and motion admission (build the frontend first) |
| `recording` | Recorder lifecycle, retention and recording route leases |
| `media` | Fragmented MP4 remuxing with local FFmpeg and ffprobe |

## Recording playback soak test

Install the Playwright browser once, then scrub a day that has enough
recordings:

```bash
npx --prefix frontend playwright install chromium
DATE=2026-07-11 CAMERA=front-door SOURCE=main SOAK_SECONDS=90 SCRUBS=12 \
  npm --prefix frontend run test:recordings-soak
```

It fails on media errors, stalled playback, failed segment requests, unstable
fragment URLs, scrubber and video drift, or a timeline that does not advance.
Requests cancelled by moving between scrub positions are ignored.
`SURVNG_URL` selects the server.

To check that today's timeline picks up newly finished segments while the
page stays open:

```bash
CHECK_GROWTH=1 CAMERA=front-door SOURCE=main SOAK_SECONDS=30 SCRUBS=8 \
  npm --prefix frontend run test:recordings-soak
```

## HLS fixture test

A self-contained check of HLS segment boundaries and seeking, using the
production remux output:

```bash
python frontend/tests/fixtures/generate-recording-hls.py --output /tmp/survng-hls
HLS_RECORDING_FIXTURES=/tmp/survng-hls node frontend/tests/hls-recording-video.mjs
```

`HLS_RECORDING_SERVE=1` serves the fixture for manual testing in Safari or
another browser. `HLS_RECORDING_BROWSER=webkit` uses an installed Playwright
WebKit; `HLS_RECORDING_HEVC=1` also tests HEVC and codec changes on a browser
that supports them.

## Playback switches

On **Timeline**, `?transport=hls` or `?transport=original` forces a playback
method and is remembered in that browser; `?transport=auto` clears it.
`?playbackdebug=1` shows an on-screen readout of transport, waits, stalls,
seek times and media errors; `?playbackdebug=0` hides it. Safari and iOS
browsers play HLS natively; Chromium browsers use Shaka.

Linux Chromium has no Safari HEVC pipeline, so test Safari on a Mac and on a
physical iPhone or iPad: play across several segment boundaries, scrub to
distant times, and confirm playback resumes without a black frame. Use an
H.265 camera to exercise `hvc1` playback.

## CI runner maintenance

`.github/workflows/runner-maintenance.yml` runs `scripts/github-runner-cleanup.sh`
on the self-hosted runner daily at 05:00 UTC and on demand (**Actions →
Runner maintenance → Run workflow**). CI, nightly and Docker publish jobs run
it with `--publish` before they start.

```bash
scripts/github-runner-cleanup.sh --light        # build cache and dangling images older than 7 days
scripts/github-runner-cleanup.sh --publish      # stopped containers only; keeps build cache
scripts/github-runner-cleanup.sh --standard     # default: build cache and images older than 24 h
scripts/github-runner-cleanup.sh --aggressive   # all unused images, stale temp dirs, tool caches
```

Below 15% free space on the root filesystem (`RUNNER_MIN_FREE_PCT`), a run
escalates to the next stronger mode, except `--publish`.

Do not prune Docker volumes from CI on a host that also runs SurvNG.
