"""Background job: name Smart Search object crops with the user's classifiers.

Design: docs/engineering/vehicle-classification-design.md. The job runs no image model. It
scores crop vectors Smart Search has already stored, with text prompts encoded
by Smart Search's encoder and probes trained on the operator's tags, and writes
one result per crop and classifier. An object's class is worked out from those
results when an incident is read (event_store/object_classes.py).

* **Wake.** ``SemanticIndex`` calls back with the event ids it wrote or
  deleted. Those events are reconciled (in-place upserts keep their row id),
  then crops past the id cursor are scored and the cursor moves.
* **Catch-up.** Each start walks again from ``REWIND_ROWS`` before the cursor.
  With no cursor yet (first enable) the archive is walked silently.
  Missing vectors are pruned silently one result page per pass, interleaved
  with live work. Restart always requests a new sweep from the beginning.
* **Rescore.** When a classifier's revision, its tags or the generation
  change, its crops are re-walked in batches, resuming after a stop, with new
  crops scored between batches.
* **Publishing.** A result that changes an object's class bumps its incident;
  a live incident (ended within 30 minutes) is published, others silently.
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from .model import (
    AUTO_BACKGROUND_LIMIT,
    AUTO_BACKGROUND_MARGIN,
    OTHER,
    RULE_VERSION,
    ClassifierSpec,
    Probe,
    Sample,
    TextBank,
    build_text_bank,
    decide,
    hint,
    probe_classes,
    spec_from_rows,
    train_probe,
)

LOGGER = logging.getLogger(__name__)

BATCH_ROWS = 500
# Scan at most one semantic scoring block of ids per checkpoint. Sparse
# pages need not commit progress every 500 unrelated vectors. The number
# of blobs read and scored in a walk remains limited by BATCH_ROWS.
SCAN_ROWS = 8_192
REWIND_ROWS = 2_000
IDLE_SECONDS = 30.0
# Tags and classifier edits arrive in bursts, and each settled burst re-walks
# the classifier's crops: retrain once a tagging session has paused for two
# minutes (or at once from the Classifier page's "Train now").
REFRESH_DELAY_SECONDS = 120.0
# A classifier edit (labels, prompts, classes, enable, delete) applies after a
# short settle instead: scoring under a stale or deleted definition must end.
EDIT_REFRESH_DELAY_SECONDS = 5.0
# Polling while scoring cannot run (switched off, Smart Search not loaded):
# nothing wakes the job when that changes.
BLOCKED_POLL_SECONDS = 5.0
# Newest tag samples per class a probe trains on (tags themselves are kept).
MAX_TRAINING_SAMPLES_PER_CLASS = 400
ERROR_LOG_INTERVAL_SECONDS = 300.0
# Newest crops searched for the auto background ("clearly none of these").
BACKGROUND_POOL_ROWS = 4_000
MONOCHROME_WIDTH = 320
MAX_WAKE_EVENTS = 4_096


def _decode(blob: bytes) -> np.ndarray:
    vector = np.frombuffer(blob, dtype=np.float16).astype(np.float32)
    norm = float(np.linalg.norm(vector))
    return vector / norm if norm else vector


def _crop_version(crop: Mapping[str, Any]) -> tuple:
    # An upsert keeps its rowid. Even the timestamp can collide. Compare
    # scoring inputs for this pass without retaining the embedding blobs.
    return (crop["event_id"], crop["observation_id"], crop["created_at"], crop["object_label"],
            crop["image_path"], crop["bbox_json"], hashlib.sha256(crop["embedding_blob"]).digest())


def _min_side(bbox_json: str) -> float:
    try:
        x1, y1, x2, y2 = (float(value) for value in json.loads(bbox_json))
    except (TypeError, ValueError):
        return 0.0
    return min(x2 - x1, y2 - y1)


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:24]


def _training_rows(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    # A tag's crops share a timestamp and are stored in preference order.
    # Stable sorting keeps that order even when only part of the tag fits.
    newest: dict[str, list[Mapping[str, Any]]] = {}
    for row in sorted(rows, key=lambda item: item["created_at"], reverse=True):
        kept = newest.setdefault(str(row["class_key"]), [])
        if len(kept) < MAX_TRAINING_SAMPLES_PER_CLASS:
            kept.append(row)
    return [row for kept in newest.values() for row in kept]


@dataclass
class _Prepared:
    spec: ClassifierSpec
    text: TextBank | None
    probe: Probe | None
    scoring_key: str


class ObjectClassificationService:
    def __init__(
        self,
        *,
        events: Any,
        semantic_index: Any,
        semantic_search: Callable[[], Any],
        enabled: Callable[[], bool],
        storage_dir: Path,
        media_storage: Any = None,
        on_changes: Callable[[list[dict]], None] | None = None,
        read_frame: Callable[[str], np.ndarray | None] | None = None,
        clock: Callable[[], float] = time.time,
        initial_prune_ready: Callable[[], bool] | None = None,
    ) -> None:
        self._initial_prune_ready = initial_prune_ready
        self._initial_prune_started: float | None = None
        self._events = events
        self._index = semantic_index
        self._search = semantic_search
        self._enabled = enabled
        self._storage_dir = Path(storage_dir)
        self._media_storage = media_storage
        self._on_changes = on_changes
        self._read_frame = read_frame or self._read_snapshot
        self._clock = clock
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._wake_lock = threading.Lock()
        self._woken: set[int] = set()
        # At most one waiting range per policy: only failed active wakes
        # own live deletes. A disabled worker may have missed a silent purge.
        self._missed: dict[bool, tuple[int, int]] = {}
        self._recovering: tuple[int, int, bool] | None = None
        self._deferred = threading.Event()
        self._overflow = threading.Event()
        self._refresh_at: float | None = 0.0  # monotonic time a refresh is due
        self._refresh_lock = threading.Lock()
        # Latest time a refresh for every classifier (an edit, the first load,
        # a retry) may wait: later tags never postpone it past this.
        self._refresh_cap: float | None = 0.0
        # Classifier ids whose tags wait for the pending refresh; None: all of
        # them (the first load, due from the start like _refresh_at).
        self._refresh_for: set[int | None] = {None}
        self._generation: tuple[str, str] | None = None
        self._prepared: dict[int, _Prepared] = {}
        self._text_cache: dict[tuple, TextBank] = {}
        self._caught_up = False
        self._prune_cursor: tuple[int, int] | None = None
        self._prune_requested = False
        self._last_error_log = 0.0
        self.state = "stopped"
        self.last_error = ""
        self.scored = 0
        self.changed_objects = 0

    # Lifecycle -----------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            if not self._stop.is_set():
                return
            self._thread.join(30.0)
            if self._thread.is_alive():
                LOGGER.warning("object classification did not stop in time; not starting another")
                return
        self._stop.clear()
        self._caught_up = False
        self._prune_cursor = None
        self._prune_requested = False
        self._generation = None
        self.request_refresh(delay=0.0)
        self._index.add_write_listener(self._on_index_write, crop_upserts_only=True)
        self._thread = threading.Thread(target=self._run, name="object-classes", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 30.0) -> None:
        self._stop.set()
        self._wake.set()
        self._index.remove_write_listener(self._on_index_write)
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                return
        self._thread = None
        self.state = "stopped"

    def request_refresh(self, delay: float = REFRESH_DELAY_SECONDS, classifier_id: int | None = None) -> None:
        """Reload classifiers and tags (after an edit or a tag), debounced.

        ``classifier_id`` names the classifier whose tags changed, so only its
        page counts down to the retrain; None stands for every classifier (an
        edit), and such a refresh is never pushed back by tags that follow.
        """
        with self._refresh_lock:
            due = time.monotonic() + max(0.0, delay)
            if classifier_id is None:
                self._refresh_cap = due if self._refresh_cap is None else min(self._refresh_cap, due)
            if delay > 0 or self._refresh_at is None:
                self._refresh_at = due  # a burst of tags keeps pushing it back
            else:
                self._refresh_at = min(self._refresh_at, due)
            if self._refresh_cap is not None:
                self._refresh_at = min(self._refresh_at, self._refresh_cap)
            self._refresh_for.add(None if classifier_id is None else int(classifier_id))
        self._wake.set()

    @property
    def ready(self) -> bool:
        """Whether scoring can run now: switched on and Smart Search loaded."""
        return bool(self._enabled()) and self.generation is not None

    def _refresh_due(self) -> bool:
        with self._refresh_lock:
            return self._refresh_at is not None and time.monotonic() >= self._refresh_at

    def _on_index_write(self, identity: Any, event_ids: Iterable[int]) -> None:
        event_ids = list(event_ids)
        if event_ids:
            if not self._enabled() or self.state == "waiting_for_smart_search" or (
                    self.state == "idle" and not self._prepared):
                # Coalesce while unavailable. Never turn unrelated semantic
                # indexing into a per-event write backlog while switched off.
                self._remember_missed(event_ids)
                return
            self._requeue(event_ids, identity.vector_key if identity is not None else None)
        else:
            # A whole source went away. Rewind and prune silently, without
            # requesting a rescore of unrelated vectors.
            with self._wake_lock:
                self._overflow.set()
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as exc:  # the loop must survive one bad pass
                self._log_error(f"object classification pass failed: {exc}")
                self.state = "error"
                # Index writes and refresh requests keep setting _wake, and woken
                # events stay queued after a failed pass: only a stop may cut
                # the pause short, or a persistent failure would spin.
                self._stop.wait(IDLE_SECONDS)
                self._wake.clear()
                continue
            if self.state in {"disabled", "waiting_for_smart_search"}:
                # run_once returned before draining woken events or taking a
                # due refresh; both wait until scoring can run.
                self._wake.wait(BLOCKED_POLL_SECONDS)
                self._wake.clear()
                continue
            timeout = IDLE_SECONDS
            if self._prune_requested and self._initial_prune_ready is not None:
                timeout = BLOCKED_POLL_SECONDS
            with self._refresh_lock:
                if self._refresh_at is not None:
                    timeout = max(0.05, min(timeout, self._refresh_at - time.monotonic()))
            if not self._has_woken():
                self._wake.wait(timeout)
            self._wake.clear()

    def _log_error(self, message: str) -> None:
        self.last_error = message
        now = time.monotonic()
        if now - self._last_error_log >= ERROR_LOG_INTERVAL_SECONDS:
            self._last_error_log = now
            LOGGER.warning("%s", message)

    def status(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "generation": list(self._generation) if self._generation else None,
            "classifiers": len(self._prepared),
            "scored": self.scored,
            "changed_objects": self.changed_objects,
            "last_error": self.last_error,
        }

    def training_status(self, classifier_id: int) -> dict[str, Any]:
        """Where one classifier's training stands, for the Classifier page.

        ``training_in``: seconds until tags are reloaded and the probe retrained
        (None when nothing is waiting). ``scoring``: how far the re-walk of past
        crops under the latest training has got, by embedding id (None before
        the classifier is prepared).
        """
        with self._refresh_lock:
            due = self._refresh_at
            waiting = None in self._refresh_for or int(classifier_id) in self._refresh_for
        training_in = None if due is None or not waiting else round(max(0.0, due - time.monotonic()), 1)
        prepared = self._prepared.get(int(classifier_id))
        generation = self._generation
        if prepared is None or generation is None:
            return {"training_in": training_in, "scoring": None}
        state = self._rescore_state(prepared.spec.id)
        current = state.get("key") == prepared.scoring_key
        if current and state.get("done"):
            return {"training_in": training_in, "scoring": {"done": True, "fraction": 1.0}}
        after = int(state.get("after") or 0) if current else 0
        bounds = self._events.semantic_embedding_id_range(generation)
        fraction = 0.0
        if bounds is not None and bounds[1] > bounds[0]:
            fraction = min(1.0, max(0.0, (after - bounds[0]) / (bounds[1] - bounds[0])))
        return {"training_in": training_in, "scoring": {"done": False, "fraction": round(fraction, 4)}}

    @property
    def generation(self) -> tuple[str, str] | None:
        """Generation whose vectors tags are stored under (the loaded encoder's)."""
        search = self._search()
        identity = search.current_identity() if search is not None else None
        if identity is None:
            return None
        return (identity.model_fingerprint, identity.preprocessing_fingerprint)

    # One pass --------------------------------------------------------------

    def run_once(self) -> None:
        if not self._enabled():
            self.state = "disabled"
            if self._has_woken():
                # Retain rewrites and deletes outside the rewind while off.
                self._caught_up = False
            return
        generation = self.generation
        if generation is None:
            self.state = "waiting_for_smart_search"
            return
        if generation != self._generation:
            self._generation = generation
            self._deferred.set()  # pick up overflow from an earlier worker
            self._caught_up = False
            self.request_refresh(delay=0.0)
        with self._refresh_lock:
            refresh_due = self._refresh_at is not None and time.monotonic() >= self._refresh_at
            if refresh_due:
                self._refresh_at = None
                self._refresh_cap = None
                self._refresh_for.clear()
        if refresh_due:
            self.state = "preparing"
            try:
                self._prepare(generation)
            except Exception:
                # Encoding prompts can fail while Smart Search reloads: try again.
                self.request_refresh(delay=IDLE_SECONDS)
                raise
            if self._stop.is_set():
                return
        if not self._prepared:
            self.state = "idle"
            if woken := self._drain_woken():
                self._remember_missed(woken)
                self._caught_up = False
            return
        was_idle = self.state == "idle" and self._caught_up and not refresh_due
        self.state = "scoring"
        if not self._caught_up:
            # A missed wake or a source purge may affect rows already
            # visited. Coalesce a follow-up without starving the current tail.
            self._prune_requested = True
        page = None
        continuation_only = False
        prune = self._prune_requested or self._prune_cursor is not None
        if prune and self._initial_prune_ready is not None:
            # Keep the request pending without self-waking. New events and
            # deletes are still reconciled on this pass.
            prune = self._initial_prune_ready()
            if prune:
                self._initial_prune_ready = None
                self._initial_prune_started = time.monotonic()
        if prune:
            if not self._keep_walking(generation):
                return
            # Discover before draining wakes, but leave results in place until
            # live deletes have published their changes. A later delete cannot
            # put a previously healthy result in this page's orphan list.
            page = self._events.orphaned_object_crop_page(self._prune_cursor, limit=BATCH_ROWS)
            if not self._keep_walking(generation):
                return
            if page[0] and self._index.crop_delete_pending():
                # A committed removal may still be waiting to queue its event.
                # Retry this page on the wake (or idle poll), without blocking
                # other live work or waiting for a cache lock.
                page = None
            else:
                # A continuation alone need not re-read rescore state and the
                # embedding tail on every page. Always check them on the last.
                continuation_only = (was_idle and page[1] is not None
                                     and not self._has_woken() and not self._overflow.is_set())
        if not self._caught_up:
            if not self._catch_up(generation):
                return
            self._caught_up = True
        if not continuation_only:
            if not self._rescore_pending(generation):
                return  # stopped, switched off, a retrain due, or a catch-up needed: it resumes after
            self._live_work(generation)
        if page is not None and page[0] and self._has_woken(recovery_only=True):
            # A later recovery page may own this deletion's live notification.
            # Ordinary writes after the drain cannot add an orphan to this page.
            page = None
        if page is not None and not self._finish_prune_page(generation, *page):
            return
        self.state = "idle"

    def _catch_up(self, generation: tuple[str, str]) -> bool:
        cursor, eligible, archive = self._events.object_classifier_progress(generation)
        if cursor is None:
            # First enable also rescores every classifier. Keep its original
            # silent boundary across a stop, even before the first crop.
            for item in self._prepared.values():
                self._save_rescore_state(item.spec.id, item.scoring_key, 0, True)
            bounds = self._events.semantic_embedding_id_range(generation)
            archive = bounds[1] if bounds else 0
            if archive:
                self._events.set_object_classifier_cursor(generation, 0, archive=archive)
            return self._tail_walk(generation, 0, silent_until=archive)

        # A formerly ineligible row in the suffix may have been rewritten
        # while the listener was down. Replay through the frozen end in pages.
        return self._tail_walk(generation, max(0, eligible - REWIND_ROWS), current=cursor,
                               eligible=eligible, silent_until=archive)

    def _remember_missed(self, event_ids: Sequence[int], *, live_deletes: bool = False) -> None:
        # Both a disabled worker and unavailable spill storage need to
        # reconcile existing results, not just newly eligible vectors.
        first, last = min(event_ids), max(event_ids)
        with self._wake_lock:
            prior = self._missed.get(live_deletes)
            if prior is not None:
                first, last = min(first, prior[0]), max(last, prior[1])
            self._missed[live_deletes] = (first, last)

    def _live_work(self, generation: tuple[str, str]) -> None:
        """Woken events and new crops: the work that may publish."""
        cursor, eligible, archive = self._events.object_classifier_progress(generation)
        cursor = cursor or 0
        # Freeze one range so a new wake behind its cursor cannot reset
        # progress or be lost. Advance only after successful reconciliation.
        with self._wake_lock:
            if self._recovering is None and self._missed:
                live_deletes = True in self._missed
                self._recovering = (*self._missed.pop(live_deletes), live_deletes)
                if not live_deletes:
                    self._prune_requested = True
                    self._wake.set()
        recovery = []
        next_range = None
        live_deletes = False
        if self._recovering is not None:
            first, end, live_deletes = self._recovering
            recovery = self._events.object_classifier_recovery_page(first, end, limit=BATCH_ROWS)
            if len(recovery) == BATCH_ROWS and recovery[-1] < end:
                next_range = (recovery[-1] + 1, end, live_deletes)
        deferred = []
        if self._deferred.is_set():
            # Clear before reading so another commit during the read or
            # reconciliation cannot lose its signal.
            self._deferred.clear()
            try:
                deferred = self._events.object_classifier_wake_page(generation, limit=BATCH_ROWS)
            except Exception:
                self._deferred.set()
                raise
            if len(deferred) == BATCH_ROWS:
                self._deferred.set()
        woken = self._drain_woken()
        seen = {}
        if woken or deferred or recovery:
            complete = False
            try:
                exact = set(woken) | {event_id for event_id, _, _ in deferred}
                paused = set() if live_deletes else set(recovery) - exact
                seen = self._reconcile_events(generation, sorted(exact | set(recovery)), cursor, paused)
                if seen is None:
                    return
                if deferred:
                    self._events.acknowledge_object_classifier_wakes(deferred)
                complete = True
            finally:
                if not complete:
                    if deferred:
                        self._deferred.set()
                    self._requeue(woken, generation)
        self._recovering = next_range
        self._tail_walk(generation, cursor, eligible=eligible, silent_until=archive, seen=seen)

    def _requeue(self, event_ids: Iterable[int], generation: tuple[str, str] | None) -> None:
        excess = []
        with self._wake_lock:
            for event_id in event_ids:
                event_id = int(event_id)
                if event_id in self._woken:
                    continue
                if len(self._woken) >= MAX_WAKE_EVENTS:
                    excess.append(event_id)
                else:
                    self._woken.add(event_id)
        if not excess:
            return
        # A generation rescore cannot recover deleted or relabelled crops.
        # Preserve exact event ownership outside the wake lock, and only on
        # real overflow. A failure must not silently look like an empty queue.
        try:
            try:
                self._events.defer_object_classifier_wakes(generation, excess)
            except sqlite3.OperationalError:
                self._events.defer_object_classifier_wakes(generation, excess)
        except Exception as exc:
            self._remember_missed(excess, live_deletes=True)
            self._log_error(f"could not persist object classifier overflow: {exc}")
            raise
        finally:
            self._deferred.set()
            self._wake.set()

    def _has_woken(self, *, recovery_only: bool = False) -> bool:
        with self._wake_lock:
            if self._woken and not recovery_only:
                return True
            return bool(self._prepared) and (
                self._deferred.is_set() or bool(self._missed) or self._recovering is not None)

    def _keep_walking(self, generation: tuple[str, str]) -> bool:
        """Whether a walk may take its next batch: not stopped, still switched
        on, and Smart Search still on the generation it walks."""
        return not self._stop.is_set() and bool(self._enabled()) and self.generation == generation

    def _drain_woken(self) -> list[int]:
        with self._wake_lock:
            events, self._woken = self._woken, set()
            if self._overflow.is_set():
                self._overflow.clear()
                self._caught_up = False
                self._wake.set()
        return sorted(events)

    # Preparation -----------------------------------------------------------

    def _prepare(self, generation: tuple[str, str]) -> None:
        prepared: dict[int, _Prepared] = {}
        for classifier, classes in self._events.object_classifier_rows(include_disabled=False):
            spec = spec_from_rows(classifier, classes)
            if not spec.classes:
                continue
            text = self._text_bank(spec, generation)
            samples = self._events.object_classifier_samples(spec.id, generation)
            selected = _training_rows(samples)
            inputs = [generation, spec.revision, [
                (row["class_key"], row["observation_id"], row["created_at"]) for row in samples]]
            # Invalidate old capped probes without rescoring uncapped classifiers.
            if len(selected) < len(samples):
                inputs.append([row["observation_id"] for row in selected])
            training_key = _digest(inputs)
            probe = self._probe(spec, generation, text, selected, training_key,
                                tagged={str(row["observation_id"]) for row in samples})
            scoring_key = _digest([generation, spec.revision, training_key, probe is not None, RULE_VERSION])
            prepared[spec.id] = _Prepared(spec, text, probe, scoring_key)
        self._prepared = prepared

    def _text_bank(self, spec: ClassifierSpec, generation: tuple[str, str]) -> TextBank | None:
        prompts = tuple((item.key, item.prompts) for item in spec.classes if item.prompts)
        if not prompts:
            return None
        key = (generation, prompts, spec.other_prompts)
        bank = self._text_cache.get(key)
        if bank is None:
            search = self._search()

            def encode(texts: Sequence[str]) -> np.ndarray:
                identity, vectors = search.encode_text_vectors(texts)
                if (identity.model_fingerprint, identity.preprocessing_fingerprint) != generation:
                    raise RuntimeError("Smart Search changed model while prompts were encoded")
                return vectors

            bank = build_text_bank(spec, encode)
            if len(self._text_cache) > 64:
                self._text_cache.clear()
            self._text_cache[key] = bank
        return bank

    def _probe(
        self, spec: ClassifierSpec, generation: tuple[str, str], text: TextBank | None,
        rows: Sequence[Mapping[str, Any]], training_key: str, *, tagged: set[str],
    ) -> Probe | None:
        stored = self._events.object_classifier_probe(spec.id, generation)
        if stored is not None:
            meta = json.loads(stored["classes_json"])
            if meta.get("training_key") == training_key:
                return Probe.from_blob(stored["weights_blob"], stored["classes_json"]) if stored["weights_blob"] else None
        samples = [Sample(str(row["class_key"]), _decode(row["embedding_blob"]), float(row["captured_epoch"]))
                   for row in rows]
        classes = probe_classes(spec, samples)
        probe = None
        if classes:
            background = None
            if spec.background == "auto" and text is not None and text.usable:
                background = self._background(spec, generation, text, tagged)
            probe = train_probe(classes, samples, background)
        # A probe trained once per set of tags: the background pool keeps
        # moving, and a retrain per pass would rescore the archive each time.
        if probe is None:
            meta = json.dumps({"classes": [], "dimensions": 0, "training_key": training_key})
            self._events.save_object_classifier_probe(spec.id, generation, spec.revision, b"", meta)
        else:
            blob, meta = probe.to_blob()
            meta = json.dumps({**json.loads(meta), "training_key": training_key})
            self._events.save_object_classifier_probe(spec.id, generation, spec.revision, blob, meta)
        return probe

    def _background(
        self, spec: ClassifierSpec, generation: tuple[str, str], text: TextBank, tagged: set[str],
    ) -> np.ndarray | None:
        pool = [row for row in self._events.recent_object_crop_vectors(generation, spec.labels, BACKGROUND_POOL_ROWS)
                if str(row["observation_id"]) not in tagged and _min_side(row["bbox_json"]) >= spec.min_side]
        if not pool:
            return None
        vectors = np.stack([_decode(row["embedding_blob"]) for row in pool])
        _best, margins = text.margins(vectors)
        chosen = vectors[margins < AUTO_BACKGROUND_MARGIN][:AUTO_BACKGROUND_LIMIT]
        return chosen if len(chosen) else None

    # Scoring ---------------------------------------------------------------

    def _score(
        self, generation: tuple[str, str], crops: Sequence[Mapping[str, Any]], prepared: Sequence[_Prepared],
    ) -> list[dict]:
        """One result row per (crop, applicable classifier)."""
        if not crops or not prepared:
            return []
        vectors = np.stack([_decode(row["embedding_blob"]) for row in crops])
        monochrome: dict[str, bool] = {}
        rows: list[dict] = []
        for item in prepared:
            spec = item.spec
            positions = [i for i, crop in enumerate(crops) if spec.applies_to(crop["object_label"])]
            if not positions:
                continue
            decisions = decide(spec, vectors[positions], item.text, item.probe, generation=generation)
            for position, decision in zip(positions, decisions):
                crop = crops[position]
                key = decision.class_key
                hint_class, hint_score = hint(spec, decision)
                # Ineligible crops are neither named nor offered for review.
                if (key or hint_class) and (
                        _min_side(crop["bbox_json"]) < spec.min_side
                        # infrared: unmeasured, and colour is the evidence
                        or self._is_monochrome(str(crop["image_path"]), monochrome)):
                    key, hint_class, hint_score = OTHER, OTHER, 0.0
                rows.append({
                    "observation_id": str(crop["observation_id"]), "classifier_id": spec.id, "class_key": key,
                    "embedding_created_at": str(crop["created_at"]),
                    "model_fingerprint": generation[0], "preprocessing_fingerprint": generation[1],
                    "classifier_revision": spec.revision,
                    # The store drops a result on a crop whose label the classifier
                    # no longer covers (an edit since this spec was loaded).
                    "object_label": str(crop["object_label"] or ""),
                    "hint_class": hint_class, "hint_score": round(hint_score, 4),
                })
        self.scored += len(rows)
        return rows

    def _is_monochrome(self, image_path: str, cache: dict[str, bool]) -> bool:
        if image_path not in cache:
            from ..scene_activity_evidence import frame_is_monochrome

            frame = self._read_frame(image_path) if image_path else None
            if frame is not None and frame.ndim >= 2 and frame.shape[1] > MONOCHROME_WIDTH:
                import cv2

                height = max(1, round(frame.shape[0] * MONOCHROME_WIDTH / frame.shape[1]))
                frame = cv2.resize(frame, (MONOCHROME_WIDTH, height), interpolation=cv2.INTER_AREA)
            # A missing snapshot skips the check (design note, eligibility).
            cache[image_path] = frame is not None and frame_is_monochrome(frame)
        return cache[image_path]

    def _read_snapshot(self, image_path: str) -> np.ndarray | None:
        import cv2

        from ..incident_utils import event_snapshot_path

        try:
            path = event_snapshot_path(self._storage_dir, {"snapshot_path": image_path}, self._media_storage)
            return cv2.imread(str(path))
        except (OSError, cv2.error):
            # Missing, unreadable, or on a media volume that dropped out (ESTALE,
            # EIO, ENOTCONN): the check is skipped, as for a missing snapshot.
            # Raising would fail every pass on the same crop.
            return None

    def _write(
        self, rows: Sequence[Mapping[str, Any]], removed: Sequence[tuple[str, int]], *,
        silent: bool, existing: Mapping[tuple[str, int], dict] | None = None,
    ) -> None:
        if existing is None:
            existing = self._events.object_crop_results(
                sorted({str(row["observation_id"]) for row in rows}),
                classifier_ids={int(row["classifier_id"]) for row in rows})
        changed = [
            row for row in rows
            if (current := existing.get((row["observation_id"], int(row["classifier_id"])))) is None
            or current["class_key"] != row["class_key"]
            or current["embedding_created_at"] != row["embedding_created_at"]
            or current["model_fingerprint"] != row["model_fingerprint"]
            or current["preprocessing_fingerprint"] != row["preprocessing_fingerprint"]
            or current["hint_class"] != row.get("hint_class", OTHER)
            or abs(float(current["hint_score"]) - float(row.get("hint_score", 0.0))) > 1e-4
        ]
        if not changed and not removed:
            return
        changes = self._events.write_object_crop_results(changed, removed=removed, now_epoch=self._clock(), silent=silent)
        self.changed_objects += len(changes)
        live = [item for item in changes if item["live"]]
        if live and self._on_changes is not None:
            try:
                self._on_changes(self._publications(live))
            except Exception as exc:
                self._log_error(f"object class publication failed: {exc}")

    def _publications(self, changes: Sequence[Mapping[str, Any]]) -> list[dict]:
        """events/object_class payloads: one per classifier whose class changed."""
        names = {item.spec.key: item.spec for item in self._prepared.values()}
        published_at = datetime.now(timezone.utc).isoformat()
        result = []
        for change in changes:
            before, after = change["before"], change["after"]
            for classifier_key in sorted(set(before) | set(after)):
                old, new = before.get(classifier_key), after.get(classifier_key)
                if old == new:
                    continue
                action, (class_key, status) = ("assigned", new) if new else ("cleared", old)
                spec = names.get(classifier_key)
                labels = {item.key: item.label for item in spec.classes} if spec else {}
                result.append({
                    "type": "object_class_update", "action": action, "active": action == "assigned",
                    "classifier": classifier_key, "classifier_name": spec.name if spec else classifier_key,
                    "class": class_key, "label": labels.get(class_key, class_key),
                    "noun": spec.noun if spec else "", "status": status,
                    "incident_id": change["incident_id"], "object_id": change["object_id"],
                    "event_id": int(change["event_id"]), "camera_id": change["camera_id"],
                    "published_at": published_at,
                })
        return result

    # Walks -----------------------------------------------------------------

    def _labels(self, prepared: Iterable[_Prepared]) -> set[str]:
        return {label.lower() for item in prepared for label in item.spec.labels}

    def _tail_walk(
        self, generation: tuple[str, str], after_id: int, *, current: int | None = None, eligible: int = 0,
        silent_until: int | None = None, seen: Mapping[int, tuple] | None = None,
    ) -> bool:
        """Score crops past ``after_id`` and move the cursor; False if it had to stop.

        With ``silent_until``, a silent walk publishes the crops past that id.
        """
        prepared = list(self._prepared.values())
        labels = self._labels(prepared)
        # The worker owns this cursor. A restart may rewind the read position,
        # but never the durable position.
        current = after_id if current is None else current
        end = None
        while self._keep_walking(generation):
            crops, last, end = self._events.object_classifier_crop_page(
                generation, labels, after_id=after_id, limit=BATCH_ROWS, scan_rows=SCAN_ROWS, through_id=end)
            if last == after_id:
                return True
            after_id = last
            newest = max(eligible, int(crops[-1]["id"])) if crops else eligible
            if seen:
                crops = [crop for crop in crops if crop["id"] not in seen or seen[crop["id"]] != _crop_version(crop)]
            if crops:
                rows = self._score(generation, crops, prepared)
                if silent_until is not None:
                    late = {str(crop["observation_id"]) for crop in crops if int(crop["id"]) > silent_until}
                    self._write([row for row in rows if row["observation_id"] not in late], (), silent=True)
                    self._write([row for row in rows if row["observation_id"] in late], (), silent=False)
                else:
                    self._write(rows, (), silent=False)
            if after_id > current or newest > eligible:
                current, eligible = max(current, after_id), newest
                archive = silent_until if silent_until is not None and current < silent_until else None
                self._events.set_object_classifier_cursor(generation, current, eligible=eligible, archive=archive)
            if after_id >= end:
                return True
        return False

    def _reconcile_events(
        self, generation: tuple[str, str], event_ids: Sequence[int], cursor: int, paused: set[int],
    ) -> dict[int, tuple] | None:
        prepared = list(self._prepared.values())
        labels = self._labels(prepared)
        rows: list[dict] = []
        seen: dict[int, tuple] = {}
        for start in range(0, len(event_ids), BATCH_ROWS):
            if not self._keep_walking(generation):
                return None
            crops = self._events.object_classifier_crops(
                generation, labels, event_ids=event_ids[start:start + BATCH_ROWS])
            for offset in range(0, len(crops), BATCH_ROWS):
                if not self._keep_walking(generation):
                    return None
                rows.extend(self._score(generation, crops[offset:offset + BATCH_ROWS], prepared))
            seen.update((crop["id"], _crop_version(crop)) for crop in crops if crop["id"] > cursor)
        if not self._keep_walking(generation):
            return None
        # Keep a single before/after comparison and notification for objects
        # spanning several events. Reuse the results already read for deletes.
        prior = self._events.object_crop_results_for_events([eid for eid in event_ids if eid not in paused])
        if paused:
            # A missing vector during a pause can be an unrelated purge.
            # Leave it to the silent sweep. The writer checks the backing
            # generation and label of each remaining score before removal.
            prior.extend(self._events.object_crop_results_for_events(sorted(paused), require_vector=True))
        existing = {(str(row["observation_id"]), int(row["classifier_id"])): row for row in prior}
        scored = {(row["observation_id"], int(row["classifier_id"])) for row in rows}
        removed = [key for key in existing if key not in scored]
        self._write(rows, removed, silent=False, existing=existing)
        return seen

    def _rescore_pending(self, generation: tuple[str, str]) -> bool:
        """Re-walk the classifiers whose scoring changed; False if stopped."""
        pending: dict[int, int] = {}
        for item in self._prepared.values():
            state = self._rescore_state(item.spec.id)
            if state.get("key") != item.scoring_key:
                pending[item.spec.id] = 0
            elif not state.get("done"):
                pending[item.spec.id] = int(state.get("after") or 0)
        end = None
        while pending and self._keep_walking(generation):
            if self._refresh_due():
                # A retrain is due: the walk under the old training would only be
                # redone, so yield; it resumes (or restarts under the new key) after.
                return False
            start = min(pending.values())
            batch = [self._prepared[cid] for cid, after in pending.items() if after <= start]
            crops, last, end = self._events.object_classifier_crop_page(
                generation, self._labels(batch), after_id=start, limit=BATCH_ROWS, scan_rows=SCAN_ROWS, through_id=end)
            if crops:
                # The live rule decides: a recent incident whose class changes
                # is published, and the archive changes silently.
                self._write(self._score(generation, crops, batch), [], silent=False)
            done = last >= end
            for item in batch:
                self._save_rescore_state(item.spec.id, item.scoring_key, last, done)
                if done:
                    pending.pop(item.spec.id)
                else:
                    pending[item.spec.id] = last
            if pending and self._caught_up:
                # A long re-walk must not hold up new crops.
                self._live_work(generation)
                if not self._caught_up:
                    # Woken events overflowed: catch up (rewind and prune) before
                    # the next batch, then resume; skipping live work instead would
                    # leave new crops unscored for the rest of the re-walk.
                    self._wake.set()
                    return False
        return not pending

    def _rescore_state(self, classifier_id: int) -> dict:
        raw = self._events.object_classifier_meta(f"rescore:{classifier_id}")
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            return {}

    def _save_rescore_state(self, classifier_id: int, key: str, after: int, done: bool) -> None:
        self._events.set_object_classifier_meta(
            f"rescore:{classifier_id}", json.dumps({"key": key, "after": after, "done": done}))

    def _finish_prune_page(
        self, generation: tuple[str, str], orphans: list[tuple[str, int]], more: tuple[int, int] | None,
    ) -> bool:
        """Apply this page after live reconciliation. Advance only on success."""
        if not self._keep_walking(generation):
            return False
        if orphans:
            self._events.write_object_crop_results(
                [], removed=orphans, now_epoch=self._clock(), silent=True, only_if_orphaned=True)
        if self._prune_cursor is None:
            self._prune_requested = False
        self._prune_cursor = more
        if more is None and self._initial_prune_started is not None:
            LOGGER.info("Initial crop sweep finished in %.3fs", time.monotonic() - self._initial_prune_started)
            self._initial_prune_started = None
        if more is not None or self._prune_requested:
            # The next pass should not wait for an unrelated write or idle
            # timeout. Live scoring still runs between pages.
            self._wake.set()
        return self._keep_walking(generation)

    # Tagging ---------------------------------------------------------------

    def crop_jpeg(self, image_path: str, bbox_json: str) -> bytes | None:
        """JPEG of a tagged crop for the management page; None if unavailable."""
        import cv2

        frame = self._read_frame(image_path) if image_path else None
        if frame is None:
            return None
        try:
            x1, y1, x2, y2 = (int(round(float(value))) for value in json.loads(bbox_json))
        except (TypeError, ValueError):
            return None
        height, width = frame.shape[:2]
        x1, x2 = max(0, x1), min(width, x2)
        y1, y2 = max(0, y1), min(height, y2)
        if x2 - x1 < 2 or y2 - y1 < 2:
            return None
        ok, encoded = cv2.imencode(".jpg", frame[y1:y2, x1:x2], [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        return encoded.tobytes() if ok else None
