# Adaptive object classification

Adaptive object classification trains a small head on frozen image embeddings.
The primary detector still finds and localizes objects. A pipeline then names a
subclass for crops whose detector label is one of that pipeline's parents.

The first pipeline is `animal`. It learns `dog`, `cat`, and advisory
`non_animal` from the current dataset. A later species such as `deer` is
another subclass on that same pipeline, trained only after enough verified
crops exist. A vehicle pipeline is a separate record with its own subclasses.
The trainer does not special-case those names.

An uncertain crop, or an advisory subclass such as `non_animal`, keeps the
detector label. Classifier output is not written into incident observations.
This package does not change the live video pipeline.

## Local package

`survng/app/adaptive_classification/` is a library and a command-line tool.
It keeps embeddings, training runs, and model activation in `aoc.sqlite3` in
the directory you pass as output. Model files are a JSON manifest plus raw
float32 arrays. The loader rejects pickle files, a bad checksum, a truncated
array, and non-finite weights.

The reference extractor is deterministic and exists for tests. A training run
records it only when `--allow-reference` is set. A production backbone is an
OpenVINO package directory with `extractor.json`. The tool does not download
weights.

Import reads a YOLO dataset and writes `samples.jsonl` beside the report. It
does not modify the source directory. Empty label files produce no crops.
Frames are grouped by camera and a 120-second bucket when the filename carries
that information, and the source train and val directories are preserved.

```bash
python -m survng.app.adaptive_classification import-yolo \
  --dataset /mnt/media1/yolo/workspace/datasets/v2 \
  --output /path/outside/the/corpus

python -m survng.app.adaptive_classification train \
  --manifest /path/outside/the/corpus/samples.jsonl \
  --output /path/outside/the/corpus \
  --extractor /path/to/openvino-extractor

The reference extractor remains available with `--allow-reference` instead of
`--extractor`. Those two options cannot be combined.

## HTTP API

`/api/classification` lists pipelines and imported samples, accepts a verified
subclass label, and runs one import or training job in a separate process.
The job lowers its priority and does not activate the model it saves. GET is
a read scope. Import, training, labeling, cancellation, activation, and
rollback are admin. The registry lives in the directory named by
`SURVNG_CLASSIFICATION_DIR`, or `/var/lib/survng/classification` when that
variable is unset. Rollback uses the pipeline id, `POST /api/classification/models/animal/rollback`.

`classification` in the application config is disabled by default. Saving it is a hot update: the recorder and object detector stay up. `data_dir` selects the workspace, and `extractor` is the OpenVINO package used when a training job does not name one. The directory cannot move while a job is running.

`POST /api/classification/incidents/crops` copies one stored observation into the dataset. The body names the observation and the verified subclass. The incident row, its label, and its snapshot file are not modified. The copied crop points at the existing snapshot and is eligible for the next training job.

When classification is enabled and a model is active, a background pass scores new observations whose detector label is a parent of that model. The score is stored in `shadow_results` inside `aoc.sqlite3`, keyed by the observation and the model that produced it. Three agreeing accepted scores pause further scoring of that scene object. `GET /api/classification/shadow` reports the counts. The observation payload, incident revision, and activity time are not written. With classification disabled, or with no active model, the pass does nothing. Checking out v2.0 leaves this table behind in the classification database; v2.0 does not open it, and it ignores the `classification` config key.
```

The mounted corpus is optional. Tests build tiny datasets of their own.
A subclass with fewer verified groups than the pipeline minimum is stored and
left out of that training run. The default minimum is 30 groups. Activating a
candidate does not happen automatically, and rollback restores the previous
model id.
