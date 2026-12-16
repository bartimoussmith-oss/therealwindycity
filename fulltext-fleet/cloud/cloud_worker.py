#!/usr/bin/env python3
"""
WO-1 fleet CLOUD worker -- full-text backfill sweep, backup lane.

Adapted from worker.py (windows-unit-01, SHA-256 454e68983ca36da42b...)
with the claim -> process -> return engine unchanged. Implements
WORKER-PROTOCOL.md v1 exactly: claim = commit claims/<unit_id>.json +
push, first commit wins, never force-push; stale claims (>2h, no
receipt) may be superseded; ~1 request/sec/host pacing; 429/403 stops
the whole unit and records the host stop; hash-verify before storing
(sha256, or sha1 for Cheyenne entries); pypdf per-page extraction;
>=40 chars -> store <sha256>.json page-dict; <40 chars -> text_empty;
receipt results/<unit_id>/receipt.json with tallying counts and
per-document sha256+bytes.

What changed versus the Windows worker:
  * Worker name is configurable (--worker / env FLEET_WORKER_NAME,
    default "cloud-01"); Actions lanes use cloud-gh-01..04.
  * Unit source is a units file (--units-file: the remaining-units
    manifest, optionally filtered by --lane) instead of a Windows
    tasks.json assignment; --tasks (WO-1 format) still works.
  * No host-family restriction: the cloud pool is partitioned into
    host-disjoint lanes by the manifest, so lanes never share a host.
  * --max-seconds N: stop starting new units once the budget is spent
    (GitHub Actions jobs are bounded to ~50 minutes).
  * Git transport (--transport):
      git   - commit + push from a local clone (GitHub Actions).
              Auth comes from the checkout's persisted credentials,
              or from a token in the env var named by --token-env
              (default FLEET_GIT_TOKEN): when set, fetch/push use an
              authenticated URL passed on the command line only --
              the token is never written into the repo or .git/config.
      stage - commit locally, never push. The caller publishes the
              claim/results files itself (this VM's interim lane
              pushes via the GitHub connector) and verifies them on
              the branch. Use with --phase claim, then --phase process.
  * Linux paths by default; stdlib + pypdf only, same as the original.
  * Fetch transport patch (2026-12-15): if -- and only if -- the
    urllib download fails with a TLS certificate-verification error
    (this VM's egress proxy presents a chain Python's CA bundle
    rejects for granicus_production_attachments.s3.amazonaws.com:
    "Hostname mismatch"), the fetch falls back to a curl subprocess.
    curl still verifies certificates (system CA store; no -k, no
    --insecure); it merely uses a trust path that works through the
    proxy. The fallback's bytes pass through the identical
    Content-Length completeness check and the unchanged sha256/sha1,
    %PDF, %%EOF and page-count verification in process_document.
    No other failure class uses the fallback, and no certificate
    check is disabled anywhere.

Usage:
    python3 cloud_worker.py --root DIR --repo DIR --units-file FILE
        [--worker NAME] [--lane LANE] [--max-units N] [--max-seconds S]
        [--unit UNIT_ID] [--transport git|stage] [--phase all|claim|process]
        [--branch NAME] [--pace-seconds S] [--dry-run]

Hard rules honoured here: never force-push; never write outside the
clone's claims/ + results/, the out dir, the logs dir; never modify
queue shards or the units file; one fixed User-Agent (never switched
to evade a host stop); 429/403 stops the whole unit immediately.
"""

import argparse
import hashlib
import http.client
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from pypdf import PdfReader
except ImportError:  # pragma: no cover
    PdfReader = None

WORKER_NAME = "cloud-01"
JOB_ID = "wo1-sweep-cloud"
DEFAULT_BRANCH = "cm/fulltext-fleet-queue-20261208"
KNOWN_BAD_UNIT = "cacica__da39a3ee5e6b__p3"
KNOWN_BAD_MSG = KNOWN_BAD_UNIT + ": unworkable (empty host, non-URL locator)"
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/120.0.0.0 Safari/537.36")
# Transport knobs, set from CLI args in main():
#   TRANSPORT "git"   -> commit + push (GitHub Actions lane)
#   TRANSPORT "stage" -> commit locally only; the caller publishes the
#                        files (VM interim lane, via the connector)
#   TOKEN_URL         -> authenticated remote URL for fetch/push, built
#                        from an env token; command-line only, never
#                        written to disk or into .git/config
#   PHASE "claim"     -> claim units only, no processing
#   PHASE "process"   -> process only units already claimed by us
TRANSPORT = "git"
TOKEN_URL = None
PHASE = "all"
DOWNLOAD_TIMEOUT = 120          # seconds, per protocol "generous timeout"
PACE_SECONDS = 1.0              # >= 1 request/sec per host (protocol SS3.1)
STALE_AFTER = timedelta(hours=2)
MIN_TEXT_CHARS = 40
EOF_WINDOW = 2048
BATCH_RECEIPT_LIMIT = 1000      # bytes, hard cap from the package

# ---------------------------------------------------------------- logging

