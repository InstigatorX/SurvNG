# Object classifiers

An object classifier gives a detected object a more exact name, such as a
`car` that is a FedEx, UPS, USPS or Amazon delivery vehicle. This page
supports the [Classifier](guide/classifier.md) guide page. The design record
is in `docs/engineering/vehicle-classification-design.md`.

## How it works

Classifiers run no model of their own. They score the SigLIP 2 crop vectors
that [Smart Search](semantic-search.md) already stores for each detected
object, so Smart Search must be on and indexing.

For newly saved incident gallery pictures, SurvNG can also use the exact
recorded frame of a detection that has no snapshot of its own. At capture,
the event store verifies the camera, event, source recording, timestamp,
detection key, box, dimensions, label and visibility checks. Only a unique
match for a configured classifier label qualifies. This reuses an image
already selected for the gallery. It never copies a picture, score or tag to
another tracked object. Existing gallery images are left alone.

Smart Search indexes the additional crops on its existing worker. Turning
off automatic scoring still permits manual tagging. If indexing is paused,
the gallery remains visible and outstanding crop work resumes when indexing
returns. Expired images leave the crop list. A saved training JPEG remains
available in **Tagged** so the operator can remove the tag.

A classifier has:

- one or more detector labels it applies to (vehicles are `car`: the detector
  has no truck or bus class);
- classes, each with optional text prompts;
- "other" text prompts describing what is none of the classes;
- a "not any of these" mode chosen at creation: **Text prompts only** (`auto`)
  or **Learned from tags** (`tagged`);
- a smallest crop side, 64 px by default.

A crop is named in one of three ways:

- **Text alone**, for the built-in measured classes (FedEx, UPS, USPS, Amazon)
  while their prompts are unchanged: the class's prompts must beat every other
  class and "other" prompt by a margin of 0.02.
- **Text and tags together**, for a prompted class with tags: the text and a
  small linear probe trained on the tags must agree.
- **Tags alone**, for a class without prompts: the probe must be at least 80%
  sure.

A class joins the probe once it has tags from 2 visits. Tags less than 20
minutes apart count as one visit, so several cameras seeing one truck are one
visit. A `tagged` classifier names nothing until "Not any of these" also has
tags from 2 visits. Editing a measured class's prompts makes it tag-trained
like any other class.

Crops smaller than the smallest side, or from an infrared (monochrome) frame,
are not named.

## An object's class

The class is worked out when an incident is read:

1. If any of the object's crops is tagged, the newest tag decides. A class tag
   shows as confirmed ("FedEx"); "Not any of these" means no class.
2. If any visible crop from the recorded main stream names a class, only
   those main-stream names count. Otherwise the classifier uses names from
   live or older crops. This choice is made separately for each tracked object
   and classifier.
3. If the selected crops agree on one name, it shows as automatic
   ("FedEx · automatic"). Two different names leave the object unnamed.

For review, SurvNG uses the strongest main-stream suggestion when available.
The Classifier page shows main-stream pictures first among visible crops that
meet the minimum size. Tags use the same source preference, with larger crops
first within each group.

Classifier search starts with visible, matching observation hits. It
prefers an unanswered object with a usable crop, keeping search order
within that group. A different matching object always keeps its own
score. Extra gallery pictures can improve the chosen object's crops without
competing for search result slots. Ordinary Smart Search does not return
these extra pictures as standalone results.

The **named** counts show automatic predictions before manual tags. Each
object counts toward at most one class per classifier. Conflicting predictions
from the preferred source count toward none.

The detector label stays `car`, so object filters are unchanged. Incident
summaries use the class and the classifier's noun: "FedEx vehicle observed".
AI-worded titles never receive class names.

## Training and rescoring

- After tags change, the probe retrains once tagging has paused for 2 minutes,
  or at once with **Train now**. A classifier edit rescores after 5 seconds.
- A retrain or edit re-walks every stored crop of the classifier's labels in
  batches of 500 ("Updating past visits"). New crops are scored as Smart
  Search indexes them.
