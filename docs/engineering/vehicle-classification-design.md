# Object classifiers: delivery vehicles first

Status: agreed 2026-12-04, independent review folded in, first slice in
progress.

## What this adds

A classifier the user trains, which gives a tracked object a sub-label, for
example a `car` that is a FedEx, UPS, USPS or Amazon delivery vehicle.

The mechanism works for any object the detector reports. A classifier's labels
are a free list matched against each object's effective label (the operator's
label override, else the detector label). That covers today's labels (person,
car, cat, dog, robot_lawnmower) and any label a future detector model adds,
with no code change.

**Classifiers exist only when asked for.** None are created per object type.
This work creates one, "Delivery vehicle" (FedEx, UPS, USPS, Amazon), because
it was requested. Other classifiers, such as `cat` with household cats' names,
or new classes such as DHL in "Delivery vehicle", are created through the API.
DHL is not added in this work. A classifier on `person` is separate from
People: it never reads or changes faces or names.

Out of scope: licence plates, any change to the People pipeline, and the
management page (later slice).

## Decisions (2026-12-04)

1. **Summary wording.** A classified object reads "FedEx vehicle observed".
2. **Second publication.** A live incident is published again when its class
   arrives, and `events/object_class` is added.
3. **Archive backfill.** On first enable, the archive is classified in the
   background, without notifications.
4. **Who may write.** Every write is admin-only: tagging, creating and editing
   classifiers.
5. **No per-class validation step.** Classes other than the four measured
   carriers are trained by tagging. They assign automatically once they have
   tags from 2 visits.

## Evidence from phase 1, stated honestly

Over stored SigLIP 2 crop vectors (generation `542add7f…`), with 382 labelled
carrier crops and 248 ordinary vehicles held out by visit:

| Rule | Recall | Wrong carrier | Ordinary vehicles called a carrier |
| --- | --- | --- | --- |
| Text prompts only, margin >= 0.02 (**what runs on day one**) | 96.1% | 0 | 0 / 248 |
| Text and probe agree | 97.1% | 0 | 0 / 248 |
| Centroid per class, face-style | 97.7% | 0 | 192 / 282 |

**What these numbers do not show:**
- **Recall is optimistic.** Positives were found with the same prompts and by
  image similarity, and 16 unclear crops were dropped.
- **The false-positive bound is loose.** 0 / 248 still allows up to about 1.2%
  false positives per crop (95% upper bound).
- **Only six unbiased positives exist.** They come from a random sample, and
  text alone caught 5 of 6.
- **Archive precision was checked by eye.** About 99%: 1 error in 90 archive
  hits.
- **The shipped probe was never measured.** The product's probe trains on a few
  user tags plus an automatic background.

**What follows for the design:**
- **Every vehicle is `car`.** The detector has no truck or bus class.
- **A centroid cannot reject ordinary vehicles.** Any two vehicle crops are
  about 0.78 similar, so an explicit "other" is needed.
- **USPS is the weak class.** It is confused with white FedEx step vans seen
  from the front.
- **Night recall is unmeasured.** No infrared carrier examples were found.

The phase 2 validation therefore labels a random, unmined sample of archive
events and reports the shipped rules at object level.

## How a crop is classified