_LOG_FILE = None


def _ts():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg):
    line = "%s %s" % (_ts(), msg)
    print(line, flush=True)
    if _LOG_FILE is not None:
        try:
            with open(_LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except (OSError, UnicodeError):
            pass


def iso_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text):
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None

# ---------------------------------------------------------------- git


def run_git(repo, *args):
    proc = subprocess.run(
        ["git", *args], cwd=str(repo),
        capture_output=True, text=True, timeout=600)
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def _remote_ref():
    """Remote to fetch/push: the token URL when one is configured
    (command-line only, never persisted), else plain 'origin'."""
    return TOKEN_URL if TOKEN_URL else "origin"


def ensure_git_identity(repo):
    """Headless runners have no git identity; set a repo-local one if
    (and only if) none is configured. Local config only."""
    rc, out, _e = run_git(repo, "config", "user.email")
    if rc != 0 or not out:
        run_git(repo, "config", "user.email", "fleet-cloud@localhost")
    rc, out, _e = run_git(repo, "config", "user.name")
    if rc != 0 or not out:
        run_git(repo, "config", "user.name", WORKER_NAME)


def sync_branch(repo, branch):
    """pull --rebase; on failure abort any half-finished rebase.
    Returns True if the tree is in a sane, synced state."""
    rc, _out, err = run_git(repo, "pull", "--rebase", _remote_ref(), branch)
    if rc != 0:
        run_git(repo, "rebase", "--abort")
        log("WARN git pull --rebase failed: %s" % (err.splitlines()[-1] if err else rc))
        return False
    return True


def commit_paths(repo, paths, message):
    """Stage `paths` and commit. Returns True if a commit was created."""
    run_git(repo, "add", "--", *paths)
    rc, _o, _e = run_git(repo, "diff", "--cached", "--quiet")
    if rc == 0:
        return False  # nothing staged
    rc, _o, err = run_git(repo, "commit", "-m", message)
    if rc != 0:
        log("WARN git commit failed (%s): %s" % (message, err))
        return False
    return True


def push(repo, branch):
    rc, _o, err = run_git(repo, "push", _remote_ref(), branch)
    if rc != 0:
        log("push rejected/failed: %s" % (err.splitlines()[-1] if err else rc))
        return False
    return True

# ---------------------------------------------------------------- queue


def load_assignment(tasks_path):
    """Return (unit_ids, allowed_hosts set or None, known_bad_id)."""
    data = json.loads(Path(tasks_path).read_text(encoding="utf-8"))
    orders = data.get("work_orders") or []
    if isinstance(orders, dict):
        orders = list(orders.values())
    wo1 = None
    for order in orders:
        if isinstance(order, dict) and order.get("id") == "WO-1":
            wo1 = order
            break
    if wo1 is None:
        raise ValueError("tasks.json has no WO-1 work order")
    assignment = wo1.get("assignment") or {}
    unit_ids = list(assignment.get("unit_ids") or [])
    hosts = assignment.get("windows_hosts")
    allowed_hosts = {h.lower() for h in hosts} if hosts else None
    known_bad = KNOWN_BAD_UNIT
    kb = assignment.get("known_bad_record")
    if isinstance(kb, dict) and kb.get("unit_id"):
        known_bad = kb["unit_id"]
    elif isinstance(kb, str) and kb:
        known_bad = kb
    return unit_ids, allowed_hosts, known_bad


