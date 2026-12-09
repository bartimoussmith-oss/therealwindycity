# Split Plan — Fleet Distribution of the Full-Text Backfill

2026-12-06 · Numbers from the live export (`queue-export.py`,
2026-12-07T05:30Z) against the running sweep's plan (708 units /
74,525 documents, built 2026-12-07T05:05Z). Re-running the export
refreshes every figure here; the queue shrinks as the local sweep and
the fleet complete units.

## The remaining queue

| | |
|---|---|
| Units remaining | **697** of 708 |
| Documents remaining | **72,097** of 74,525 |
| Distinct hosts | **481** |
| Excluded: locally complete | 1 unit |
| Excluded: locally in progress | 10 units (their documents are the local sweep's) |

By phase: Wyoming national cities 2,635 docs / 13 units · Cheyenne
remainder 4,946 / 27 · national backlog 64,516 / 657.

## Where the documents actually are

Top hosts in the remaining queue:

| Host | Docs | Units |
|---|---:|---:|
| legistar2.granicus.com | 4,662 | 22 |
| raw.githubusercontent.com | 3,630 | 15 |
| legistar.granicus.com | 3,316 | 19 |
| legistar1.granicus.com | 2,246 | 17 |
| mcallentx.api.civicclerk.com | 1,226 | 5 |
| franklintn.legistar1.com | 1,216 | 5 |
| sandyutah.legistar1.com | 1,171 | 5 |
| arapahoe.legistar1.com | 1,054 | 5 |
| www.grwyo.org (Green River) | 996 | 4 |
| web.archive.org | 936 | 5 |

The long tail is the opportunity: **481 hosts**, most holding a few
hundred documents at most. The Granicus/Legistar family as a whole —
107 hosts whose names contain `granicus` or `legistar` — holds
**30,302 documents in 212 units, 42% of everything remaining.**

## The natural split

**Distinct hosts parallelize for free.** The politeness rule is
~1 request/second/host. The local sweep enforces that globally on one
machine, which makes it the bottleneck for the whole corpus: a worker
fleet where each worker takes units on *different* hosts multiplies
total throughput by the number of workers while every host still sees
exactly ~1 req/sec — identical politeness, more parallelism. With 481
hosts and 697 units, the first several dozen workers never need to
share a host at all. Recommended assignment: **one host per worker at
a time**, units in queue order (Wyoming phases first).

**Same-host splits multiply that host's rate — the flagged
exception.** Splitting one host's units across *k* workers makes that
host see ~*k* req/sec. That is sometimes the right trade (the host is
a big CDN-backed platform), but it is a deliberate decision, not a
default. The three queues where it matters, at a strict 1 req/sec
single-worker pace:

| Host | Docs | Floor at 1 req/s, 1 worker |
|---|---:|---:|
| legistar2.granicus.com | 4,662 | ≈ 78 min of pure pacing |
| legistar.granicus.com | 3,316 | ≈ 55 min |
| legistar1.granicus.com | 2,246 | ≈ 37 min |

Combined: 10,224 documents / 58 units. Granicus hosts are commercial
meeting-platform infrastructure built for public document traffic, and
the standing robots ruling for this ecosystem is allow-all with pacing
as the politeness mechanism — but the pacing multiple is Charles's
call per host family. `raw.githubusercontent.com` (3,630 docs) is
GitHub's CDN and the least sensitive of the big queues. Until a
multiple is approved, assign each of the big three to exactly one
worker.

## Distribution channels (Charles's decision — nothing pushed)

The queue + claims + results flow needs one shared git branch.
`queue.json` is ~23 MB (it can be split per phase for transport if a
channel prefers smaller files); results are many small JSON files.
Two candidate channels:

1. **Fleet repo — `bartimoussmith-oss/therealwindycity`, new branch
   (e.g. `cm/fulltext-fleet-queue`).** Recommended primary. This repo
   is already the automation centre (meeting-watch, harvesters,
   civic-cycle run there), so fleet workers already have it cloned and
   credentialed; claims-as-commits work natively; intake pulls results
   from the same place. Push-files' ≤2 MiB batch limit does not bind
   workers committing with real git.
2. **Private dispatch vault — `therealwindycity/cm-private-dispatch-vault`,
   branch `cm/dispatch-20261205`.** The established private channel for
   Charles's external fleet, with an inbox/outbox convention the queue
   could ride. **Blocker: its heartbeat has been stale since Dec 5,
   23:02 MST** — the penguin vault machine appears asleep/off, so this
   channel cannot carry work until it wakes. Viable as the private
   mirror once live; not viable as tonight's primary.

Either way, the flow is identical: publish `queue.json` +
`WORKER-PROTOCOL.md` to the branch → workers claim and return per the
protocol → local `intake.py` validates and merges → the running
publisher picks merged files up automatically.

## Operating notes

- The local sweep keeps running throughout. Its claimed units are
  excluded from every export, and re-exports drop fleet-claimed work
  only via the sweep's own progress — a unit claimed in the fleet repo
  should also be treated as taken by any second fleet worker through
  the claim files, not through the export.
- One honest caveat: the publisher marks a city `complete` in the
  live manifest from the *local sweep's* unit states. Fleet-merged
  text publishes immediately (coverage counts come from store-file
  presence), but a city finished entirely by the fleet will not flip
  its `complete` flag until the local sweep's state catches up or the
  flag logic is extended to read the intake ledger. Counts are never
  wrong; only the flag can lag.
- Projected effect, for scale: the local sweep measured ~54.5
  docs/min in its first batch (a 12–30 h horizon for the backlog).
  Ten fleet workers on distinct hosts at the same per-host politeness
  compress the long tail roughly tenfold; the big Granicus queues,
  held to one worker each, become the critical path at ~2–3 h.