- On first enable, the archive is classified in the background without
  notifications.
- The probe trains on up to 400 samples per class, newest tags first. Each tag
  keeps up to 8 crops. If only part of a tag fits, its preferred crops go first.
- **Ignore** on the Classifier page means "can't tell": the object leaves the
  review queue and teaches nothing.

The status bar on the Classifier page is amber while counting down to a
retrain (striped while training), blue while updating past visits, green when
up to date and red on a problem.

## Settings and limits

| Setting | Where | Default | Meaning |
| --- | --- | --- | --- |
| `semantic_search.object_classifiers` | `config.json` | `true` | Turns scoring off for every classifier. Stored results keep showing and tagging still works. |
| Turn off / Turn on | Classifier page | on | Per classifier. An off classifier names nothing and is hidden from incidents and filters; its tags are kept. |
| **Smallest crop side (px)** | Classifier → Settings | 64 | 16 to 1024. |

Limits: 8 detector labels, 64 classes and 12 prompts per class, 32 "other"
prompts, 120 characters per prompt. Class logos are PNG, JPEG, WebP or SVG up
to 256 KB, uploaded by an administrator (SVG is served sandboxed); SurvNG
ships no carrier artwork. Every write is admin-only.

**Delivery vehicle** (`delivery_vehicle`, labels `car`, noun `vehicle`, mode
`auto`) is created once on a new database. Removing it does not bring it back.

## Outputs

- **Incident payload.** Each named scene object carries `classifications`
  (`classifier`, `classifier_name`, `class`, `label`, `noun`, `status`,
  `value`), and the incident carries `object_classes`, for example
  `["delivery_vehicle:fedex"]`. There is no score.
- **Filter.** `object_class=delivery_vehicle:fedex` (several allowed, comma
  separated) on the incident list; the facets include `object_classes`.
- **MQTT.** A live incident is published again when an object's class
  arrives, and `events/object_class` carries `assigned` or `cleared` for live
  incidents (ended less than 30 minutes ago). It is best-effort.
- **Cards and notifications.** Cards include incident-wide
  `incident_classifications` and keep the detector labels. Public snapshot
  links preserve the selected observation when a retained photo is the
  cover. Retaining an extra picture by itself does not send a notification.
  A new name follows the existing live update rules above.

## API

| Route | Purpose |
| --- | --- |
| `GET /api/object-classifiers` | Classifiers, classes, tag counts and state (`active`, `smart_search_off`, `disabled`) |
| `POST /api/object-classifiers` | Create a classifier |
| `PATCH`, `DELETE /api/object-classifiers/{key}` | Edit (name, enabled, labels, noun, other prompts, minimum size) or delete with its tags and results |
| `POST /api/object-classifiers/{key}/classes` | Add a class, or restore an archived one |
| `PATCH`, `DELETE /api/object-classifiers/{key}/classes/{class}` | Edit, or archive (tags are kept) |
| `GET`, `PUT`, `DELETE /api/object-classifiers/{key}/classes/{class}/logo` | Class logo |
| `GET /api/object-classifiers/{key}/review` | Almost-named visits, most likely first |
| `POST /api/object-classifiers/{key}/visits` | Group Smart Search hits (`observation_ids`) into visits |
| `GET /api/object-classifiers/{key}/tagged?class=` | Tagged visits of one class (empty: "Not any of these") |
| `POST /api/object-classifiers/{key}/tags` | Tag or clear up to 100 objects |
| `GET`, `POST /api/object-classifiers/{key}/ignored` | Ignored visits; ignore or stop ignoring objects |
| `GET /api/object-classifiers/{key}/status` | Retrain countdown, rescore progress, objects named per class |
| `POST /api/object-classifiers/{key}/train` | Train now |
| `GET /api/object-classifiers/crops/{observation_id}` | A crop as JPEG |
| `POST`, `DELETE /api/incidents/{id}/objects/{object_id}/class` | Tag one object from its incident (`classifier`, `class` or `null`, `expected_revision`), or remove its tags |
