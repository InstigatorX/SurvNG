# Documentation layout and style

SurvNG's documentation has three layers. Put each fact in exactly one of them
and link to it from the others.

| Layer | Where | Reader | Served in the app |
| --- | --- | --- | --- |
| User guide | `docs/guide/*.md` | Someone running cameras at home or in a small business. Not an engineer. | `/help/<page>` (pages listed in `GUIDE_PAGES` in `survng/app/help_docs.py`) |
| Technical addendum | `docs/*.md` (top level only) | An administrator or integrator who wants settings, limits, APIs and how things work inside. | `/help/reference/<page>`, indexed by `docs/guide/addendum.md` |
| Engineering records | `docs/engineering/` | SurvNG developers: designs, audits, reviews, plans, benchmarks. | Not served |

Install instructions live at the repository root (`README.install*`) and in
`docker/README.md`; `README.md` is a short front page that links to all of the
above. `VIDEO_PIPELINE.md` is the developer's end-to-end pipeline reference.
`CHANGELOG.md` records what changed; the guide and addendum describe only what
is true now.

## User guide pages

- Open with one or two sentences: what the page is for.
- Then short sections: what you see, how to do the common tasks (numbered
  steps), tips, and a **More detail** line linking the addendum.
- Plain words, short sentences, second person ("you"). Explain a term the
  first time it appears or link [Concepts](../guide/concepts.md).
- Name buttons, tabs and fields in **bold**, exactly as the interface
  labels them. Check the label in `frontend/src` before writing it.
- Describe what the user sees and does, not how SurvNG does it inside.
- Leave out: configuration keys, JSON, API fields, environment variables,
  database or queue terms, model internals, timing constants that the
  interface does not show, and history ("used to", "now", "no longer").
  Those belong in the addendum, or in the changelog.
- Aim for 30–80 lines per page. Split a page before it passes ~120.

## Addendum pages

- Start with a short paragraph saying what the page covers and which guide
  page it supports.
- Prefer tables for settings: interface label, configuration key, default,
  meaning.
- Describe current behaviour only. Delete superseded behaviour rather than
  annotating it.
- Keep a fact in one page and link to it from others.

## Markdown the in-app help can render

`survng/app/help_docs.py` renders a small subset. Stay inside it:

- Headings `#`, `##`, `###`; paragraphs; `**bold**`; `` `code` ``; links.
- Flat `-` and `1.` lists. No nested lists.
- Tables with a header row.
- Fenced code blocks.
- An image alone on its line: `![Caption](images/name.png)`. Images live in
  `docs/guide/images/`.
- No italics, block quotes, HTML or footnotes: they show as literal text.
- Links: a guide page as `live.md` or `live.md#section`; an addendum page as
  `../storage.md` or `../storage.md#section` from the guide; another addendum
  page as `storage.md` from the addendum. Links into `docs/engineering/` or
  outside `docs/` work on GitHub but not in the app.
