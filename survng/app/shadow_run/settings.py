"""Every shadow-run threshold in one place.

All numbers are PROPOSED unless the comment says "measured". The shadow week
exists to tune them. Each daily report records the values in force, so a
report can always be read against the rules that produced it.

Times are seconds. Confidences are detector scores in 0..1. Boxes are
normalised to the analysed frame (0..1), so a threshold means the same on a
640 px ring frame and on a full sub-stream frame.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields, replace
from typing import Any


@dataclass(frozen=True)
class ShadowSettings:
    # --- Look schedule (one trigger on a camera with no open stretch) -------
    # Ring frames before the trigger (taken from the 2 fps / 640 px ring).
    ring_offsets_s: tuple[float, ...] = (-2.0, -1.0)
    # Live frames after the trigger.
    live_offsets_s: tuple[float, ...] = (0.0, 0.5, 1.0, 3.0, 5.0, 8.0)
    # Offsets a later trigger adds while a window is already running.
    extend_offsets_s: tuple[float, ...] = (3.0, 5.0, 8.0)
    # Outside an open stretch a chattering camera gets at most one extra look
    # per this many seconds.
    chatter_spacing_s: float = 2.0
    # A ring frame further than this from the planned time is not used.
    ring_max_delta_s: float = 0.6
    # The shadow run keeps its own small ring of live frames for the looks
    # before a trigger: this many per second, for this many seconds, at most
    # ring_width px wide. (SurvNG's own live history is no longer kept.)
    ring_fps: float = 2.0
    ring_seconds: float = 4.0
    ring_width: int = 640
    # Extra pass on a crop of the motion box when a look found no kind.
    crop_repeat_max: int = 4
    crop_margin: float = 0.15
    # A motion analysis result older than this is not "the latest" for a look.
    motion_max_age_s: float = 1.5

    # --- Background sweep -----------------------------------------------------
    # The shadow run's own equivalent of today's scene discovery: per camera,
    # one live look at most every sweep_interval_s while the camera's motion
    # runtime reports change since the last sweep, otherwise every
    # sweep_heartbeat_s. Defaults mirror detector.scene_discovery_interval_seconds
    # and scene_discovery_heartbeat_seconds, kept separate so they can be tuned
    # here without touching today's system.
    sweep_enabled: bool = True
    sweep_interval_s: float = 10.0
    sweep_heartbeat_s: float = 120.0
    # A sweep look runs the crop pass under the same rules as any live look.
    sweep_crop_pass: bool = True
    # Extra looks around a sweep, to catch brief visits (replay experiments;
    # empty, the default, changes nothing). Negative offsets are recorded
    # frames before the sweep, looked at first; positive ones are looked at
    # after a sweep that found nothing. E.g. (-2, -1, 1, 2, 4).
    sweep_followups_s: tuple[float, ...] = ()

    # --- Admission and cost --------------------------------------------------
    # A look not admitted to the detector within this time is shed.
    admission_budget_s: float = 3.0
    # A look whose frame is older than this when its result arrives is late.
    late_after_s: float = 3.0
    # Measured: about 28 ms per detector pass on the reference GPU.
    gpu_pass_ms_measured: float = 28.0
    # CPU fallback limits.
    cpu_window_max_passes: int = 5
    cpu_watch_interval_s: float = 4.0

    # --- Kinds and presence --------------------------------------------------
    person_labels: tuple[str, ...] = ("person",)
    vehicle_labels: tuple[str, ...] = ("car", "truck", "bus")
    animal_labels: tuple[str, ...] = (
        "dog", "cat", "bird", "horse", "sheep", "cow", "bear", "deer", "fox", "animal",
    )
    merge_iou: float = 0.8
    floor_confidence: float = 0.25
    strong_confidence: float = 0.45
    presence_pair_window_s: float = 10.0

    # --- Stretch -------------------------------------------------------------
    open_window_looks: int = 5
    # "Consecutive looks" only within this span: looks hours apart never pair.
    open_window_max_s: float = 20.0
    # A window's verdict waits this long after its last planned look, so a
    # look still within its admission budget is not missed.
    window_grace_s: float = 4.5
    open_strong_min_looks: int = 2
    open_strong_min_gap_s: float = 0.4
    open_weak_min_looks: int = 3
    open_touch_min_looks: int = 4
    open_touch_min_span_s: float = 5.0
    watch_fast_interval_s: float = 1.0
    watch_fast_for_s: float = 20.0
    watch_slow_interval_s: float = 2.0
    close_quiet_s: float = 30.0
    # Activity, not presence: a kind opens a stretch only if its boxes moved
    # at least movement_min_heights (centre shift in box heights, the larger
    # of the two) among the looks that qualify it; it joins an open stretch,
    # or keeps it from going quiet, only if it moved within
    # movement_recent_s. A kind that stops moving stays in the facts but its
    # looks count as quiet. The doorbell opens regardless.
    movement_min_heights: float = 0.25
    movement_recent_s: float = 30.0
    # Boxes whose heights differ by more than this are different subjects,
    # never one subject moving.
    movement_size_ratio_max: float = 2.0
    # The same limit for the opening rules only (_moved_among): a subject
    # whose box changes size quickly as it crosses the view (a car leaving
    # through the gate) still shows it moved. Joining and extending keep
    # movement_size_ratio_max, so people who barely move are not counted as
    # moving for long. Set it to movement_size_ratio_max to turn this off.
    movement_open_size_ratio_max: float = 3.0
    # A change of box height by at least this share of the larger height is
    # movement too (walking toward or away from the camera), exactly like a
    # centre shift of movement_min_heights.
    movement_min_size_change: float = 0.30
    # A clearly seen, large person opens on the two-strong rule without the
    # movement requirement (opening only; joining and extending still need
    # movement): each of those looks has a person box at least this
    # confident and at least this tall (fraction of the frame), at a place
    # that first appeared in the current look window (not a spot that
    # existed before it, so a seated person seen sweep after sweep does not
    # reopen).
    # A detection found only by the crop (zoomed) pass counts only if a
    # normal full-frame pass saw the same kind on the camera at
    # strong_confidence or more within this long (or on the same look);
    # otherwise the engine ignores it entirely. 0 turns the rule off.
    crop_backup_s: float = 10.0
    clear_person_confidence: float = 0.90
    clear_person_min_height: float = 0.20
    stretch_max_s: float = 600.0
    follow_on_max_s: float = 1800.0
    # Looked-time credit: one counted look covers at most this much time.
    looked_credit_cap_s: float = 4.0

    # --- Movement ------------------------------------------------------------
    movement_min_motion_looks: int = 2
    movement_watch_s: float = 60.0
    movement_rows_per_camera_hour: int = 6

    # --- Incident (grouping) -------------------------------------------------
    join_after_open_s: float = 30.0
    join_after_ceased_s: float = 60.0
    # A camera's new part rejoins its previous incident when it opens within
    # this long of that part's last presence look (a subject out of view
    # briefly); 0 turns it off.
    same_camera_rejoin_s: float = 60.0
    incident_join_age_s: float = 600.0
    incident_max_stretches: int = 8

    # --- Spots ---------------------------------------------------------------
    spots_max: int = 16
    spots_provisional_max: int = 4
    spot_match_iou: float = 0.5
    spot_match_containment: float = 0.8
    spot_match_area_ratio: float = 0.5
    spot_loose_iou: float = 0.3
    spot_loose_containment: float = 0.6
    light_switch_loose_s: float = 10.0
    vehicle_standing_after_s: float = 300.0
    provisional_drop_unmatched_s: float = 60.0
    standing_forget_unseen_s: float = 7200.0
    person_staying_after_s: float = 1800.0
    # A person or animal box that stays in one place and has never reached
    # strong_confidence becomes "staying" (scenery) after this much looked
    # time, e.g. a bush or fence that the detector reads as a faint person.
    weak_staying_after_s: float = 120.0
    animal_staying_after_s: float = 300.0
    staying_forget_unseen_s: float = 300.0
    departure_unseen_s: float = 30.0
    # A new vehicle at a just-departed place within this time is reported
    # as "reappeared" (a measure of false departures).
    reappear_window_s: float = 300.0
    # A box touches a spot when IoU with it is above this.
    touch_iou: float = 0.05

    # --- Would-be sounds -----------------------------------------------------
    sound_absent_s: float = 300.0
    staying_present_for_s: float = 30.0
    doorbell_copy_s: float = 2.0
    doorbell_cooldown_s: float = 30.0
    doorbell_max_presses: int = 5
    doorbell_rate_window_s: float = 300.0
    sound_spacing_s: float = 10.0

    # --- Could-not-look gaps -------------------------------------------------
    gap_stale_after_s: float = 10.0
    detector_busy_after_s: float = 10.0

    # --- Would-be AI calls ---------------------------------------------------
    follow_on_describe_every_s: float = 7200.0

    # --- Recall comparison ---------------------------------------------------
    recall_slack_s: float = 10.0
    # Optional audit: re-check 1 in N rejected look windows.
    audit_one_in: int = 20

    # --- Pictures (the design's picture rule, a step early) -------------------
    pictures_enabled: bool = True
    picture_long_edge: int = 1280
    picture_jpeg_quality: int = 82
    picture_middle_windows_s: tuple[float, ...] = (10.0, 60.0)
    picture_spare_window_s: float = 240.0
    picture_reserve_s: float = 3.0
    picture_last_window_s: float = 5.0
    # The rolling Last picture is rewritten at most this often (and at close).
    picture_last_every_s: float = 2.0
    movement_picture_middle_s: float = 30.0
    # Score = confidence x min(box area, cap) x sharpness (0..1).
    picture_area_cap: float = 0.1
    # Laplacian variance of a box crop at which sharpness reaches 1.0.
    sharpness_ref: float = 200.0
    picture_keep_days: int = 21
    picture_max_bytes: int = 3_000_000_000
    # Frames kept in memory for a Before/After pick: the last this many
    # seconds of looks, and never more than this many looks per camera.
    picture_frame_memory_s: float = 25.0
    picture_frame_memory: int = 30

    # --- Comparison page pairing ---------------------------------------------
    # Today's incident and a shadow incident pair when one of their cameras
    # agrees and the windows overlap (with this slack).
    pair_slack_s: float = 10.0
    # A one-to-one pair is "different shape" when one lasts this many times
    # as long as the other and at least pair_duration_min_diff_s longer.
    pair_duration_ratio: float = 2.0
    pair_duration_min_diff_s: float = 60.0

    # --- Ledger and storage --------------------------------------------------
    ledger_flush_s: float = 60.0
    store_keep_days: int = 30

    extra: dict[str, Any] = field(default_factory=dict, compare=False)

    def kind_of(self, label: str) -> str | None:
        name = str(label or "").strip().lower()
        if name in self.person_labels:
            return "person"
        if name in self.vehicle_labels:
            return "vehicle"
        if name in self.animal_labels:
            return "animal"
        return None

    def staying_after_s(self, kind: str) -> float:
        return self.animal_staying_after_s if kind == "animal" else self.person_staying_after_s

    def as_record(self) -> dict[str, Any]:
        """The values in force, for a report or a replay header."""
        record = asdict(self)
        record.pop("extra", None)
        return record

    @classmethod
    def from_record(cls, record: dict[str, Any] | None) -> "ShadowSettings":
        """Build settings from a (partial) record; unknown keys are ignored."""
        if not record:
            return cls()
        names = {item.name for item in fields(cls)} - {"extra"}
        values: dict[str, Any] = {}
        for key, value in record.items():
            if key not in names:
                continue
            default = getattr(cls, key, None)
            try:
                if isinstance(default, bool):
                    values[key] = bool(value)
                elif isinstance(default, int):
                    values[key] = int(value)
                elif isinstance(default, float):
                    values[key] = float(value)
                elif isinstance(default, tuple):
                    values[key] = tuple(value)
                else:
                    values[key] = value
            except (TypeError, ValueError):
                continue
        return replace(cls(), **values)


DEFAULT_SETTINGS = ShadowSettings()
