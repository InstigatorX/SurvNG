# Video pipeline optimization

Phase 0 was skipped. Recording stream-copy and go2rtc/WebRTC are unchanged.

The capture-transport and color-reuse benchmarks below also run nightly with fixed synthetic inputs; see [nightly-benchmarks.md](nightly-benchmarks.md).

| Phase | Change | CPU | p95 latency | Copies | RSS | Result |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Raw BGR instead of BMP on the live capture pipe (FFmpeg 8.1.2) | Lower at 720p | Read p95 lower at 720p | One pipe fill into the NumPy frame | Similar | Keep |
| 2 | Hardware decode on the one live capture process, then the Phase 1 software path | Not measured | Not measured | Same bgr24 pipe after hwdownload | Not measured | Revert the live wiring. QSV stays on recorded evidence frames |
| 3 | Reuse an analysis-sized BGR frame as the color slot, and reuse its gray in the illumination filter | About 0.04 ms less preprocess at 640x360 | Not a capture-read change | Drops the same-size color resize | Same | Keep |
| 4 | Keep export, timelapse and VAAPI event-clip frames on the GPU; decode only keyframes for sparse timelapses | Synthetic H.264 tested on VAAPI and QSV | Not a capture-read change | No download/upload between decode and encode | Not measured | Keep, with the previous commands as fallbacks |

## Phase 1 — raw BGR transport

### Current state

`FfmpegCaptureBackend` in `survng/app/camera_capture.py` decoded the live/substream in software FFmpeg, then encoded BMP into `image2pipe`. Python parsed the BMP and copied it into a contiguous BGR array. `CaptureHandle.read()` still returns a caller-owned frame. Motion, snapshots, and live detection were not changed.

### Change

Default `capture_frame_transport` is `rawvideo`:

`FFmpeg -> bgr24 -> rawvideo -> one read into a new uint8 array`

Each output frame is preceded by a `showinfo@capture=checksum=0` line. The reader does not consume stdout until that line provides the width and height, so a resolution change starts a new fixed-size read instead of shifting frame boundaries. The geometry queue is bounded at 64 entries and stores only dimensions. Stderr is read with `read1` so a large frame cannot block the geometry line behind a full-buffer read.

`capture_frame_transport=bmp` keeps the previous command and parser. Applying it requires a process restart.

### Risks

- Showinfo is required for safe framing. `-loglevel info` stays on for this transport.
- A geometry-index jump or an oversized frame fails the capture process and uses the existing reconnect path.
- Saturated file decode is slower in wall time because each frame waits for its stderr line. Live sample intervals are much larger than that wait.

### Tests

`tests/test_camera_capture.py` covers the raw command, the BMP fallback command, owned frames across a resolution change, alignment failure, the oversized-geometry reject, a real FFmpeg BGR decode, and a 640x360 file that previously deadlocked.

### Benchmark

Measured with FFmpeg 8.1.2, the same build the image pins in the Dockerfile. `scripts/benchmark_capture_transport.py` runs the production backend against a local H.264 file as fast as decode allows. It is not a paced RTSP session. Clock resolution on this machine is 10 ms, so the smaller deltas are coarse. Median of 3 runs:

640x360, 90 delivered frames:

| Transport | FFmpeg CPU / frame | Python CPU / frame | Read p95 | FFmpeg RSS |
| --- | --- | --- | --- | --- |
| bmp | 1.67 ms | 0.67 ms | 1.00 ms | 79 MB |
| rawvideo | 1.44 ms | 0.22 ms | 0.90 ms | 83 MB |

1280x720, 60 delivered frames:

| Transport | FFmpeg CPU / frame | Python CPU / frame | Read p50 | Read p95 | FFmpeg RSS |
| --- | --- | --- | --- | --- | --- |
| bmp | 5.00 ms | 3.17 ms | 3.20 ms | 4.56 ms | 119 MB |
| rawvideo | 3.83 ms | 1.00 ms | 1.25 ms | 2.59 ms | 112 MB |

Payload bytes match: both paths deliver the same BGR arrays. At 720p, FFmpeg CPU and the read tail both drop, and Python CPU drops because the BMP parse and extra contiguous copy are gone. Saturated 720p wall time was about 0.28 s (BMP) versus 0.26 s (raw). At 640x360 the raw run still spends more wall time waiting on the showinfo line (about 0.21 s versus 0.14 s). Both are far under an 8 fps live interval.

### Recommendation

Keep for the FFmpeg 8.1.2 runtime. Roll back with `capture_frame_transport` set to `bmp` if a camera cannot tolerate the stderr framing. Further capture CPU gains still depend on avoiding software decode.

## Phase 2 — hardware decode on the live capture process

### Current state

