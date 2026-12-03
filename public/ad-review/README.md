# The Screening Room

A browsable player for the 100 generated review drafts. These are sequential short excerpts from nine local recordings, **not** complete coverage of all 2026 meetings. Captions and context require human review. The page links each draft to its full meeting and links to the candidate Internet Archive source index.

For a local/agent preview from the repository root:

```sh
python3 tools/publish_ad_review.py --out .cache/screening
python3 tools/serve_ad_review.py --directory .cache/screening/ad-review --port 8000
```

The server supports byte-range requests for seeking. The Pages workflow copies this page, thumbnails, catalog and all 100 MP4s to `_site/ad-review/` **when the workflow runs on main**. A branch push alone does not deploy to the permanent Pages site. See `.github/workflows/ai-record-pages.yml`.

Run `python3 -m unittest discover -s tools -p 'test_publish_ad_review.py' -v` and `node --check public/ad-review/app.js` for basic validation.
