# Forensic visual search

How **Find similar** works: starting from an object in an incident, or an area of a recorded frame, and finding other incidents that look alike. It supports the guide pages [Search](guide/search.md) and [Timeline](guide/timeline.md#find-similar). The Smart Search index it searches is described in [Smart Search](semantic-search.md).

Results are ranked visual similarity, not proof of identity. The interface labels them as matches and similarity, never as the same person or vehicle.

## Entry points

| Where | What is searched | Index |
| --- | --- | --- |
| **Search** page, text | A description | Smart Search image and crop index |
| Incident page, **Find similar** on an object | That object's crop; for a person or vehicle, also its appearance (ReID) track | Smart Search index, plus the appearance index |
| Timeline, **Find similar** on a frame | A box drawn on the exact frame at the playhead | Smart Search index |

The indexes cover incident snapshots and object crops. Continuous recordings are not indexed frame by frame, so a frame search finds incidents that look like the selected area, not every recorded moment.

All entry points need Smart Search to be enabled and ready. The Timeline button stays disabled, with the reason, until it is.

## Object Find similar (incident page)

- For a person or vehicle, the appearance index is queried first, for the object's track within 24 hours either side of the incident on any camera. Only matches the appearance model calls visually similar are kept; they are tagged **Appearance**.
- The object's crop is then searched in the Smart Search index (16 results), excluding the anchor incident. Those hits are tagged **Visual**.
- Appearance hits rank first and visual hits fill the remaining places. Scores from the two indexes are never combined.
- `object_index` is the position among the snapshot-visible labelled detections of the event, the same order Smart Search indexing uses.

## Frame Find similar (Timeline)

1. The player freezes the exact frame (`preview.jpg?exact=true`, 1280 pixels wide) at the playhead.
2. The user draws a box; the crop is previewed before searching.
3. The box, as fractions of that image, is sent to `POST /api/semantic-search/visual-frame` (24 results).
4. Results open a trail on the Timeline: each hit can be opened, and the previous and next arrows step through them across cameras and days.

## Search window

Image searches start with the period Smart Search scores from memory (**Fast search days**, default 30). When older vectors exist, the Timeline offers **Search further back**, which searches the time before that window and shows the expected extra time. If the anchor itself is older than the window, the whole history is searched at once. See [Smart Search](semantic-search.md#search-speed-and-memory).

## Timeline trail links

Find similar links to the Timeline carry `camera`, `at`, `event`, `trail` (the ordered result event ids) and `query_mode` (`appearance` or `visual`). The hit details for the trail are kept in the browser's session storage.

## API

### Visual search from an incident object

`POST /api/semantic-search/visual`

```json
{
  "event_id": 123,
  "object_index": 0,
  "camera_ids": [],
  "object_labels": [],
  "start_at": "",
  "end_at": "",
  "limit": 50,
  "minimum_score": -1.0,
  "source_kinds": [],
  "exclude_anchor": true
}
```

### Visual search from a recording frame

`POST /api/semantic-search/visual-frame`

```json
{
  "camera_id": "front-door",
  "epoch": 1787846400.125,
  "source": "main",
  "x": 0.2,
  "y": 0.15,
  "width": 0.35,
  "height": 0.6,
  "camera_ids": [],
  "object_labels": [],
  "start_at": "",
  "end_at": "",
  "limit": 50,
  "minimum_score": -1.0,
  "source_kinds": [],
  "exclude_event_id": null
}
```

`source` is `main` or `live`. The crop is in fractions of the 1280-pixel-wide exact preview of that time, and the recording must cover `epoch`. Both visual endpoints return `query_mode: "visual"` and the same hydrated result shape as text Smart Search: the event, the matched evidence (`source_kind`, `bbox`, `object_label`), score, `match_strength`, and a Timeline link. `limit` is 1 to 500 and is further capped by `semantic_search.max_results` (default 100).

### Appearance matches

`GET /api/events/{event_id}/appearance-matches?track_id=2&hours=24&limit=12&cross_camera_only=false`

`hours` is the window either side of the event (0.25 to 720), `limit` 1 to 100, and `cross_camera_only` defaults to `true`.

### Access

The three visual searches and the appearance lookup are read-only and need the `read` scope. See [HTTP API](http-api.md).

## Storage and scale

Embeddings are stored in SQLite, which also decides retention and filters by camera, label and time. Scoring is exact (NumPy), with recent vectors held in memory. There is no approximate-nearest-neighbour index; SQLite remains the record of which evidence can be searched.