Phase 1 still decodes the live/substream in software inside the one persistent `FfmpegCaptureBackend` process, then writes bgr24. Recorded-frame decode is a separate FFmpeg invocation and is unchanged: `auto` and `off` stay on CPU there.

### Change

Live capture reads the existing `hardware_acceleration` setting (`auto`, `qsv`, `vaapi`, `off`). `auto` tries Intel QSV, then VAAPI, then the Phase 1 software command. An explicit mode tries that device and then software. `off` is software only.

A plan is used only when a real `/dev/dri/renderD*` node exists and `ffmpeg -hwaccels` lists that method. The default render-node path is not treated as present. The hwaccel list is cached per FFmpeg binary. The probe runs outside that cache lock. `off`, and every mode when no render node exists, do not probe FFmpeg.

The hardware filter is `select`, then `hwdownload,format=nv12`, then `format=bgr24`, then the existing rawvideo `showinfo` line. Device arguments are input options, before `-i`. Downstream frames stay caller-owned bgr24. There is still one FFmpeg process per source: a failed plan is closed before the next plan starts, inside the same open, so reconnect backoff is not the hardware fallback.

The capture backend is created when the manager starts. It does not receive `hardware_acceleration`. That setting remains on the recorded-evidence decoder. The live command is the Phase 1 software command, including when the configured mode is `qsv`.

### Risks

- If `select` cannot run on hardware frames, that plan exits and the open continues with software decode.
- `hwdownload` plus the nv12-to-bgr24 conversion can erase the decode savings. That was not measured here.
- A hardware plan that hangs until the open timeout delays the software attempt by that timeout. A plan that exits is closed immediately and the next plan starts.

### Tests

Plan order, the skipped probe when no render node exists, and the QSV command shape are unit-tested. A real FFmpeg 8.1.2 file open with QSV pointed at a missing device falls back to software and reports `decode_plan=cpu`. `auto` with no render node stays on the Phase 1 command.

### Benchmark

This machine has no `/dev/dri` render node, so hardware decode and the hwdownload copy were not timed. With `auto`, the command that actually runs is the Phase 1 software command. Do not treat that as a GPU result.

### Recommendation

Do not put this on the persistent live capture process. On a host whose `hardware_acceleration` is `qsv`, those live processes hold the render node that recorded evidence frames also use, and the incident picture falls back to the substream. The manager leaves live capture on the Phase 1 software command. `hardware_acceleration=qsv` still applies to recorded evidence frames.

## Phase 3 — gray for motion, color only where a consumer needs it

### Consumer map

Live capture is still one software bgr24 pipe. Phase 2's hardware plan is not wired into that process. Recorded evidence frames still decode through their own FFmpeg process and still follow `hardware_acceleration`.

| Consumer | What it needs | What Phase 3 does |
| --- | --- | --- |
| Live capture pipe | Full bgr24 | Unchanged |
| Snapshots, live object detection, scene discovery | That same full bgr24 frame | Unchanged |
| Tracking catch-up | bgr24, resized only above 640 px wide | Unchanged |
| Recorded evidence frames | Full color from the separate decoder | Unchanged |
| Motion submission | A private bgr24 copy, because detection and tracking share the capture buffer | Kept |
| Motion color slot | Downscaled bgr24 for illumination chroma and the fast-evidence token | Reuse the private copy when it is already the analysis size |
| EMA, difference, blobs, score | Blurred gray, already cached as `gray_blur` | Unchanged |
| Illumination structure | Unblurred gray of those color frames | Use the cached gray. Anchor and background pairs still convert, because those copies are not the cached gray |
| Spatial alignment, detector RGB, face, depth, search | Their own conversions of the frame they receive | Unchanged |

The qualification stages already skip a second gray conversion and blur when the cached derivative matches. Color was still resized again on the way into that cache, including when the live frame's long edge was already the motion `frame_width`.

### Change

`_preprocess_frame` keeps a frozen, owned bgr24 frame as the color slot when its width and height are already the analysis size. A writeable frame is still copied, so a caller's buffer is not frozen. A larger frame still uses `INTER_AREA` downscale, then one gray conversion and one blur.

Continuous qualification passes that unblurred gray beside the color history. The illumination filter uses it for the Sobel structure measurement. Chroma and luminance polarity still come from the color frame. A missing or mismatched gray buffer falls back to converting the color pair, which is the previous behavior.

Detection thresholds, tracking, snapshot geometry, recording, and the live FFmpeg command are unchanged.

### Tests

`tests/test_motion_analysis_service.py` covers reuse of a frozen analysis-sized frame, the copy that remains for a writeable frame, and passing the cached gray into continuous qualification. `tests/test_adaptive_motion.py` checks that the cached gray produces the same illumination features as converting the color pair, including when a mismatched gray buffer is ignored.

### Benchmark

`scripts/benchmark_motion_color_reuse.py`. Median of 9 passes of 400 frames. This host was serving cameras, so the smaller deltas are coarse. One run:

