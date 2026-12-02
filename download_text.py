"""
download_text.py -- retrieve the document text for the MOP2026 dataset from the
CourtListener RECAP API.

    python download_text.py             fetch document text (resumable)
    python download_text.py --assemble  write the completed CSV

See README.md.
"""

from __future__ import annotations

import argparse
import configparser
import csv
import sys
import time
from collections import Counter, deque
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "config.ini"
INPUT_CSV = HERE / "MOP2026_dataset_noText.csv"
OUTPUT_CSV = HERE / "MOP2026_dataset.csv"

CACHE_DIR = HERE / "cache"
TEXT_DIR = CACHE_DIR / "text"
LEDGER = CACHE_DIR / "ledger.csv"
CALL_LOG = CACHE_DIR / "api_calls.log"

API_URL = "https://www.courtlistener.com/api/rest/v4/recap-documents/"
ROLES = ("motion", "response")          # motions are fetched first, then responses

# Markers so an empty text cell in the assembled CSV is never ambiguous.
MARK_NO_TEXT = "[NO_TEXT]"              # document found, but RECAP holds no text
MARK_NOT_IN_RECAP = "[NOT_IN_RECAP]"    # id not returned by the API
MARK_NOT_FETCHED = "[NOT_FETCHED]"      # not attempted yet, or last attempt failed

SETTLED = {"ok", "no_text", "not_returned"}   # never re-requested; "error" is retried

# The longest documents exceed the default csv field limit.
csv.field_size_limit(2 ** 31 - 1)


class DailyCapReached(RuntimeError):
    """The per-day call cap is used up -- stop and resume tomorrow."""


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def load_config():
    if not CONFIG.exists():
        sys.exit(f"Missing config file: {CONFIG.name}")

    cfg = configparser.ConfigParser()
    cfg.read(CONFIG, encoding="utf-8")

    token = cfg.get("api", "api_token", fallback="").strip()
    if not token:
        sys.exit(f"No API token. Add yours to [api] api_token in {CONFIG.name}.")

    return {
        "token": token,
        "per_minute": cfg.getint("limits", "per_minute", fallback=5),
        "per_hour": cfg.getint("limits", "per_hour", fallback=50),
        "per_day": cfg.getint("limits", "per_day", fallback=125),
        "batch": cfg.getint("limits", "batch", fallback=15),
        "timeout": cfg.getint("limits", "timeout", fallback=90),
        "jurix_only": cfg.getboolean("filter", "jurix_only", fallback=False),
    }


# ---------------------------------------------------------------------------
# Dataset + cache
# ---------------------------------------------------------------------------
def read_rows():
    """Read the dataset. Everything stays a string so leading zeros survive."""
    if not INPUT_CSV.exists():
        sys.exit(f"Missing dataset: {INPUT_CSV.name}")
    with INPUT_CSV.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        return reader.fieldnames, list(reader)


def wanted_ids(rows):
    """All motion pacer_doc_ids, then all response ids, deduplicated."""
    ids, seen, bad = [], set(), []
    for role in ROLES:
        for row in rows:
            pid = (row[f"{role}_pacer_doc_id"] or "").strip()
            if not pid or pid in seen:
                continue
            seen.add(pid)
            (ids if pid.isdigit() else bad).append(pid)
    return ids, bad


def read_ledger():
    """Map pacer_doc_id -> latest status."""
    if not LEDGER.exists():
        return {}
    with LEDGER.open(newline="", encoding="utf-8") as fh:
        return {r["pacer_doc_id"]: r["status"] for r in csv.DictReader(fh)}


def record(pid, status, text=""):
    """Cache the text (if any), then append the ledger line."""
    if text:
        tmp = TEXT_DIR / f"{pid}.tmp"
        with tmp.open("w", encoding="utf-8", newline="") as fh:   # keep line endings as sent
            fh.write(text)
        tmp.replace(TEXT_DIR / f"{pid}.txt")

    new = not LEDGER.exists()
    with LEDGER.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        if new:
            writer.writerow(["pacer_doc_id", "status", "chars", "words", "fetched_at"])
        writer.writerow([pid, status, len(text), len(text.split()),
                         time.strftime("%Y-%m-%d %H:%M:%S")])


def read_text(pid):
    path = TEXT_DIR / f"{pid}.txt"
    if not path.exists():
        return ""
    with path.open(encoding="utf-8", newline="") as fh:
        return fh.read()


