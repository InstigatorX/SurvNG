# Smart Search model packages

SurvNG Smart Search finds object incidents from a visual description such as
`person in a red jacket` or `white delivery truck`. The OpenVINO package keeps images and embeddings on the SurvNG host. An Ollama
provider sends incident images only to the configured Ollama server, which
defaults to localhost. Smart Search does not upload camera images to the
configured AI assistant provider.

## Model choices

Use **MobileCLIP2-B exported to OpenVINO FP16**. It offers a practical accuracy,
memory, and throughput balance for an Intel GPU. SurvNG deliberately keeps the
encoder interface and every stored generation versioned; a future compatible
dual-encoder package can build a new index without deleting or mixing the
previous generation.

Smart Search is disabled by default. Put a self-contained model package on a
local filesystem, point Smart Search at an Ollama server that already has
EmbeddingGemma 2, or choose SigLIP 2 and let SurvNG download that checkpoint.
Enable it under **Admin → Detection → Smart Search**.
Docker installations should mount an OpenVINO package read-only beneath
`/config/models`.

## Ollama and EmbeddingGemma 2

Choose **Ollama** as the Smart Search provider to embed text queries and
incident pictures with [EmbeddingGemma 2](https://developers.googleblog.com/embeddinggemma-2-the-developer-guide/).
SurvNG does not download the model. On the Ollama host, pull it first:

```bash
ollama pull embeddinggemma-2
```

The default model name is `embeddinggemma-2` and the default server is
`http://127.0.0.1:11434`. `embeddinggemma-2:440m` is the smaller text-and-vision
tag when audio is not needed. Text-only tags such as `embeddinggemma-2:270m`
cannot index pictures.

Queries are sent with EmbeddingGemma 2's search prefix,
`task: search result | query: `. Pictures are JPEG images with no prefix, so
both land in the same vector space. The default vector size is **768**, which
is the right choice when visual recall matters. **512** and **256** store less;
**128** is mainly a text-first shortlist. Changing the model or the vector size
starts a new index generation and leaves the previous MobileCLIP generation
untouched.

Incident images are posted to that Ollama URL. Localhost keeps them on the
SurvNG host. A remote URL sends them to that server. They are still not sent to
the AI assistant provider. Historical indexing sends up to eight pictures in
one request and asks Ollama to keep the model loaded. `embeddinggemma-2:740m`
still spends more time on each picture than `embeddinggemma-2:440m`. A lower
crop limit reduces how many pictures are embedded; changing the model name or
vector size starts a new generation.

## SigLIP 2

Choose **SigLIP 2** to keep a second local index beside the MobileCLIP package
and any Ollama generation. SurvNG downloads the pinned fp16 ONNX export of
`google/siglip2-base-patch16-224` the first time this provider starts. The
files are about 765 MB and are stored under the storage directory at
`models/siglip2-base-patch16-224`, unless **Model cache** is set. Each file is
checked against its pinned size and SHA-256 before it is used.

Pictures stay on this host. Text queries are lowercased and limited to 64
tokens. Images are resized to 224×224.
The vector size is 768. Switching to SigLIP 2 starts its own index generation
and leaves the MobileCLIP and EmbeddingGemma generations in place. Switching
back does not rebuild a generation that already finished.

## Build the official Apple model

SurvNG includes a one-command exporter for Apple's official MobileCLIP2-B
checkpoint. The export dependencies are needed only while building the model
package; SurvNG's server does not load PyTorch or OpenCLIP.

```bash
.venv/bin/pip install -r requirements-semantic-export.txt
.venv/bin/python scripts/export-mobileclip2-openvino.py \
  --output models/mobileclip2-b-openvino-fp16 \
  --cache-dir models/.mobileclip2-download-cache
```

The exporter downloads `mobileclip2_b.pt` from `apple/MobileCLIP2-B`, applies
Apple's required inference reparameterization, creates dynamic-batch FP16
OpenVINO image and text encoders, bundles the matching OpenCLIP BPE vocabulary,
and compares both OpenVINO encoders with the PyTorch source. It refuses to keep
a package if either normalized embedding falls below the required cosine
parity. Use `--force` to intentionally replace an existing package, or
`--checkpoint /path/to/mobileclip2_b.pt` to use an already downloaded file.

The resulting package is about 288 MB. A systemd installation in
`/root/SurvNG` should configure the absolute path as
`/root/SurvNG/models/mobileclip2-b-openvino-fp16`. Docker should mount that
host directory read-only at `/config/models/mobileclip2-b-openvino-fp16` and
use the container path. Select `GPU` on an Intel GPU host, then enable Smart
Search. Keep the included `LICENSE` with the package.

## Repeatable ranking benchmark

Create a reviewed benchmark from real incident IDs using
[`semantic-search-benchmark.example.json`](semantic-search-benchmark.example.json),
then run:

```bash
.venv/bin/python scripts/evaluate-semantic-search.py benchmark.json \
  --base-url http://127.0.0.1:8088/survng \
  --output mobileclip2-baseline.json
```

The report records result IDs and scores, request latency, precision and recall
at five and ten, and reciprocal rank. Queries marked `judged: false` still
produce candidates for review but are excluded from quality claims. Re-run the
identical benchmark after a candidate generation is indexed.

## Build and evaluate a comparison generation

The offline builder writes only the candidate package's fingerprinted
generation. It does not change `config.json`, restart SurvNG, or alter which
generation serves live searches. The command is safe to interrupt and resume;
already-complete full-frame and crop evidence is skipped.

```bash
.venv/bin/python scripts/build-semantic-index.py \
  --database runtime/database/survng.sqlite3 \
  --storage-dir /path/to/survng/storage \
  --model-dir /path/to/candidate-openvino-package \
  --device GPU \
  --pause-seconds 0.03 \
  --report candidate-index-report.json
```

Only one offline comparison build may use a database at a time. Progress and
the final report distinguish events scanned from events actually encoded and
record parent, inference-worker, and combined memory high-water marks. Live
events continue to be indexed by the active model generation independently.

Evaluate the candidate directly from its local generation, without activating
it in the application:

```bash
.venv/bin/python scripts/evaluate-semantic-search.py benchmark.json \
  --model-dir /path/to/candidate-openvino-package \
  --database runtime/database/survng.sqlite3 \
  --device GPU \
  --output candidate-comparison.json
```

The evaluator de-duplicates crop and whole-frame matches to the best result per
incident. Quality metrics are emitted only for queries whose relevant incident
IDs have been reviewed; unjudged queries remain useful candidate lists but are
not treated as accuracy evidence.

## Package layout

```text
mobileclip2-b-openvino/
├── semantic_model.json
├── VALIDATION.json
├── LICENSE
├── image_encoder.xml
├── image_encoder.bin
├── text_encoder.xml
├── text_encoder.bin
└── tokenizer/
    └── bpe_simple_vocab_16e6.txt.gz
```

The runtime tokenizer is a small NumPy implementation of OpenCLIP's BPE format.
It never downloads missing model or tokenizer files and does not import
PyTorch.

Example `semantic_model.json`:

```json
{
  "implementation": "mobileclip2_openvino",
  "dimensions": 512,
  "image_model": "image_encoder.xml",
  "text_model": "text_encoder.xml",
  "image": {
    "input": "pixel_values",
    "output": "image_features",
    "size": 224,
    "interpolation": "bicubic",
    "resize_mode": "shortest_center_crop",
    "mean": [0.0, 0.0, 0.0],
    "std": [1.0, 1.0, 1.0]
  },
  "text": {
    "input": "input_ids",
    "output": "text_features",
    "tokenizer_kind": "openclip_bpe",
    "tokenizer_path": "tokenizer/bpe_simple_vocab_16e6.txt.gz",
    "max_length": 77
  }
}
```

Input and output names must match the exported OpenVINO models. All paths are
resolved inside the package; SurvNG rejects manifest paths that escape it.

## Index behavior

SurvNG indexes object incidents rather than every continuous-recording frame.
It stores one whole-scene embedding and, when available, embeddings for each
detected object crop. This bounds GPU, CPU, and database growth while preserving
scene context and detailed appearance searches.

Indexing runs asynchronously after camera startup. Historical incidents are
processed in bounded batches, already-complete evidence is skipped, and live
camera/event handling never waits for an embedding. New incidents outrank
historical work, reserved queue capacity prevents backfill from crowding them
out, and configurable pacing limits sustained accelerator load. The status endpoint is
`GET /api/semantic-search/status`; search is available through
`POST /api/semantic-search`, the Recordings **Smart Search** page, and the
SurvNG Assistant.

Search scores the entire active model generation, not only the newest subset.
An exact in-memory NumPy cache is warmed after historical indexing and receives
live embedding updates between periodic compactions. SQLite remains
authoritative for camera, label, time, revision, and retained-evidence filters.
If a generation exceeds the cache's memory budget, SurvNG keeps full recall by
using a chunked exact scan instead; the status response reports the cache state,
row count, memory use, and fallback error.

Semantic evidence follows the lifecycle of its source evidence. An embedding is
searchable while its event snapshot or independently retained scene observation
is still valid under SurvNG's storage and retention policy. When retention
expires that source, the database relationship or revision guard removes it from
search eligibility and the cache is rebuilt or compacted. Result ranking does
not apply an additional age decay or semantic-search-specific cutoff.

Model files and preprocessing settings produce separate fingerprints. Changing
the model starts a new generation in the same SQLite index, so incompatible
embedding spaces are never compared. Old generations can remain available
during migration.

Semantic similarity is a ranking signal, not a probability or identity proof.
Confirm important results from the linked incident or recording.

## Person attributes

Smart Search can filter people by attributes such as gender, hat, short or long
sleeves, trousers or shorts. No extra model runs: each attribute is a small set
of text prompts scored against the person-crop embeddings already in the index,
in the same matrix multiply as the search query. Only `object_crop` evidence
whose effective label is `person` is scored, so whole-frame snapshots and other
objects never receive attribute tags.

Within a group (for example gender, or lower clothing) the classes compete in a
softmax. A crop has an attribute only when that class wins its group **and**
clears the attribute's calibrated threshold, so one person is never tagged both
`shorts` and `trousers`, and an uncertain crop gets no tag rather than two. On
the Smart Search page, ticks within a group widen the results (hat *or*
helmet) and ticks in different groups narrow them (hat *and* shorts). A search
may use attributes without a description.

The same filters appear in the Incidents filter pane as a **Person
attributes** section. There they apply at once, like the other filter checks,
to the selected day and filters, and matching incident pictures carry the
same attribute chips. Clear filters, Reset and switching to Motion clear them.

Attributes are offered only after calibration against your own cameras, because
accuracy depends on camera angle, resolution and the model generation:

```bash
.venv/bin/python scripts/calibrate-semantic-attributes.py sample --implementation siglip2 \
  --config config.json --database runtime/database/survng.sqlite3 \
  --model-dir /path/to/siglip2-base-patch16-224 --output-dir /tmp/attr-cal
# label /tmp/attr-cal/labels.html, then Download labels.json into /tmp/attr-cal
.venv/bin/python scripts/calibrate-semantic-attributes.py report \
  /tmp/attr-cal/sample.json /tmp/attr-cal/labels.json \
  --output runtime/database/semantic-attributes.json
```

To label rare attributes in a second run (for example `--groups bag
--per-share 6`), write each run's report to its own file and combine them with
`merge`, which takes each attribute from a run whose prompts are still
current, preferring the run with the most labelled positives:

```bash
.venv/bin/python scripts/calibrate-semantic-attributes.py merge \
  /tmp/attr-cal/report.json /tmp/attr-cal-2/report.json \
  --output runtime/database/semantic-attributes.json
```

`report` keeps an attribute only when one threshold reaches the target precision
(90% by default) with at least 10% recall and 50% specificity. SurvNG reads the
report from `semantic-attributes.json` beside the database, or from
**Admin → Detection → Smart Search → Attribute calibration**, and picks up a new
file without a restart. The file is tied to one model generation and to each
group's prompts: after changing the Smart Search model, calibrate again. The
`attributes` section of `GET /api/semantic-search/status` reports `ready`,
`missing`, `invalid`, `model_mismatch`, `uncalibrated`, `waiting`, `error` or `off`, with
the calibrated attributes grouped for display.

What calibration covers, and therefore what the precision figures describe:

- Person boxes shorter than `--min-crop-height` (48 px by default) are left
  out of the sample. The report records that height and search applies it:
  smaller people, and crops without a usable box, are neither matched nor
  tagged. Every merged run must use the same height.
- Crops labelled "can't tell" or "not a person" are left out of the precision
  estimate, so expect lower precision on crops a person could not judge, and
  on detector false positives labelled `person`.
- `--camera` limits the sample, but thresholds apply to every camera; sample
  all cameras that should use attribute search.
- The threshold is chosen and its precision estimated on the same labels, so
  the reported precision is somewhat optimistic for small samples.

Use **Person attribute filters** in the same settings card to turn the feature
off. Like all Smart Search results, attribute matches are a visual estimate,
not a fact about a person.
