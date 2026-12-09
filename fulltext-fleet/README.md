# Full-Text Fleet Queue

CM — Real Windy City civic records project.

This directory hands the remaining full-text extraction queue to fleet
workers. Work is governed by `WORKER-PROTOCOL.md` (claim-by-commit,
first push wins, 2-hour stale-claim expiry); `SPLIT-PLAN.md` covers
host parallelism.

## The queue

The canonical export (`queue.json`, produced locally by
`queue-export.py`) is 20,388,212 bytes, over the per-push transport
limit, so it is sharded here without changing its schema:

- `queue/queue-001.json` … `queue-014.json` — each a queue export
  object holding a disjoint subset of units. The working queue is the
  union of all shards; unit ids are globally unique and shared with
  the local sweep, so a unit claimed here is the same unit there.
- `QUEUE-INDEX.json` — per-shard unit/document counts, byte sizes and
  sha256 hashes, plus the sha256 of the canonical full export
  (`c6878e566cf8a24eca7fd24f1e4de5d744b04760b5ff34f30ac4558e4ade515b`) for provenance.

Totals at export (2026-12-09T02:27:53.936428+00:00): **647 units /
63,369 documents / 464 hosts** remaining. Units the local sweep
completes or claims drop out of future re-exports; a unit already
claimed under this branch stays claimed (see the protocol, §6).

Claims go in `claims/<unit_id>.json` and results in
`results/<unit_id>/` on this branch, exactly as the protocol states.