| Path | Time |
| --- | --- |
| 640x360 resize, then gray and blur | 0.134 ms |
| 640x360 reuse the color frame, then gray and blur | 0.090 ms |
| 1280x720 downscale, then gray and blur | 0.185 ms |

The 1280x720 path still downscales. Repeated runs kept the reuse path below the same-size resize, by about 0.03–0.04 ms on the quieter passes. At a 640-wide analysis frame that is the whole saving: one fewer BGR buffer per sample. Gray conversion and the blur remain, because those are the motion inputs.

### Recommendation

Keep. The motion hot path was already gray. This stops the extra color copy on analysis-sized live frames and stops the illumination filter from converting those same frames to gray again. Roll back this phase if a same-size frame must be a distinct buffer from the submission copy.

## Phase 4 — on-demand transcodes

Recording, live capture and recorded evidence frames are unchanged. This phase covers the FFmpeg processes a user starts: recording exports, timelapses and event clips.

### Current state

With `hardware_acceleration` resolving to `vaapi` or `qsv`, exports and timelapses decoded and filtered (scale, pad, fps) in software and used the GPU only to encode. The VAAPI event clip did the same; only the QSV event clip decoded on the GPU. A timelapse decoded every source frame to keep one per sample interval.

### Change

Each of these now tries an attempt that never leaves the GPU, then the previous command, then software:

| Job | Attempts in order |
| --- | --- |
| Recording export | `vaapi-gpu` or `qsv-gpu`, then `vaapi` or `qsv` (software filters, hardware encode), then `cpu` |
| Timelapse, sparse sampling | `vaapi keyframes` or `qsv keyframes` (software keyframe decode, hardware encode), then `cpu keyframes`, then the dense attempts |
| Timelapse, dense sampling | `vaapi-gpu` or `qsv-gpu`, then `vaapi` or `qsv`, then `cpu` |
| VAAPI event clip | `vaapi` (hardware decode, skipped for 10-bit sources), then `vaapi-encode` (software decode), then `cpu` |

The full-GPU filter chain is `…,format=nv12\|vaapi,hwupload,scale_vaapi` for VAAPI and `…,vpp_qsv` for QSV, with frame dropping and timestamp filters around the scaler. It is used only when:

- every recording in the export span or the entire timelapse carries the same known stream fingerprint, because a hardware scaler has a fixed output size and would stretch a recording the software filters letterbox;
- the source exactly fills the output frame, because there is no hardware pad;
- for QSV, the source is H.264 or HEVC, because the decoder is named explicitly.

A full-GPU result with fewer than about 90% of the expected frames is discarded and the previous command runs.

A timelapse whose sample interval is at least ten keyframe spacings decodes keyframes only (`-skip_frame nokey`). The spacing is the longest gap between the frames FFmpeg's decoder outputs with `-skip_frame nokey` in the first minute of the first recording. Container keyframe flags are not used: they also mark intra-refresh recovery points and non-IDR I-frames that the decoder skips. In that mode one frame is taken per interval bucket.

### Risks

- Hardware support depends on the device, driver and input codec. A failure normally costs one failed FFmpeg start before the previous command runs. A stalled attempt costs its time limit first. The hardware-decode event clip is limited to real time, with a 30 s floor.
- A keyframe timelapse samples the first keyframe in each interval, so samples sit up to one keyframe spacing late: at most a tenth of the interval. Decoding every frame samples exactly on the interval.
- Keyframe spacing is measured on the first minute of the first recording only, and a camera can lengthen it later. A keyframe timelapse with fewer samples than decoding every frame would give is discarded and every frame is decoded instead, at the cost of one extra cheap pass. Samples are counted from FFmpeg's progress report, which excludes the frames it repeats to fill the output; the container frame count is used if the report is unreadable.

### Tests

`tests/test_media_exports.py` covers the attempt order, the aspect and fingerprint rules for the full-GPU chain, a real FFmpeg timelapse where keyframe-only decode produces the same frame count as decoding every frame, and a real intra-refresh source whose short keyframe result is replaced. `tests/test_recording_clip_revision.py` covers the VAAPI event-clip commands, the 10-bit skip and the stalled-attempt fallback.

### Benchmark

`scripts/benchmark_gpu_transcode.py` runs each attempt on a recording and reports wall time, FFmpeg CPU time and output frames.

On v3.1, FFmpeg 8.1.2 produced playable output in all 17 VAAPI, QSV and CPU attempts using a 12-second synthetic H.264 clip (640×360 at 20 fps, keyframes every 0.5 seconds, `--height 180 --interval 5`). Exports and clips each contained 240 frames. Both timelapse modes produced the same output frame count. Run the benchmark with representative recordings on the target hardware to measure performance.