# ---------------------------------------------------------------------------
# Rate-limited API access
# ---------------------------------------------------------------------------
class RateLimiter:
    """Sliding-window caps. Minute and hour caps wait; the day cap stops the run."""

    def __init__(self, per_minute, per_hour, per_day):
        self.caps = {60: per_minute, 3600: per_hour, 86400: per_day}
        self.calls = deque(sorted(self._previous_calls()))

    def _previous_calls(self):
        """Earlier runs count too, so the day cap survives a restart."""
        if not CALL_LOG.exists():
            return []
        cutoff = time.time() - 86400
        out = []
        for line in CALL_LOG.read_text(encoding="utf-8").split():
            try:
                ts = float(line)
            except ValueError:
                continue
            if ts >= cutoff:
                out.append(ts)
        return out

    def acquire(self):
        while True:
            now = time.time()
            while self.calls and self.calls[0] < now - 86400:
                self.calls.popleft()

            within = {w: [t for t in self.calls if t >= now - w] for w in self.caps}

            if len(within[86400]) >= self.caps[86400]:
                hours = (within[86400][0] + 86400 - now) / 3600
                raise DailyCapReached(
                    f"daily cap of {self.caps[86400]} calls reached; "
                    f"the next call slot frees in about {hours:.1f} hours")

            wait = max((within[w][0] + w - now if len(within[w]) >= self.caps[w] else 0)
                       for w in (60, 3600))
            if wait <= 0:
                break
            print(f"  rate limit reached -- waiting {wait:.0f}s", flush=True)
            time.sleep(wait + 0.1)

        stamp = time.time()
        self.calls.append(stamp)
        with CALL_LOG.open("a", encoding="utf-8") as fh:
            fh.write(f"{stamp:.0f}\n")


def request_json(session, url, params, timeout, retries=4):
    """One GET, retrying on 429 / 5xx / network errors."""
    delay, last = 5.0, "unknown error"
    for _ in range(retries):
        try:
            r = session.get(url, params=params, timeout=timeout)
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", 60))
                print(f"  server rate limit -- waiting {wait}s", flush=True)
                time.sleep(wait)
                continue
            if r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                time.sleep(delay)
                delay *= 2
                continue
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as exc:
            last = str(exc)
            time.sleep(delay)
            delay *= 2
    raise RuntimeError(last)


def fetch_batch(session, limiter, ids, timeout):
    """Request one batch of ids, following pagination."""
    docs = []
    url, params = API_URL, {"pacer_doc_id__in": ",".join(ids)}
    while url:
        limiter.acquire()
        data = request_json(session, url, params, timeout)
        docs.extend(data.get("results", []))
        url, params = data.get("next"), None
    return docs


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------
def run_fetch():
    cfg = load_config()
    TEXT_DIR.mkdir(parents=True, exist_ok=True)

    _, rows = read_rows()
    if cfg["jurix_only"]:                       # optional: only rows with in_jurix == "Yes"
        rows = [r for r in rows if (r.get("in_jurix") or "").strip().lower() == "yes"]
        print(f"\njurix_only is on -- restricting to {len(rows)} in_jurix rows")
    ids, bad = wanted_ids(rows)
    ledger = read_ledger()
    todo = [i for i in ids if ledger.get(i) not in SETTLED]
    batches = [todo[i:i + cfg["batch"]] for i in range(0, len(todo), cfg["batch"])]

    print(f"\nMOP2026 document text download")
    print(f"  documents in dataset : {len(ids)}")
    print(f"  already attempted    : {len(ids) - len(todo)}")
    print(f"  to fetch this run    : {len(todo)} in {len(batches)} API calls")
    if bad:
        print(f"  WARNING: {len(bad)} unusable pacer_doc_id(s) in the CSV -- "
              f"has it been re-saved by a spreadsheet program? e.g. {bad[:3]}")
    print()

    if not batches:
        print("Nothing to fetch.")
        report(ids, read_ledger(), None)
        return

    session = requests.Session()
    session.headers.update({"Authorization": f"Token {cfg['token']}",
                            "User-Agent": "mop2026-downloader/1.0"})
    limiter = RateLimiter(cfg["per_minute"], cfg["per_hour"], cfg["per_day"])

    halt = None
    for n, chunk in enumerate(batches, start=1):
        try:
            docs = fetch_batch(session, limiter, chunk, cfg["timeout"])
        except DailyCapReached as exc:
            halt = str(exc)
            break
        except KeyboardInterrupt:
            halt = "interrupted"
            break
        except Exception as exc:                     # retried on the next run
            for pid in chunk:
                record(pid, "error")
            print(f"[{n}/{len(batches)}] failed: {exc}", flush=True)
            continue

        # If an id comes back more than once (attachments), keep the longest text.
        best = {}
        for doc in docs:
            pid = str(doc.get("pacer_doc_id") or "").strip()
            text = doc.get("plain_text") or ""
            if pid and len(text) >= len(best.get(pid, "")):
                best[pid] = text

        got = 0
        for pid in chunk:
            text = best.get(pid)
            if text is None:
                record(pid, "not_returned")
            elif not text.strip():
                record(pid, "no_text")
            else:
                record(pid, "ok", text)
                got += 1

        print(f"[{n}/{len(batches)}] {len(chunk)} ids -> {got} with text", flush=True)

    report(ids, read_ledger(), halt)