A classifier holds:
- classes, each with optional text prompts (a cat's name has none);
- "other" prompts;
- a background mode, `auto` or `tagged`;
- a minimum crop size, 64 px on the shortest side;
- tagged samples;
- per-generation thresholds for its measured classes.

For one crop vector `x`:

1. **Text score.** This applies only to prompted classes. Each prompt is
   encoded exactly as written, with no template. A class vector is the mean of
   its prompt vectors, and each "other" prompt stays its own vector. The text
   margin is the best class similarity minus the best competing similarity:
   another prompted class or any "other" prompt. This reproduces phase 1
   exactly. `semantic_attributes.build_attribute_bank` is not used: it wraps
   phrases in person templates, and it needs at least two prompted classes.
2. **Probe.** A NumPy softmax, deterministic and under a second to train, over
   the classes with tags from at least 2 visits, plus "other". Training
   reruns, debounced, after tags change. "Other" examples are the user's "Not
   any of these" tags, plus, in `auto` mode only, a background:
   - **`auto` mode.** Up to 500 recent crops of the classifier's labels whose
     text margin is below -0.03. This value is unmeasured; the phase 2
     validation checks it.
   - **`tagged` mode.** No automatic background. Every cat matches "a cat", so
     a text-filtered background would be full of the household's own cats.
     These classifiers name nothing until "Not any of these" has tags from 2
     visits.
3. **Decision.** A crop is assigned class `c` when one of these holds:
   - **`c` is prompted and in the probe:** the text and the probe both pick
     `c`, the text margin is >= 0, and probe p >= 0.5. A measured class also
     keeps the text-alone rule below unless the probe picks another class or
     "other" with p >= 0.8. Live validation showed that a probe from 4-5 visits
     was unsure (p 0.4-0.5) on 15 correct text-alone FedEx and UPS crops;
   - **`c` is a measured class not in the probe:** the text picks `c` with
     margin >= 0.02. Text alone is trusted only where it was measured. Any
     other prompted class, such as DHL, waits for tags from 2 visits. The
     probe does not veto a class it was not trained on. Live validation showed
     that a FedEx/UPS probe puts most Amazon vans nearest UPS and blocked 576
     correct Amazon crops. To correct a measured class, tag it (and "Not any
     of these") from 2 visits; a confident probe then overrides the text;
   - **`c` is unprompted and in the probe:** the probe picks `c` with p >= 0.8.
     This is unmeasured. Phase 1's probe alone was weak at that threshold on
     small crops and on USPS.
4. **Eligibility.** A crop is classified only if all of these hold:
   - it is at least the minimum size;
   - its object's effective label is in the classifier's labels;
   - its frame is not infrared. The check is
     `scene_activity_evidence.frame_is_monochrome` on the whole snapshot frame,
     scaled to 320 px wide, which is what that function was written for. It
     runs only for crops that pass step 3 or carry a review hint. A missing
     snapshot skips the check.

**Measured classes are pinned.** A class counts as measured only while a
fingerprint over the generation, its prompts, the "other" prompts and its
thresholds matches the built-in one, as `group_fingerprint` works for person
attributes. Any edit, or a different embedding generation, makes it
tag-trained like any other class. Probes and samples are kept per generation.

## An object's class, worked out on read

There is no derived per-object table and no trigger. The class of an object is
worked out when an incident is read, from its displayable observations:

1. **Tags win.** If any of the object's observations carries a sample for this
   classifier, the newest sample decides: a class means `confirmed`, and "Not
   any of these" means no class.
2. **Otherwise, automatic results.** Use named `recorded_main` crops for this
   classifier when present, falling back to other named crops. An empty result
   can mean an undersized crop, an infrared image or an uncertain prediction.
   It never suppresses a name. One distinct class in the chosen group gives
   the object that class as `automatic`. Two different classes leave it unclassified.

Joins, splits and moves of observations change the answer automatically. Those
paths already bump the incident revision through `_scene_changed`, so the
notification cache stays correct. The People join path is not touched.

## Tables

All tables are in the main database, through an `EventStore` mixin
(`event_store/object_classes.py`).

```sql
create table object_classifiers (
  id integer primary key, key text unique not null,        -- 'delivery_vehicle'
  name text not null, enabled integer not null default 1,
  labels_json text not null, noun text not null,           -- ["car"], 'vehicle'
  other_prompts_json text not null, background text not null,  -- 'auto' | 'tagged'
  min_side integer not null default 64,
  revision integer not null default 0, updated_at text not null
);
create table object_classifier_classes (
  classifier_id integer not null references object_classifiers(id) on delete cascade,
  key text not null, label text not null, prompts_json text not null,
  measured_fingerprint text not null default '',  -- built-in measured classes only
  archived integer not null default 0, position integer not null,
  primary key (classifier_id, key)
);
create table object_classifier_samples (           -- a tagged crop
  id integer primary key,
  classifier_id integer not null references object_classifiers(id) on delete cascade,
  class_key text not null,                         -- '' = "Not any of these"
  observation_id text,                             -- not a foreign key: samples outlive anything
  camera_id text not null, captured_epoch real not null,
  model_fingerprint text not null, preprocessing_fingerprint text not null,
  embedding_blob blob not null, crop_jpeg blob,    -- null if the snapshot had expired
  created_at text not null
);
create index object_classifier_samples_observation on object_classifier_samples(observation_id);
create table object_classifier_models (            -- trained probe
  classifier_id integer not null references object_classifiers(id) on delete cascade,
  model_fingerprint text not null, preprocessing_fingerprint text not null,
  trained_revision integer not null, weights_blob blob not null,
  classes_json text not null, trained_at text not null,
  primary key (classifier_id, model_fingerprint, preprocessing_fingerprint)
);
create table object_crop_classes (                 -- automatic result per crop
  observation_id text not null, classifier_id integer not null
    references object_classifiers(id) on delete cascade,
  class_key text not null,                         -- '' none
  embedding_created_at text not null,              -- the vector this result scored
  classifier_revision integer not null, scored_at text not null,
  primary key (observation_id, classifier_id)
);
create index object_crop_classes_class on object_crop_classes(classifier_id, class_key);
create table object_classifier_cursor (
  model_fingerprint text not null, preprocessing_fingerprint text not null,
  last_embedding_id integer not null,
  primary key (model_fingerprint, preprocessing_fingerprint)
);
```

**Caps.**
- **Per tag:** up to 8 crops of the object become samples. Among eligible
  crops, recorded main comes first, then other sources, largest first within each group.
- The probe uses up to **400 samples per class**, newest tags first. When
  the cutoff splits a tag, its crops keep the preference order from tagging.
  Older tags remain stored and excluded from automatic background examples.

**Retention.** Production code does not delete scene observations or objects.
Crop results are small (about 88k car crops have an observation), and a
classifier's rows go when it is deleted.

**Rollback.** The tables are additive. Old code ignores them, and nothing else
reads them.

## Background job

The job is `survng/app/object_classes/service.py`: one thread, owned by the
manager, following FaceCaptureService's lifecycle. It does no inference per
event. Text prompts and tag crops are encoded through Smart Search's encoder,
only when a classifier changes or a tag is saved.

- **Wake.** `SemanticIndex.upsert` tells registered listeners which event ids
  it wrote. The index object is shared across Smart Search reconfiguration, so
  every indexing path (live, refresh, backfill) wakes the job.
- **Per woken event.** The job re-reads all object crops of the event that
  have an observation, for the current generation and the classifiers'
  labels. It rescores any crop whose embedding `created_at` differs from the
  stored result, and drops results for crops that no longer exist. This covers
  in-place upserts (same row id, new vector) and reconciliation deletes.
- **Catch-up.** An id cursor, rewound 2,000 rows on each start, covers events
  indexed while the job was down. A rescore after a classifier edit or retrain
  re-walks the generation in batches of 500, one short transaction each.
- **Publishing.** When a crop result changes an object's class, the job calls
  `_scene_changed(conn, incident_id, notify=live)` for that incident. `live`
  means the incident is not historical and ended less than 30 minutes ago
  (`FACE_IDENTITY_LIVE_SECONDS`). Backfill and older incidents bump the
  revision silently. Score changes alone never bump it.
- **Archive backfill.** First enable walks from cursor 0 silently.
- **Rescore.** A classifier edit (after a 5-second settle), or tags once a
  tagging session has paused for 2 minutes (or at once with **Train now** on
  the Classifier page), re-walks that classifier's crops. Results of a
  classifier deleted before the job reloads are dropped, not written. New crops are scored between its
  batches, and the live rule applies, so only recent incidents publish. A
  retrain that falls due during a re-walk interrupts it: the walk under the
  old training would only be redone, so it resumes after, or restarts under
  the new training.
- **Eligibility uses the detector label.** Crops are scored when their
  detector label is one of the classifier's labels; an object relabelled to
  `car` by an operator gets no automatic result (it can still be tagged), and
  one relabelled away from `car` shows none.
- **Tags are never evicted.** Probes train on the newest 400 samples per
  class.
- **Kill switch.** `semantic_search.object_classifiers` (default on) turns the
  job off: nothing new is scored and tagging still works. Results already
  stored keep showing; disabling a classifier hides them.

## How classes reach incidents

- **Incident payload.** Each scene object with a class gets
  `classifications: [{classifier, classifier_name, class, label, noun, status,
  value}]` (one entry per classifier that names it), and
  the incident gets `object_classes: ["delivery_vehicle:fedex", ...]`. There is
  no score, so the cached payload cannot go stale. `canonical_incident_payload`
  copies objects through to MQTT `events/incidents` and the browser.
- **The detector label stays `car`.** `label_override` and `facet_label` are
  never written, so `object_label=car` filters and facets still match.
- **Summary.** Uses the class label and the classifier's noun: "FedEx vehicle
  observed". Unclassified objects read as before.
- **AI titles.** Classes are left out of `incident_title_facts`: that function
  promises not to send operator-typed labels or names to the provider.
- **Filter.** `object_class=delivery_vehicle:fedex` (several values allowed)
  on the incident list, cards and count, applied with the display-confidence
  rule. It is worked out from crop results and tags with the read rule above.
  The facets gain `object_classes`.
- **MQTT.** `events/object_class` carries `assigned` or `cleared` for live
  incidents. It is best-effort, like `events/identity`, not sent through the
  outbox. A Home Assistant automation can act on it.
- **Notifications.** The rules (camera, zone, doorbell, speech, motion
  exclusion, subject eligibility) are unchanged. The class only rides in the
  payload.

## API routes

All writes are admin-only, the default for mutating routes. Reads use the read
scope. Tag routes carry the incident's expected revision.

| Route | Purpose |
| --- | --- |
| `GET /api/object-classifiers` | Classifiers, classes (measured or tag-trained, samples and visits per class, in the probe or not), and state (`active`, `smart_search_off`, `disabled`) |
| `POST /api/object-classifiers` | Create (key, name, labels, noun, background, "other" prompts, classes) |
| `PATCH /api/object-classifiers/{key}` | Name, enabled, labels, noun, "other" prompts, minimum size (rescore) |
| `DELETE /api/object-classifiers/{key}` | Delete with its samples and results (the incident revisions it touched are bumped) |
| `POST /api/object-classifiers/{key}/classes` | Add a class (key, label, optional prompts); rescore |
| `PATCH /api/object-classifiers/{key}/classes/{class}` | Label, prompts, position (rescore) |
| `DELETE /api/object-classifiers/{key}/classes/{class}` | Archive: stops assigning and leaves filters; samples kept |
| `POST /api/incidents/{id}/objects/{object_id}/class` | `{classifier, class \| null, expected_revision}`; `null` = "Not any of these" |
| `DELETE /api/incidents/{id}/objects/{object_id}/class?classifier=` | Remove the object's tags; the automatic result returns |

A disabled classifier assigns nothing and is hidden from payloads, filters and
the tagging panel; its samples are kept.

## First slice of UI

The only file that changes is `IncidentStoryObjects.jsx`:

- **Chip.** `ObjectCards` shows the class on the object: "FedEx", or "FedEx?"
  when it is automatic.
- **Tagging row.** `CorrectPanel` gets one row per enabled classifier whose
  labels include the object's label. Each row has a button per class that
  isn't archived, plus "Not any of these" and "Clear".

## Classifier page (second slice)

Tagging one incident at a time took too many clicks. The user chose
(2026-12-04) a page named "Classifier", with one section per object label
("Car › Delivery vehicle") and a card per visit, like People.

- **Visit.** One card per incident: the classifier's objects in it, each with
  up to 4 crops. Among visible crops that meet the minimum size, main-stream
  pictures come first, then larger areas. Tagging a card tags each selected
  object, as in the incident panel. The 2-visit rule still counts time gaps, so
  three cameras on one truck are one visit.
- **To review.** Only "almost named" visits: objects that have no named crop
  and no tag, but at least one eligible crop with a hint. A hint is the class
  the text leans to (margin >= 0, below the bar), or, for an unprompted class,
  the class the probe picks with p >= 0.5. `hint_score` is how close the hint
  came to the bar (margin / 0.02 or p / 0.8). Each object uses its strongest
  visible recorded-main hint if available, otherwise its strongest visible
  hint. Cards sort by their best object's selected score.
  Each card offers the hinted class, the other classes, and "Not any of
  these"; any tag removes the visit from the queue.
- **Find with Smart Search.** `POST /api/object-classifiers/{key}/search`
  runs a text query on the classifier's labels and groups the hits into
  visits. A visit shows the object of its best hit without an answer; fully
  answered visits are only counted. Cards start selected unless another
  object of the visit is answered; the user unticks wrong ones and tags them
  all in one request.
- **Classes.** Each class lists its tagged visits, with "Remove tag", and its
  progress toward the probe (visits / 2). "Not any of these" has its own list.
- **Stored hints.** `object_crop_classes` gains `hint_class` and `hint_score`,
  added in place on existing databases, with a partial index on hinted rows.
  Bumping `RULE_VERSION` rescores the archive and fills them in.

| Route | Purpose |
| --- | --- |
| `GET /api/object-classifiers/{key}/review?limit=&offset=` | Almost-named visits, most likely first, and their total |
| `POST /api/object-classifiers/{key}/search` | `{query, start_at, limit}`: visits found that are still to be tagged, and how many were already answered |
| `GET /api/object-classifiers/{key}/tagged?class=&limit=&offset=` | Tagged visits of one class (`class=` empty: "Not any of these") |
| `POST /api/object-classifiers/{key}/tags` | `{class \| null, clear, objects: [object_id]}` (at most 100): tag or clear each object. A visit that fails is reported, not raised |
| `GET /api/object-classifiers/crops/{observation_id}` | The crop as JPEG: the stored sample crop when there is one, otherwise cut from the snapshot |
| `GET /api/object-classifiers/{key}/status` | The status line: seconds to the retrain, re-walk progress, when the probe was trained, objects named per class |
| `GET`/`POST /api/object-classifiers/{key}/ignored` | Ignored visits; ignore objects or stop ignoring them |

The review queue and Search pull-in only use crops that SurvNG shows: a
detection below its camera's confidence threshold can be neither tagged nor
named on read. A tag that still fails shows its reason on its card.

**Ignore** is "can't tell", unlike "Not any of these", which trains the
"other" side of the probe. An ignored object leaves the review queue and
teaches nothing: its tags are removed, and it is kept in
`object_classifier_ignored` (removed with its classifier). A tag on it later
stops ignoring it. The strip's last chip, **Ignored**, lists these visits so
they can be handed back.

Search shows only objects still to answer: tagged and ignored objects are
dropped, and a visit with none left is hidden. When another object of the
visit has an answer, the visit stays (that object may be a different vehicle)
but it is not ticked for a bulk tag, since it may also be the same vehicle on
another camera or a split track, and its card says so. A card's answer tags
the objects it pictures (up to four); any others are listed after it.

The page keeps help text to a minimum. Each class chip shows a tagged picture
of the class, its visits, and the objects it names. The tab row shows the
training status, and a **Train now** button while a retrain waits. Beneath it,
a colour-coded bar is the divider: amber counting down to the retrain
(striped while training), blue for re-walk progress, green when up to date,
red on a problem. Every card has the same size: up to four pictures in one
4:3 frame, and the answers as tiles. A class tile shows the class's logo
when an administrator uploaded one (in that class's Tagged view), otherwise
its name; "Not" and "Ignore" follow. Logos are uploaded, not shipped:
SurvNG includes no carrier artwork.

A card's pictures and its play button preview the incident in the same
overlay as Live and the Incidents gallery (`EventOverlay`, loaded through
`useIncidentDetails`). A Ctrl-, Cmd- or middle-click still opens the
incident page.

Bulk tags skip the incident revision check, refuse unconfirmed incidents, and
keep a picture for only the first 2 selected crops of each object. `crops` is
reserved as a classifier key. Like People, the page acts on
current state and not on an incident the user is looking at. Each changed
incident is still re-published.

The status line under the progress strip checks every 15 seconds, sooner while
a retrain is due and once a minute in a background tab. It reads "New tags ·
training in 20 s", then "Updating past visits · 62% · about 8 min left", then
"Up to date · trained 9:28 PM". Progress is the re-walk's last embedding id
within the generation's id range: counting the crops left takes seconds on
the live archive. The time left comes from the pace over the last 5 minutes
of polls. Each class chip shows how many objects the classifier automatically
names, cached for a minute. Each object counts once at most, using the same
main-stream preference and conflict rules as the incident before applying
manual tags. A finished retrain reloads the strip.

## Tests (`scripts/run-tests.sh`, assigned in CI)

- **`test_object_classes_model.py`:**
  - text margin equals the phase 1 computation;
  - each decision branch;
  - probe membership at 2 visits;
  - `tagged` mode needs "Not any of these" from 2 visits;
  - measured fingerprint breaks on edit or generation change;
  - text alone never assigns a tag-trained class;
  - deterministic training.
- **`test_object_classes_store.py`:**
  - the read-time rule (tags win, conflicts, effective label);
  - join and move change the result with no extra writes;
  - payload fields, with no score;
  - summary wording;
  - `object_class` filter and facets;
  - `car` filter unchanged;
  - title facts carry no class.
- **`test_object_classes_service.py`:**
  - wake from `upsert`;
  - rescoring on `created_at` change;
  - dropping deleted crops;
  - cursor rewind;
  - `notify` per incident (live, historical);
  - kill switch;
  - stop mid-batch.
- **Routes:**
  - scopes;
  - revision conflict;
  - tag, clear and "Not any of these";
  - class add and archive;
  - classifier delete.
- **Regression:**
  - existing face_capture, scene, semantic and incident-query tests;
  - `scripts/verify-architecture.sh static`.

**Live validation before asking to merge:**
- a silent archive dry run, checked against a random, unmined labelled sample
  at object level;
- the classification delay on a live day;
- the auto-background threshold checked.

## Review (2026-12-04)

An independent read-only review found the architecture sound, with required
changes. All of them are folded in above. Kept against its advice:
unprompted classes assign automatically after 2 tagged visits (owner's
decision; unmeasured).
