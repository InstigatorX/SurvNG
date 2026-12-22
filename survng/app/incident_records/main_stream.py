"""Where the new design's main-recording reads will live. None exist yet.

Standing rule (the owner's, for every current and future part of the new
design): anything that reads the main recording while an incident can still
be going (the planned sharp close-up, a main-stream re-check of small, faint
or one-frame subjects, AI pictures, Keep previews) must:

- read open fragmented segments, and never wait for a segment to close or
  be indexed, when the camera records fragmented (``camera.recording_fragmented``);
- reuse today's open-segment path, not a new reader:
  ``recorder.reads_open_segments(camera_id)`` and ``recorder.open_recording``,
  and the readiness rule in ``motion_pipeline/object_detection.py``
  (``RECORDED_OPEN_SEGMENT_READY_SECONDS`` 1.5 s, the retry and tail constants,
  ``_predicted_index_epoch``);
- on a camera that does not record fragmented, mark such a read as waiting
  for the segment (a visible flag on the part and a ledger count), never
  delay it silently.

Today the shadow run and the incident records read no main recording: looks
and the look-back ring use ``capture.latest("live")``, and pictures are the
frames those looks judged. The shadow run's daily report and snapshot show
per camera whether it records the main stream fragmented and its sub-stream,
so it is visible which cameras the fast main-stream steps will work on.
"""

__all__: list[str] = []
