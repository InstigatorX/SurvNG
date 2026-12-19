"""Shadow run of the clean-slate incident design (step 1).

Runs the new rules beside today's system and records what they would have
produced. It changes nothing today's system does or shows, writes only to its
own SQLite file, sends nothing, calls no AI provider and decodes no video.

Layout (rule code is pure and replayable; only ``runtime`` touches upstream):

- ``settings``  every threshold, in one place
- ``model``     looks, detections and the facts the rules emit
- ``geometry``  box overlap helpers
- ``spots``     per-camera memory of what sits where (geometry and clock only)
- ``rules``     presence, stretch open/extend/close, Movement, facts
- ``grouping``  stretches into incidents by change anchors
- ``sounds``    would-be sounds (recorded, never sent)
- ``engine``    one camera-independent driver over the pieces above
- ``schedule``  the look plan per trigger and per open stretch
- ``store``     the shadow SQLite file and the per-stage ledger
- ``report``    the daily side-by-side report
- ``runtime``   the thin adapter to cameras, triggers and the detector
- ``replay``    re-run recorded looks offline with other thresholds
"""