def report(ids, ledger, halt):
    """Print the run summary and what to do next."""
    tally = Counter(ledger.get(i, "pending") for i in ids)
    remaining = tally["pending"] + tally["error"]

    print("\n=== summary ===")
    print(f"documents in dataset      : {len(ids)}")
    print(f"  text retrieved          : {tally['ok']}")
    print(f"  no text held in RECAP   : {tally['no_text']}")
    print(f"  not present in RECAP    : {tally['not_returned']}")
    print(f"  failed, will be retried : {tally['error']}")
    print(f"  not yet attempted       : {tally['pending']}")
    print(f"still to fetch            : {remaining}")

    if halt == "interrupted":
        print("\nStopped by user. Everything fetched so far is cached -- "
              "re-run this script to continue.")
    elif halt:
        print(f"\nStopped: {halt}.")
        print(f"{remaining} document(s) still to fetch. Re-run this script after "
              f"24 hours to resume, or raise the caps in config.ini if your "
              f"account allows more calls.")
    elif remaining:
        print("\nRe-run this script to attempt the remaining documents.")
    else:
        print("\nAll documents attempted -- nothing left to fetch.")

    print(f"\nTo write the completed dataset:  python {Path(__file__).name} --assemble")
    if remaining:
        print(f"(Assembling now is fine; the {remaining} outstanding cell(s) "
              f"will read {MARK_NOT_FETCHED}.)")


# ---------------------------------------------------------------------------
# Assemble
# ---------------------------------------------------------------------------
def run_assemble():
    fieldnames, rows = read_rows()
    ledger = read_ledger()
    tally = Counter()

    for row in rows:
        for role in ROLES:
            pid = (row[f"{role}_pacer_doc_id"] or "").strip()
            status = ledger.get(pid)
            if status == "ok":
                value = read_text(pid) or MARK_NOT_FETCHED
            elif status == "no_text":
                value = MARK_NO_TEXT
            elif status == "not_returned":
                value = MARK_NOT_IN_RECAP
            else:
                value = MARK_NOT_FETCHED
            row[f"{role}_plain_text"] = value
            tally["filled" if status == "ok" else value] += 1

    tmp = OUTPUT_CSV.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(OUTPUT_CSV)

    total = sum(tally.values())
    print(f"\nWrote {OUTPUT_CSV.name} "
          f"({len(rows)} rows, {OUTPUT_CSV.stat().st_size / 1e6:.1f} MB)")
    print(f"  text cells filled       : {tally['filled']} of {total}")
    print(f"  {MARK_NO_TEXT:<23} : {tally[MARK_NO_TEXT]}")
    print(f"  {MARK_NOT_IN_RECAP:<23} : {tally[MARK_NOT_IN_RECAP]}")
    print(f"  {MARK_NOT_FETCHED:<23} : {tally[MARK_NOT_FETCHED]}")
    if tally[MARK_NOT_FETCHED]:
        print(f"\nRe-run the download to fill the {MARK_NOT_FETCHED} cells, "
              f"then assemble again.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.strip().split("\n")[0])
    parser.add_argument("--assemble", action="store_true",
                        help="write the completed CSV from the cache")
    args = parser.parse_args()
    run_assemble() if args.assemble else run_fetch()
