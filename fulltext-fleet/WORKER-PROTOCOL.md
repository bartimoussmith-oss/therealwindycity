# Fleet Worker Protocol — Full-Text Backfill Sweep

Version 1 · 2026-12-06 · Companion to `queue.json` (produced by
`queue-export.py`) and `intake.py` (the local validator/merger).

The full-text sweep converts the indexed document corpus (74,525
documents) to extracted text. The local sweep is running; this protocol
lets external workers take whole units of the remaining queue in
parallel. The store is **content-addressed**: a document's text lives
in a file named by the sha256 of the PDF it was extracted from. That
property is what makes untrusted distributed work safe — see §5.

## 1. The queue

`queue.json` is a manifest of units. Each unit is ≤250 documents, all
from one city on one host:

```json
{"unit_id": "cocwy__6044b5290e72__p1__c0", "city": "cocwy",
 "host": "www.casperwy.gov", "phase": 1, "document_count": 137,
 "documents": [{"id": "<doc key>", "url": "https://…",
                "sha256": "<index hash or null>",
                "sha1": "<index hash, Cheyenne only>"}]}
```

- `sha256` is the hash recorded in the document index when the
  document was collected. It is the verification anchor for your work.
- Cheyenne documents (`city: "cheyenne"`, phase 0/2) carry `sha256:
  null` and a `sha1` instead — the Cheyenne index predates sha256
  indexing. §3 covers that case.
- Unit ids are stable and shared with the local sweep: one unit, one
  owner, ever.

## 2. CLAIM — first commit wins

Claims live in the distribution repo/branch alongside the queue:

1. Before starting, sync the branch and check `claims/<unit_id>.json`
   and `results/<unit_id>/` — if either exists and the claim is not
   stale (below), the unit is taken. Do not start it.
2. To claim, commit exactly one file, `claims/<unit_id>.json`:

   ```json
   {"worker": "<your stable worker name>", "claimed_at": "<UTC ISO-8601>",
    "unit_id": "<unit_id>"}
   ```

3. Push. **If the push is rejected, you lost the race** — someone else's
   claim landed first. Pick another unit. Never force-push, never
   overwrite a live claim.
4. **Stale claims expire after 2 hours.** If `claimed_at` is more than
   2 hours old and no `results/<unit_id>/receipt.json` exists, the unit
   is claimable again: replace the claim file in a new commit, adding
   `"supersedes": "<previous worker>"`. An expired claim with a
   returned receipt is not stale — the work is done, move on.

## 3. PROCESS — download, verify, extract

For each document in the unit, in order:

1. **Pace:** at most ~1 request/second **per host, per worker**. (The
   local sweep enforces 1/sec globally on its machine; the fleet rule
   is per worker — see SPLIT-PLAN.md for what that means on shared
   hosts.)
2. **Download** the `url` with curl (follow redirects, generous
   timeout). Record the byte count.
3. **Verify before anything else:**
   - If the queue entry has a `sha256`: hash the downloaded bytes. If
     it does **not** equal the queue `sha256`, the document is a
     **mismatch**: record it, store nothing, move on. Never store text
     under a name the bytes didn't earn.
   - Cheyenne entries (`sha256: null`): verify the **sha1** of the
     bytes against the queue `sha1` (mismatch rule is the same), then
     compute the sha256 — that computed hash names the output.
4. **Non-PDF** responses (HTML error pages, etc.): record `not_pdf`,
   store nothing.
5. **Extract** with pypdf: one text string per page, in page order.
   - Total extracted text **≥ 40 characters**: write the store file
     (§4).
   - Total **< 40 characters** (scanned-image PDFs): record
     `text_empty`, store nothing. Do not OCR; that is a later stage.
   - pypdf failure: record `failed` with the error.
6. **Host stops:** on HTTP 429 or 403 from the unit's host, **stop the
   whole unit**, record the host in the receipt's `host_stops`, mark
   unprocessed documents as not attempted (omit them from the
   receipt's document list), and return the partial result. Do not
   retry through a stop, do not switch user agents to evade one.

## 4. Store file shape

One file per extracted document, named `<sha256>.json`, containing the
page-dict — page number as a string key, page text as the value:

```json
{"0": "first page text…", "1": "second page text…"}
```

Exactly this shape (it is the shape the readers and the MCP consume).
No metadata wrappers, no extra keys, UTF-8 JSON.

## 5. RETURN — and the trust rule

Commit to the same branch, under `results/<unit_id>/`:

- every store file you produced (`<sha256>.json`), and
- one `receipt.json`:

```json
{"unit_id": "<unit_id>", "worker": "<your worker name>",
 "finished_at": "<UTC ISO-8601>",
 "extracted": 0, "text_empty": 0, "failed": 0, "mismatches": 0,
 "host_stops": [],
 "documents": [
   {"id": "<doc key>", "sha256": "<hash of the bytes you downloaded>",
    "bytes": 0, "status": "extracted", "chars": 0},
   {"id": "<doc key>", "sha256": "<hash of the bytes you downloaded>",
    "bytes": 0, "status": "mismatch"}
 ]}
```

- `status` per document is one of `extracted`, `text_empty`, `failed`,
  `mismatch`, `not_pdf`. The four counts must equal the tallies of the
  document list (with `mismatches` counting `mismatch` entries).
- Per-document `sha256` and `bytes` are **mandatory for every entry**,
  including mismatches and failures-that-downloaded.

**The trust rule.** Returned files are untrusted until local intake
validates them. The validation is cryptographic, not reputational: the
queue's `sha256` came from the document index when the document was
originally collected, so a worker reporting text for a document whose
downloaded bytes hash to the index value has provably processed the
right file — and the store file's name is that same hash. Intake
(`intake.py`) checks, for every returned document: the receipt hash
against the plan, the store filename against that hash, and the store
file's shape and minimum length, before anything merges. It may also
spot-check by re-downloading a sample and requiring byte-identical
re-extraction. Returns that fail are quarantined with reasons, never
merged. A worker that returns sloppy receipts costs itself the unit —
counts that disagree with the document list quarantine the whole
return.

## 6. Hard rules

- One worker per unit; claims are the only coordination mechanism.
- Never modify `queue.json`, another worker's claim, or another
  worker's results.
- Mismatches and failures are data, not embarrassments: report them
  exactly. The local side retries failures on its own schedule.
- If the queue is re-exported while you work, your claimed unit stays
  yours — re-exports only drop units nobody has claimed locally.