def load_units_file(units_path, lane=None):
    """Unit source for the cloud pool: the remaining-units manifest.

    Accepts the manifest shape {"units": [{unit_id, lane, ...}, ...]},
    a bare list of unit objects, or a bare list of unit_id strings.
    Returns (unit_ids, None, known_bad): the cloud pool has no
    host-family restriction -- lanes in the manifest are host-disjoint
    by construction, and --lane selects one lane's units in manifest
    order."""
    data = json.loads(Path(units_path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        entries = data.get("units") or []
    elif isinstance(data, list):
        entries = data
    else:
        entries = []
    unit_ids = []
    for entry in entries:
        if isinstance(entry, str):
            uid, entry_lane = entry, None
        elif isinstance(entry, dict):
            uid, entry_lane = entry.get("unit_id"), entry.get("lane")
        else:
            continue
        if not uid:
            continue
        if lane is not None and entry_lane != lane:
            continue
        unit_ids.append(uid)
    return unit_ids, None, KNOWN_BAD_UNIT


def _shard_units(shard_path):
    data = json.loads(Path(shard_path).read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if isinstance(data.get("units"), list):
            return data["units"]
        return [v for v in data.values() if isinstance(v, dict) and "unit_id" in v]
    return []


class QueueIndex:
    """unit_id -> shard path index; full unit records loaded on demand."""

    def __init__(self, repo):
        self.repo = Path(repo)
        self.index = {}
        self._cache_path = None
        self._cache_units = {}
        queue_dir = self.repo / "fulltext-fleet" / "queue"
        shards = sorted(queue_dir.glob("queue-*.json"))
        if not shards:
            raise FileNotFoundError("no queue shards under %s" % queue_dir)
        for shard in shards:
            for unit in _shard_units(shard):
                uid = unit.get("unit_id")
                if uid:
                    self.index[uid] = shard
        log("queue index built: %d units across %d shards"
            % (len(self.index), len(shards)))

    def get_unit(self, unit_id):
        shard = self.index.get(unit_id)
        if shard is None:
            return None
        if shard != self._cache_path:
            self._cache_units = {u.get("unit_id"): u for u in _shard_units(shard)}
            self._cache_path = shard
        return self._cache_units.get(unit_id)

# ---------------------------------------------------------------- download


class HostStop(Exception):
    def __init__(self, code):
        super().__init__("HTTP %d" % code)
        self.code = code


class HttpFailed(Exception):
    """Definitive non-stop HTTP error (e.g. 404). No refetch."""

    def __init__(self, code):
        super().__init__("HTTP %d" % code)
        self.code = code


class TransferFailed(Exception):
    """Network error / truncated transfer. One bounded refetch allowed."""

    def __init__(self, message, partial=b""):
        super().__init__(message)
        self.partial = partial or b""


class CertVerifyFailed(Exception):
    """TLS certificate verification failed in urllib. This class, and
    only this class, triggers the curl fallback in fetch_document."""


def _is_cert_verify_failure(exc):
    reason = getattr(exc, "reason", None)
    if isinstance(reason, ssl.SSLCertVerificationError):
        return True
    return "CERTIFICATE_VERIFY_FAILED" in str(exc)


def fetch_once(url):
    """One download attempt. Returns body bytes on a complete transfer."""
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT,
                      "Accept": "application/pdf,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as resp:
            try:
                body = resp.read()
            except http.client.IncompleteRead as exc:
                raise TransferFailed("incomplete read: %s" % exc,
                                     exc.partial or b"")
            length = resp.headers.get("Content-Length")
            if length is not None:
                try:
                    expected = int(length)
                except (TypeError, ValueError):
                    expected = None
                if expected is not None and expected != len(body):
                    raise TransferFailed(
                        "content-length mismatch: got %d of %d"
                        % (len(body), expected), body)
            return body
    except urllib.error.HTTPError as exc:
        if exc.code in (429, 403):
            raise HostStop(exc.code)
        raise HttpFailed(exc.code)
    except TransferFailed:
        raise
    except urllib.error.URLError as exc:
        if _is_cert_verify_failure(exc):
            raise CertVerifyFailed(str(exc))
        raise TransferFailed(str(exc), b"")
    except (TimeoutError, socket.timeout,
            ConnectionError, http.client.HTTPException, OSError) as exc:
        raise TransferFailed(str(exc), b"")


def fetch_once_curl(url):
    """Fallback download via a curl subprocess. Used ONLY after urllib
    failed with a TLS certificate-verification error (see the header
    patch note). curl verifies certificates against the system CA
    store -- no -k/--insecure anywhere -- and the same completeness
    rule as fetch_once applies: when the response carries a
    Content-Length, the body must match it exactly. Hash, %PDF, %%EOF
    and page-count verification all happen unchanged downstream in
    process_document."""
    with tempfile.TemporaryDirectory() as td:
        body_path = os.path.join(td, "body")
        hdr_path = os.path.join(td, "headers")
        cmd = ["curl", "-sS", "-L",
               "--max-time", str(DOWNLOAD_TIMEOUT),
               "-A", USER_AGENT,
               "-H", "Accept: application/pdf,*/*",
               "-D", hdr_path, "-o", body_path,
               "-w", "%{http_code}", url]
        try:
            proc = subprocess.run(cmd, capture_output=True,
                                  timeout=DOWNLOAD_TIMEOUT + 30)
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise TransferFailed("curl fallback failed: %s" % exc, b"")
        code = (proc.stdout or b"").decode("ascii", "replace").strip()
        if proc.returncode != 0:
            # Transport-level failure. If a status was still printed,
            # honour it (429/403 = host stop, other >=400 = definitive
            # HTTP failure); otherwise it is a transfer failure.
            if code in ("429", "403"):
                raise HostStop(int(code))
            if code.isdigit() and int(code) >= 400:
                raise HttpFailed(int(code))
            err = (proc.stderr or b"").decode("utf-8", "replace").strip()
            raise TransferFailed(
                "curl fallback failed (rc=%d): %s"
                % (proc.returncode, err[:200]), b"")
        if code in ("429", "403"):
            raise HostStop(int(code))
        if code.isdigit() and int(code) >= 400:
            raise HttpFailed(int(code))
        with open(body_path, "rb") as fh:
            body = fh.read()
        # Content-Length completeness, mirroring fetch_once: use the
        # final response block (the -D dump may also hold a proxy
        # CONNECT block and redirect blocks).
        expected = None
        try:
            with open(hdr_path, "rb") as fh:
                dump = fh.read().decode("iso-8859-1")
            for block in dump.replace("\r\n", "\n").split("\n\n"):
                for line in block.split("\n"):
                    if line.lower().startswith("content-length:"):
                        try:
                            expected = int(line.split(":", 1)[1].strip())
                        except ValueError:
                            expected = None
        except OSError:
            expected = None
        if expected is not None and expected != len(body):
            raise TransferFailed(
                "content-length mismatch: got %d of %d"
                % (len(body), expected), body)
        return body


def fetch_document(url, pacer, host):
    """One download attempt: urllib first; on a TLS certificate
    verification failure only, pace again and fall back to curl."""
    try:
        return fetch_once(url)
    except CertVerifyFailed:
        log("cert-verify failure; curl fallback for %s" % url)
        pacer.wait(host)
        return fetch_once_curl(url)

# ---------------------------------------------------------------- process


class Pacer:
    def __init__(self, pace_seconds):
        self.pace = pace_seconds
        self._last = {}

    def wait(self, host):
        now = time.monotonic()
        last = self._last.get(host)
        if last is not None:
            delay = self.pace - (now - last)
            if delay > 0:
                time.sleep(delay)
        self._last[host] = time.monotonic()


def extract_pdf(body):
    """Return (page_texts list). Raises on any completeness failure."""
    if b"%%EOF" not in body[-EOF_WINDOW:]:
        raise ValueError("missing %%EOF within last %d bytes" % EOF_WINDOW)
    if PdfReader is None:
        raise ValueError("pypdf is not installed")
    import io
    reader = PdfReader(io.BytesIO(body))
    parsed = len(reader.pages)
    texts = []
    for page in reader.pages:
        texts.append(page.extract_text() or "")
    if len(texts) != parsed:
        raise ValueError("page count mismatch: extracted %d of %d"
                         % (len(texts), parsed))
    return texts


def _err_text(exc, limit=300):
    """Exception text safe to embed in a receipt entry. str(exc) out of
    pypdf can carry lone surrogates (broken font encodings); embedded raw
    in a receipt, they would make the receipt JSON unwritable as UTF-8
    and kill the unit at write time. Replace anything unencodable."""
    return str(exc).encode("utf-8", "replace").decode(
        "utf-8", "replace")[:limit]


def process_document(doc, host, pacer):
    """Process one queue document.

    Returns (entry, store) where entry is the receipt document dict and
    store is (sha256_name, page_dict) or None. HostStop propagates.
    """
    doc_id = doc.get("id")
    url = doc.get("url") or ""
    if not isinstance(url, str):
        url = str(url)
    q_sha256 = doc.get("sha256")
    q_sha1 = doc.get("sha1")

    # Package rule 3: never fetch a host other than the unit's own.
    url_host = (urllib.parse.urlparse(url).hostname or "").lower()
    if url_host != host.lower():
        raise ValueError("foreign host %r for unit host %r" % (url_host, host))

    # Download, with exactly one bounded refetch on transfer failure
    # (package completeness rule: a mid-transfer failure is a failure
    # even on HTTP 200; content-level failures of a complete, verified
    # transfer are recorded, not refetched -- the bytes are the bytes).
    body = None
    last_partial = b""
    last_error = None
    for _attempt in range(2):
        pacer.wait(host)
        try:
            body = fetch_document(url, pacer, host)
            break
        except HttpFailed as exc:
            # Definitive non-stop HTTP error (404, 410, 500, ...): the
            # server answered, so this is a per-document failure -- not
            # a host stop (only 429/403 are) and not a transfer failure,
            # so the bounded refetch does not apply. Record the failure
            # via the shared download-failed path below and move on to
            # the next document; a unit must never die on one bad fetch.
            last_error = str(exc)
            body = None
            break
        except TransferFailed as exc:
            last_partial = exc.partial
            last_error = str(exc)
            body = None
    if body is None:
        # Download-failed entry. Protocol SS5 makes sha256/bytes mandatory
        # for every entry; for a document that never downloaded we cannot
        # report a hash of downloaded bytes, so we fall back to the
        # queue's sha256 when present, else the hash of whatever partial
        # bytes arrived, else null. (Choice noted per task instructions.)
        if q_sha256:
            sha_field = q_sha256
        elif last_partial:
            sha_field = hashlib.sha256(last_partial).hexdigest()
        else:
            sha_field = None
        return ({"id": doc_id, "sha256": sha_field,
                 "bytes": len(last_partial), "status": "failed",
                 "error": last_error or "download failed"}, None)

    nbytes = len(body)
    got_sha256 = hashlib.sha256(body).hexdigest()

    # Non-PDF first: a body that is not a PDF can never be stored, and
    # protocol SS3.4 names HTML error pages as not_pdf. (If the bytes
    # start with %PDF but hash wrong, that is a mismatch, below.)
    if not body.startswith(b"%PDF"):
        return ({"id": doc_id, "sha256": got_sha256, "bytes": nbytes,
                 "status": "not_pdf"}, None)

    # Verify before anything else (protocol SS3.3).
    if q_sha256:
        if got_sha256 != q_sha256:
            return ({"id": doc_id, "sha256": got_sha256, "bytes": nbytes,
                     "status": "mismatch"}, None)
        out_name = q_sha256
    else:
        # Cheyenne case: verify sha1; the computed sha256 names output.
        if q_sha1 and hashlib.sha1(body).hexdigest() != q_sha1:
            return ({"id": doc_id, "sha256": got_sha256, "bytes": nbytes,
                     "status": "mismatch"}, None)
        out_name = got_sha256

    # Completeness + extraction (package rule 6 / protocol SS3.5).
    try:
        texts = extract_pdf(body)
    except Exception as exc:  # pypdf failure or EOF/page-count failure
        return ({"id": doc_id, "sha256": got_sha256, "bytes": nbytes,
                 "status": "failed", "error": _err_text(exc)}, None)
    total_chars = sum(len(t) for t in texts)
    if total_chars < MIN_TEXT_CHARS:
        return ({"id": doc_id, "sha256": got_sha256, "bytes": nbytes,
                 "status": "text_empty"}, None)
    page_dict = {str(i): t for i, t in enumerate(texts)}
    entry = {"id": doc_id, "sha256": got_sha256, "bytes": nbytes,
             "status": "extracted", "chars": total_chars}
    return entry, (out_name, page_dict)


def process_unit(unit, repo, pacer):
    """Process a claimed unit; write store files + receipt into
    results/<unit_id>/ inside the clone. Returns (receipt, fatal_error).
    fatal_error is a string for unit-level aborts (foreign host)."""
    unit_id = unit["unit_id"]
    host = unit.get("host") or ""
    results_dir = Path(repo) / "results" / unit_id
    results_dir.mkdir(parents=True, exist_ok=True)
    entries = []
    host_stops = []
    fatal = None
    try:
        for doc in unit.get("documents") or []:
            try:
                entry, store = process_document(doc, host, pacer)
            except HostStop as stop:
                # Stop the whole unit NOW. The document that tripped the
                # stop produced no document outcome (no bytes were
                # accepted), so it is omitted along with every
                # unattempted document after it; the stop itself is
                # recorded in host_stops.
                host_stops.append(host)
                log("HOST STOP %s HTTP %d -- unit %s halted with %d of %d "
                    "documents recorded"
                    % (host, stop.code, unit_id, len(entries),
                       len(unit.get("documents") or [])))
                break
            entries.append(entry)
            if store is not None:
                name, page_dict = store
                store_path = results_dir / (name + ".json")
                try:
                    store_path.write_text(
                        json.dumps(page_dict, ensure_ascii=False),
                        encoding="utf-8")
                except (OSError, UnicodeError) as exc:
                    # One document's text must not kill the unit: pypdf
                    # can yield lone surrogates (broken font encodings)
                    # that UTF-8 cannot encode. Demote this entry to
                    # failed and drop any partial store file; counts are
                    # tallied from entries below, so they stay correct.
                    entry["status"] = "failed"
                    entry["error"] = _err_text(
                        "store write failed: %s" % exc)
                    entry.pop("chars", None)
                    try:
                        store_path.unlink()
                    except OSError:
                        pass
                    log("WARN unit %s doc %s: store write failed"
                        % (unit_id, entry.get("id")))
    except ValueError as exc:
        # Foreign-host abort (package rule 3): keep whatever was already
        # processed, omit the rest, surface the error to the batch.
        fatal = "foreign_host:%s:%s" % (unit_id, exc)
        log("ERROR unit %s aborted: %s" % (unit_id, exc))
    counts = {"extracted": 0, "text_empty": 0, "failed": 0, "mismatch": 0}
    for entry in entries:
        if entry["status"] in counts:
            counts[entry["status"]] += 1
    receipt = {
        "unit_id": unit_id,
        "worker": WORKER_NAME,
        "finished_at": iso_now(),
        "extracted": counts["extracted"],
        "text_empty": counts["text_empty"],
        "failed": counts["failed"],
        "mismatches": counts["mismatch"],
        "host_stops": host_stops,
        "documents": entries,
    }
    (results_dir / "receipt.json").write_text(
        json.dumps(receipt, ensure_ascii=False, indent=1), encoding="utf-8")
    return receipt, fatal

# ---------------------------------------------------------------- claim


def claim_unit(repo, branch, unit_id):
    """Attempt the claim for one unit.

    Returns one of: 'done', 'claimed-live', 'race-lost', 'proceed'."""
    results_receipt = Path(repo) / "results" / unit_id / "receipt.json"
    if results_receipt.exists():
        return "done"
    claim_path = Path(repo) / "claims" / (unit_id + ".json")
    if PHASE == "process":
        # Process phase never writes a claim: proceed only on a claim
        # that already names this worker; anything else is not ours.
        if claim_path.exists():
            try:
                existing = json.loads(claim_path.read_text(encoding="utf-8"))
                if existing.get("worker") == WORKER_NAME:
                    return "proceed"
            except (ValueError, OSError):
                pass
        log("unit %s: process phase but no claim by %s on file; skipping"
            % (unit_id, WORKER_NAME))
        return "claimed-live"
    supersedes = None
    if claim_path.exists():
        try:
            existing = json.loads(claim_path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            log("unit %s: unreadable claim file; treating as live" % unit_id)
            return "claimed-live"
        if existing.get("worker") == WORKER_NAME:
            return "proceed"  # our own earlier claim (e.g. after a crash)
        claimed_at = parse_iso(existing.get("claimed_at"))
        if claimed_at is not None and \
                datetime.now(timezone.utc) - claimed_at <= STALE_AFTER:
            return "claimed-live"
        if claimed_at is None:
            return "claimed-live"  # cannot prove staleness; be conservative
        supersedes = existing.get("worker")
    claim = {"worker": WORKER_NAME, "claimed_at": iso_now(),
             "unit_id": unit_id}
    if supersedes:
        claim["supersedes"] = supersedes
    claim_path.parent.mkdir(parents=True, exist_ok=True)
    claim_path.write_text(json.dumps(claim), encoding="utf-8")
    rel = "claims/%s.json" % unit_id
    if not commit_paths(repo, [rel], "claim %s (%s)" % (unit_id, WORKER_NAME)):
        # Nothing committed: file identical to HEAD. If it is ours, proceed.
        try:
            current = json.loads(claim_path.read_text(encoding="utf-8"))
            if current.get("worker") == WORKER_NAME:
                return "proceed"
        except (ValueError, OSError):
            pass
        return "claimed-live"
    if TRANSPORT == "stage":
        # Staged: the claim commit stays local; the caller publishes
        # claims/<unit_id>.json and verifies it on the branch before
        # the process phase runs. Race detection happens at read-back.
        log("unit %s: claim staged locally (transport=stage)%s"
            % (unit_id,
               " (supersedes stale claim by %s)" % supersedes
               if supersedes else ""))
        return "proceed"
    if not push(repo, branch):
        # Race lost (or push broken): drop our local claim commit so the
        # tree returns to the branch state, then skip the unit.
        run_git(repo, "fetch", _remote_ref(), branch)
        run_git(repo, "reset", "--hard", "FETCH_HEAD")
        return "race-lost"
    if supersedes:
        log("unit %s: claimed (superseded stale claim by %s)"
            % (unit_id, supersedes))
    return "proceed"


def return_unit(repo, branch, unit_id):
    """Commit + push results/<unit_id>/. One rebase+retry on rejection;
    on continued failure the local commit is kept and we move on."""
    rel = "results/%s" % unit_id
    committed = commit_paths(repo, [rel],
                             "results %s (%s)" % (unit_id, WORKER_NAME))
    if not committed:
        log("WARN unit %s: nothing to commit under %s" % (unit_id, rel))
        return False
    if TRANSPORT == "stage":
        log("unit %s: results staged locally (transport=stage)" % unit_id)
        return True
    if push(repo, branch):
        return True
    log("unit %s: results push rejected; rebasing and retrying once"
        % unit_id)
    if sync_branch(repo, branch) and push(repo, branch):
        return True
    log("ERROR unit %s: results push failed after retry; "
        "local commit kept, continuing" % unit_id)
    return False

# ---------------------------------------------------------------- batch


class RunStats:
    def __init__(self):
        self.units_completed = 0
        self.documents_fetched = 0
        self.extracted = 0
        self.text_empty = 0
        self.failed = 0
        self.mismatches = 0
        self.host_stops = []
        self.error_codes = []
        self.output_paths = []

    def absorb(self, receipt):
        self.units_completed += 1
        self.documents_fetched += len(receipt["documents"])
        self.extracted += receipt["extracted"]
        self.text_empty += receipt["text_empty"]
        self.failed += receipt["failed"]
        self.mismatches += receipt["mismatches"]
        for host in receipt["host_stops"]:
            if host not in self.host_stops:
                self.host_stops.append(host)
        self.output_paths.append("results/" + receipt["unit_id"])


def write_batch_receipt(out_dir, stats, include_known_bad):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    error_codes = list(stats.error_codes)
    if include_known_bad:
        error_codes.insert(0, KNOWN_BAD_MSG)
    payload = {
        "job_id": JOB_ID,
        "worker": WORKER_NAME,
        "finished_at": iso_now(),
        "units_completed": stats.units_completed,
        "documents_fetched": stats.documents_fetched,
        "extracted": stats.extracted,
        "text_empty": stats.text_empty,
        "failed": stats.failed,
        "mismatches": stats.mismatches,
        "host_stops": stats.host_stops,
        "error_codes": error_codes,
        "output_paths": list(stats.output_paths),
    }
    text = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
    # Hard cap from the package: < 1000 bytes. Per-unit receipts in git
    # carry the full record; if a very long run overflows, drop trailing
    # output_paths (then trailing error_codes) until it fits, and log it.
    trimmed = 0
    while len(text.encode("utf-8")) >= BATCH_RECEIPT_LIMIT and \
            payload["output_paths"]:
        payload["output_paths"].pop()
        trimmed += 1
        text = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
    while len(text.encode("utf-8")) >= BATCH_RECEIPT_LIMIT and \
            len(payload["error_codes"]) > 1:
        payload["error_codes"].pop()
        text = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
    if trimmed:
        log("WARN batch receipt: dropped %d output_paths to fit %d bytes"
            % (trimmed, BATCH_RECEIPT_LIMIT))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = out_dir / ("wo1-sweep-%s-%s.json" % (WORKER_NAME, stamp))
    path.write_text(text, encoding="utf-8")
    log("batch receipt written: %s (%d bytes)" % (path, len(text.encode())))
    return path

# ---------------------------------------------------------------- dry run


def dry_run(tasks_path, repo, unit_ids, known_bad):
    print("DRY RUN -- no network, no git writes")
    assigned = unit_ids
    repo = Path(repo)
    if not (repo / "fulltext-fleet" / "queue").is_dir():
        print("repo clone not found at %s (fulltext-fleet/queue missing)"
              % repo)
        return 2
    index = QueueIndex(repo)
    shown = 0
    for unit_id in unit_ids:
        if shown >= 3:
            break
        if unit_id == known_bad:
            print("%s: KNOWN BAD -- would skip, reported as unworkable"
                  % unit_id)
            shown += 1
            continue
        unit = index.get_unit(unit_id)
        shown += 1
        if unit is None:
            print("%s: NOT FOUND in queue shards -- would skip with error"
                  % unit_id)
            continue
        receipt = repo / "results" / unit_id / "receipt.json"
        claim = repo / "claims" / (unit_id + ".json")
        if receipt.exists():
            state = "receipt exists -- would skip (done)"
        elif claim.exists():
            try:
                c = json.loads(claim.read_text(encoding="utf-8"))
                state = "claim exists (%s @ %s) -- would evaluate staleness" \
                        % (c.get("worker"), c.get("claimed_at"))
            except (ValueError, OSError):
                state = "claim exists (unreadable) -- would skip"
        else:
            state = "would claim, then process"
        print("%s: city=%s host=%s documents=%d -- %s"
              % (unit_id, unit.get("city"), unit.get("host"),
                 unit.get("document_count",
                          len(unit.get("documents") or [])), state))
    print("dry run complete: %d of %d assigned units inspected"
          % (shown, len(assigned)))
    return 0

# ---------------------------------------------------------------- main


def main(argv=None):
    parser = argparse.ArgumentParser(description="WO-1 fleet cloud worker")
    parser.add_argument("--root", default=None,
                        help="base dir (default: env FLEET_ROOT or ~/fleet-cloud)")
    parser.add_argument("--worker", default=None,
                        help="worker name (default: env FLEET_WORKER_NAME "
                             "or cloud-01)")
    parser.add_argument("--units-file", default=None,
                        help="remaining-units manifest (unit source)")
    parser.add_argument("--lane", default=None,
                        help="only units whose manifest lane equals this")
    parser.add_argument("--tasks", default=None,
                        help="WO-1 tasks.json (unit source, alternative)")
    parser.add_argument("--repo", default=None)
    parser.add_argument("--branch", default=DEFAULT_BRANCH)
    parser.add_argument("--out-dir", default=None)
    parser.add_argument("--log-dir", default=None)
    parser.add_argument("--max-units", type=int, default=None)
    parser.add_argument("--max-seconds", type=float, default=None,
                        help="stop starting new units after this many "
                             "seconds (Actions jobs: ~3000)")
    parser.add_argument("--unit", default=None)
    parser.add_argument("--transport", choices=["git", "stage"],
                        default="git")
    parser.add_argument("--phase", choices=["all", "claim", "process"],
                        default="all")
    parser.add_argument("--token-env", default="FLEET_GIT_TOKEN",
                        help="env var holding a git token for fetch/push "
                             "(used via command-line URL only)")
    parser.add_argument("--repo-slug", default="bartimoussmith-oss/therealwindycity",
                        help="owner/repo, for the token URL")
    parser.add_argument("--pace-seconds", type=float, default=PACE_SECONDS,
                        help="per-host pacing (protocol: 1.0; "
                             "lower only for local tests)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    global WORKER_NAME, TRANSPORT, TOKEN_URL, PHASE
    import os
    WORKER_NAME = (args.worker or os.environ.get("FLEET_WORKER_NAME")
                   or WORKER_NAME)
    TRANSPORT = args.transport
    PHASE = args.phase
    token = os.environ.get(args.token_env) if args.token_env else None
    if token:
        TOKEN_URL = ("https://x-access-token:%s@github.com/%s.git"
                     % (token, args.repo_slug))

    root = Path(args.root or os.environ.get("FLEET_ROOT")
                or (Path.home() / "fleet-cloud"))
    repo = Path(args.repo) if args.repo else root / "fleet"
    out_dir = Path(args.out_dir) if args.out_dir else root / "out"
    log_dir = Path(args.log_dir) if args.log_dir else root / "logs"

    # Unit source: manifest first, tasks.json as the fallback.
    try:
        if args.units_file:
            unit_ids, allowed_hosts, known_bad = load_units_file(
                args.units_file, lane=args.lane)
            source_desc = "%s (lane=%s)" % (args.units_file, args.lane)
        elif args.tasks:
            unit_ids, allowed_hosts, known_bad = load_assignment(args.tasks)
            source_desc = args.tasks
        else:
            print("FATAL: give --units-file or --tasks")
            return 2
    except Exception as exc:
        print("FATAL cannot load unit source: %s" % exc)
        return 2

    if args.dry_run:
        return dry_run(args.tasks, repo, unit_ids, known_bad)

    if PdfReader is None:
        print("FATAL pypdf is not installed")
        return 2
    if not (repo / ".git").exists():
        print("FATAL repo clone not found at %s" % repo)
        return 2

    log_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    global _LOG_FILE
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    _LOG_FILE = log_dir / ("worker-%s.log" % stamp)

    if args.unit:
        if args.unit == known_bad:
            log("unit %s is the known-bad record; refusing" % args.unit)
            return 2
        if args.unit not in unit_ids:
            log("unit %s is not in the unit source; refusing" % args.unit)
            return 2
        targets = [args.unit]
    else:
        targets = list(unit_ids)

    # The known-bad unit is reported once, in the FIRST batch receipt
    # this worker ever writes (i.e. when the out dir holds none yet).
    first_receipt = not any(out_dir.glob("wo1-sweep-*.json"))

    log("run start: worker=%s targets=%d repo=%s branch=%s transport=%s "
        "phase=%s source=%s"
        % (WORKER_NAME, len(targets), repo, args.branch, TRANSPORT,
           PHASE, source_desc))
    ensure_git_identity(repo)
    index = QueueIndex(repo)
    pacer = Pacer(max(0.0, args.pace_seconds))
    stats = RunStats()
    claimed_count = 0
    started = time.monotonic()
    sync_branch(repo, args.branch)

    try:
        for unit_id in targets:
            done_units = claimed_count if PHASE == "claim" \
                else stats.units_completed
            if args.max_units is not None and done_units >= args.max_units:
                log("--max-units %d reached" % args.max_units)
                break
            if args.max_seconds is not None and \
                    time.monotonic() - started > args.max_seconds:
                log("--max-seconds %.0f reached; stopping before unit %s"
                    % (args.max_seconds, unit_id))
                break
            if unit_id == known_bad:
                log("skipping known-bad unit %s (unworkable)" % unit_id)
                continue
            unit = index.get_unit(unit_id)
            if unit is None:
                log("ERROR unit %s in unit source but not in queue shards"
                    % unit_id)
                stats.error_codes.append("unit_not_in_shards:%s" % unit_id)
                continue
            host = (unit.get("host") or "").lower()
            if allowed_hosts is not None and host not in allowed_hosts:
                log("ERROR unit %s host %r outside assigned families; "
                    "skipping" % (unit_id, host))
                stats.error_codes.append("host_out_of_family:%s" % unit_id)
                continue
            log("unit %s: sync + claim (city=%s host=%s docs=%s)"
                % (unit_id, unit.get("city"), unit.get("host"),
                   unit.get("document_count")))
            sync_branch(repo, args.branch)
            verdict = claim_unit(repo, args.branch, unit_id)
            if verdict == "done":
                log("unit %s: already done (receipt present); skipping"
                    % unit_id)
                continue
            if verdict == "claimed-live":
                log("unit %s: live claim by another worker; skipping"
                    % unit_id)
                continue
            if verdict == "race-lost":
                log("unit %s: claim race lost; skipping" % unit_id)
                continue
            if PHASE == "claim":
                claimed_count += 1
                log("unit %s: claim phase complete" % unit_id)
                continue
            log("unit %s: claimed; processing" % unit_id)
            receipt, fatal = process_unit(unit, repo, pacer)
            if fatal:
                stats.error_codes.append(fatal)
            pushed = return_unit(repo, args.branch, unit_id)
            if not pushed:
                stats.error_codes.append("push_failed:%s" % unit_id)
            stats.absorb(receipt)
            log("unit %s: finished extracted=%d text_empty=%d failed=%d "
                "mismatches=%d host_stops=%s pushed=%s"
                % (unit_id, receipt["extracted"], receipt["text_empty"],
                   receipt["failed"], receipt["mismatches"],
                   receipt["host_stops"], pushed))
    except KeyboardInterrupt:
        log("INTERRUPTED (KeyboardInterrupt) -- flushing batch receipt")
    finally:
        write_batch_receipt(out_dir, stats, include_known_bad=first_receipt)
        log("run end: units_completed=%d documents=%d extracted=%d "
            "text_empty=%d failed=%d mismatches=%d"
            % (stats.units_completed, stats.documents_fetched,
               stats.extracted, stats.text_empty, stats.failed,
               stats.mismatches))
    return 0


if __name__ == "__main__":
    sys.exit(main())
