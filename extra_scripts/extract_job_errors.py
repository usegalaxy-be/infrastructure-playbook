#!/usr/bin/env python3
"""Extract and classify errored Galaxy jobs straight from the job table.

Uses plain `psql` (same connectivity assumptions as resubmit_failed_jobs.sh:
run after `ssh usegalaxy.be` / `ssh test.usegalaxy.be`, relies on ~/.pgpass +
gxadmin's psql env). No Galaxy app boot needed. Only runs SELECT queries.

`job.tool_stderr`/`traceback` are truncated to 32K by Galaxy (shrink_and_unicodify)
and some tools write their real error to their own log file under the job's
`working/` directory instead of stdout/stderr at all (e.g. flye writes to
working/out_dir/flye.log, never touching tool_stderr). Pass
--job-working-directory to fall back to the on-disk job directory, still
readable in practice since failed-job cleanup is currently disabled, for:
  outputs/tool_stderr, outputs/tool_stdout (full, untruncated copies), then a
  targeted scan of working/ for log-ish files when those are also empty.
When there is no stderr or traceback, `job.info` (e.g. "Job failed",
"You must be logged in") is used as the error text. For jobs that reached
Condor but left no text (infra_unknown), the job's own Condor log
(galaxy_<id>.condor.log) is checked for hold/eviction reasons. Jobs that never
got a runner id are classed as not_submitted: they failed while Galaxy was
preparing them (input staging, container build, authentication).

Each group also carries the containers its jobs ran in (flagging the generic
fallback image, which means container lookup found nothing), the number of
distinct users, and the tool's ok/error counts over --history-days plus its
last successful run, so a one-off failure can be told from a tool that never
works.

Known job_working_directory paths (from group_vars):
  test.usegalaxy.be : /srv/galaxy_test/shared/tmp/jobs
  usegalaxy.be       : /srv/galaxy/shared/database/tmp/jobs

Usage:
    ./extract_job_errors.py <hours> [--tool-id-pattern PATTERN] [--output FILE]
                             [--job-working-directory PATH] [--history-days N]
                             [--fallback-container NAME]

Examples:
    # Last 6 hours, all tools, DB only
    ./extract_job_errors.py 6

    # Last 3 days on prod, with job-dir fallback for missing/truncated DB text
    ./extract_job_errors.py 72 --job-working-directory /srv/galaxy/shared/database/tmp/jobs
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import defaultdict

QUERY_TEMPLATE = """
SELECT json_agg(row_to_json(t)) FROM (
    SELECT j.id, j.tool_id, j.tool_version, j.state, j.create_time, j.update_time,
           j.exit_code, j.job_runner_name, j.job_runner_external_id,
           j.user_id, j.handler, j.destination_id, j.info,
           j.tool_stderr, j.traceback,
           (SELECT m.metric_value FROM job_metric_text m
             WHERE m.job_id = j.id AND m.metric_name = 'container_id' LIMIT 1) AS container_id
    FROM job j
    WHERE j.state = 'error' AND j.create_time > now() - interval '{hours} hours'
    {tool_filter}
    ORDER BY j.id
) t;
"""

HISTORY_TEMPLATE = """
SELECT json_agg(row_to_json(t)) FROM (
    SELECT tool_id,
           count(*) FILTER (WHERE state = 'ok' AND create_time > now() - interval '{days} days') AS ok,
           count(*) FILTER (WHERE state = 'error' AND create_time > now() - interval '{days} days') AS error,
           max(create_time) FILTER (WHERE state = 'ok') AS last_ok
    FROM job
    WHERE tool_id IN ({tool_ids})
    GROUP BY tool_id
) t;
"""

# Image Galaxy falls back to when no container is found for a tool's requirements.
DEFAULT_FALLBACK_CONTAINER = "python:3.8.3"

# Galaxy's shrink_and_unicodify() truncates to 32K by keeping the start/end and
# joining with this marker: its presence means the DB text is incomplete.
TRUNCATION_MARKER = "\n..\n"

# Candidate log files under working/ worth scanning when DB text is empty:
# named/extensioned like a log, and small enough to read in full.
_LOG_NAME_RE = re.compile(r"log|err|stderr|stdout|warn", re.IGNORECASE)
_ERROR_KEYWORD_RE = re.compile(r"error|exception|traceback|fatal|failed", re.IGNORECASE)
_MAX_SCAN_FILES = 500
_MAX_LOG_FILE_SIZE = 20 * 1024 * 1024  # skip anything bigger, likely not a log
_TAIL_BYTES = 8000

# Strips the variable parts of an error message (tmp paths, job working dirs,
# numeric ids, timestamps) so repeat occurrences of the same underlying error
# group together instead of each looking unique.
_NORMALIZE_PATTERNS = [
    (re.compile(r"/(?:tmp|var)\S*"), "<path>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}\S*"), "<timestamp>"),
    (re.compile(r"\b\d+\b"), "<n>"),
]


def sql_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def psql_json(query: str) -> list[dict]:
    result = subprocess.run(
        ["psql", "-X", "-t", "-A", "-c", query],
        capture_output=True, text=True, check=True,
    )
    raw = result.stdout.strip()
    if not raw:
        return []
    return json.loads(raw) or []


def run_query(hours: int, tool_pattern: str | None) -> list[dict]:
    tool_filter = ""
    if tool_pattern:
        tool_filter = f"AND j.tool_id LIKE {sql_quote(tool_pattern)}"
    return psql_json(QUERY_TEMPLATE.format(hours=hours, tool_filter=tool_filter))


def tool_history(tool_ids: set[str], days: int) -> dict[str, dict]:
    if not tool_ids:
        return {}
    ids = ", ".join(sql_quote(t) for t in sorted(tool_ids))
    rows = psql_json(HISTORY_TEMPLATE.format(days=days, tool_ids=ids))
    return {r["tool_id"]: r for r in rows}


def clean_text(text: str | None, truncate: int = 2000) -> str:
    if not text:
        return ""
    cleaned = " ".join(text.split())
    if len(cleaned) > truncate:
        # Keep both ends: a traceback's cause is at the end.
        head = truncate // 4
        cleaned = cleaned[:head] + " ... " + cleaned[-(truncate - head):]
    return cleaned


def normalize_signature(text: str) -> str:
    sig = text
    for pattern, repl in _NORMALIZE_PATTERNS:
        sig = pattern.sub(repl, sig)
    return sig[:300]


def classify(row: dict) -> str:
    if row.get("traceback"):
        return "framework_exception"
    if row.get("exit_code") not in (None, 0):
        return "tool_error"
    if not row.get("job_runner_external_id"):
        # Failed before reaching the runner: staging, container build, auth.
        return "not_submitted"
    return "infra_unknown"


def job_dir_path(base_dir: str, job_id: int) -> str:
    return os.path.join(base_dir, f"{job_id // 1000000:03d}", f"{job_id // 1000 % 1000:03d}", str(job_id))


def read_tail(path: str, max_bytes: int = _TAIL_BYTES) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            return f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def find_job_dir_evidence(base_dir: str, job_id: int) -> tuple[str, str]:
    """Look for real error text on disk. Returns (text, source_description)."""
    jdir = job_dir_path(base_dir, job_id)

    for name in ("outputs/tool_stderr", "outputs/tool_stdout"):
        text = read_tail(os.path.join(jdir, name))
        if text.strip():
            return text, f"job_dir:{name}"

    working_dir = os.path.join(jdir, "working")
    if not os.path.isdir(working_dir):
        return "", "none"

    scanned = 0
    fallback_candidate = None  # (path, text) if nothing matches keywords
    for root, _dirs, files in os.walk(working_dir):
        for fname in files:
            if scanned >= _MAX_SCAN_FILES:
                break
            scanned += 1
            if not _LOG_NAME_RE.search(fname):
                continue
            fpath = os.path.join(root, fname)
            try:
                if os.path.getsize(fpath) > _MAX_LOG_FILE_SIZE:
                    continue
            except OSError:
                continue
            text = read_tail(fpath)
            if not text.strip():
                continue
            rel = os.path.relpath(fpath, working_dir)
            if _ERROR_KEYWORD_RE.search(text):
                return text, f"job_dir:working/{rel}"
            if fallback_candidate is None:
                fallback_candidate = (rel, text)
        if scanned >= _MAX_SCAN_FILES:
            break

    if fallback_candidate:
        rel, text = fallback_candidate
        return text, f"job_dir:working/{rel} (no error keyword matched, showing tail)"
    return "", "none"


def find_condor_evidence(base_dir: str, job_id: int, external_id: str | None) -> str | None:
    if not external_id:
        return None
    jdir = job_dir_path(base_dir, job_id)
    log_path = os.path.join(jdir, f"galaxy_{job_id}.condor.log")
    text = read_tail(log_path, max_bytes=50_000)
    if not text:
        return None

    reasons = re.findall(r"Reason:\s*(.+)", text)
    if not reasons:
        return None
    summary = f"{len(reasons)} hold/eviction event(s); last reason: {clean_text(reasons[-1], 300)}"
    if "Job terminated." in text and "Normal termination (return value 0)" in text.rsplit("Job terminated.", 1)[-1]:
        summary += " (job eventually completed normally at the Condor level)"
    return summary


def summarize(rows: list[dict], job_working_directory: str | None,
              fallback_container: str = DEFAULT_FALLBACK_CONTAINER) -> list[dict]:
    groups = defaultdict(lambda: {
        "tool_id": None,
        "tool_version": None,
        "classification": None,
        "count": 0,
        "first_seen": None,
        "last_seen": None,
        "example_error": "",
        "evidence_source": None,
        "condor_evidence": None,
        "containers": set(),
        "fallback_container": False,
        "users": set(),
        "job_ids": [],
    })

    for row in rows:
        classification = classify(row)
        db_text = row.get("traceback") or row.get("tool_stderr") or ""
        evidence_source = "db" if db_text else "none"
        info = (row.get("info") or "").strip()

        needs_fallback = (
            job_working_directory and (
                not db_text.strip()
                or TRUNCATION_MARKER in db_text
            )
        )
        if needs_fallback:
            fs_text, fs_source = find_job_dir_evidence(job_working_directory, row["id"])
            # Prefer filesystem text when DB had nothing, or DB was truncated
            # and the on-disk copy is longer (i.e. actually more complete).
            if fs_text and (not db_text.strip() or len(fs_text) > len(db_text)):
                db_text, evidence_source = fs_text, fs_source

        if not db_text.strip() and info:
            db_text, evidence_source = info, "db:info"

        error_text = clean_text(db_text)
        signature = normalize_signature(error_text)
        key = (row.get("tool_id"), classification, signature)

        entry = groups[key]
        entry["tool_id"] = row.get("tool_id")
        entry["tool_version"] = row.get("tool_version")
        entry["classification"] = classification
        entry["count"] += 1
        entry["job_ids"].append(row.get("id"))
        container = row.get("container_id")
        if container:
            entry["containers"].add(container)
            if os.path.basename(container) == fallback_container:
                entry["fallback_container"] = True
        if row.get("user_id") is not None:
            entry["users"].add(row["user_id"])
        if not entry["example_error"]:
            entry["example_error"] = error_text
            entry["evidence_source"] = evidence_source

        if classification == "infra_unknown" and job_working_directory and entry["condor_evidence"] is None:
            entry["condor_evidence"] = find_condor_evidence(
                job_working_directory, row["id"], row.get("job_runner_external_id")
            )

        create_time = row.get("create_time")
        if entry["first_seen"] is None or create_time < entry["first_seen"]:
            entry["first_seen"] = create_time
        if entry["last_seen"] is None or create_time > entry["last_seen"]:
            entry["last_seen"] = create_time

    for entry in groups.values():
        entry["containers"] = sorted(entry["containers"])
        entry["users"] = len(entry["users"])

    # Most frequent / most recent groups first.
    return sorted(groups.values(), key=lambda e: (-e["count"], e["last_seen"] or ""))


def short_tool(tool_id: str | None) -> str:
    if not tool_id:
        return "?"
    return tool_id.split("/repos/", 1)[-1]


def print_groups(summary: list[dict]) -> None:
    for e in summary:
        h = e.get("history") or {}
        last_ok = str(h.get("last_ok") or "never")[:10]
        flag = " FALLBACK-CONTAINER" if e["fallback_container"] else ""
        print(f"- {e['count']}x {e['classification']} {short_tool(e['tool_id'])}"
              f" users={e['users']} ok/err={h.get('ok', 0)}/{h.get('error', 0)} last_ok={last_ok}{flag}")
        print(f"    jobs {','.join(str(j) for j in e['job_ids'])}: {e['example_error'][:160]}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("hours", type=int, help="How far back to look, in hours")
    parser.add_argument("--tool-id-pattern", dest="tool_pattern", default=None,
                        help="SQL LIKE pattern to filter tool_id")
    parser.add_argument("--output", default="job_errors_summary.json",
                        help="Output JSON file (default: job_errors_summary.json)")
    parser.add_argument("--job-working-directory", dest="job_working_directory", default=None,
                        help="Base job_working_directory to fall back to on disk for missing/truncated DB text")
    parser.add_argument("--history-days", dest="history_days", type=int, default=90,
                        help="Window for each tool's ok/error counts (default: 90)")
    parser.add_argument("--fallback-container", dest="fallback_container", default=DEFAULT_FALLBACK_CONTAINER,
                        help=f"Name of the generic fallback image (default: {DEFAULT_FALLBACK_CONTAINER})")
    args = parser.parse_args()

    rows = run_query(args.hours, args.tool_pattern)
    if not rows:
        print(f"No errored jobs found in the last {args.hours} hours.")
        sys.exit(0)

    summary = summarize(rows, args.job_working_directory, args.fallback_container)
    history = tool_history({e["tool_id"] for e in summary if e["tool_id"]}, args.history_days)
    for entry in summary:
        entry["history"] = history.get(entry["tool_id"])

    with open(args.output, "w") as f:
        json.dump(summary, f, indent=2, default=str)

    by_class = defaultdict(int)
    for entry in summary:
        by_class[entry["classification"]] += entry["count"]

    print(f"{len(rows)} errored job(s) across {len(summary)} error group(s) written to {args.output}")
    for classification, count in sorted(by_class.items()):
        print(f"  {classification}: {count}")
    print_groups(summary)


if __name__ == "__main__":
    main()
