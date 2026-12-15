"""Batch completion poller.

Batch jobs are submitted asynchronously. This poller reconciles in-flight jobs: when
a job succeeds it pulls the finished transcript from the Speech service and writes a
single blob mirroring the input path (transcriptions/<same path>.json) - identical to
fast/llm - so the results container stays clean. Job status/failures are logged to
Application Insights (the operational plane), not dumped into the results container.

It is a no-op in `fast` / `llm` deployments (no job records are ever written).
"""
import json
import logging
import os
from datetime import datetime, timezone
from urllib.parse import ParseResult, unquote, urlparse

import requests

from shared import speech, storage


def _elapsed_ms(record: dict) -> int:
    """Milliseconds from batch submission (record.submittedAt) to now."""
    submitted = record.get("submittedAt")
    if not submitted:
        return 0
    try:
        started = datetime.fromisoformat(submitted)
        return max(int((datetime.now(timezone.utc) - started).total_seconds() * 1000), 0)
    except Exception:  # noqa: BLE001 - malformed timestamp
        return 0


def _blob_from_source(source_url: ParseResult) -> str:
    """Map a submitted contentUrl back to its input blob path (drops container + SAS)."""
    path = source_url.path.lstrip("/")
    _, _, blob = path.partition("/")  # strip the container segment
    return unquote(blob)


def _collect_succeeded(job_url: str, job_json: dict, sources: list, token: str, ms: int) -> bool:
    """Fetch every per-file transcript for a succeeded job and mirror it to the output.

    Returns True when the job's files were listed and processed (so the record can be
    deleted). Returns False on a transient failure to list files (retry next cycle).
    """
    output_container = os.environ["OUTPUT_CONTAINER"]
    files_url = job_json.get("links", {}).get("files")
    if not files_url:
        job_parts = urlparse(job_url)
        files_url = job_parts._replace(path=f"{job_parts.path.rstrip('/')}/files").geturl()
    files = []
    while files_url:
        try:
            fr = requests.get(
                files_url,
                headers={"Authorization": f"Bearer {token}", "User-Agent": speech.USER_AGENT},
                timeout=60,
            )
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
            logging.warning("Could not list files for job; retrying next cycle", exc_info=True)
            return False
        if fr.status_code != 200:
            logging.warning("Could not list files for job (HTTP %s); retrying next cycle", fr.status_code)
            return False
        page = fr.json()
        files.extend(page.get("values", []))
        files_url = page.get("@nextLink")

    written = set()
    for fv in files:
        if fv.get("kind") != "Transcription":
            continue
        content_url = fv.get("links", {}).get("contentUrl")
        if not content_url:
            continue
        try:
            tr = requests.get(content_url, headers={"User-Agent": speech.USER_AGENT}, timeout=600)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
            logging.warning("Could not download transcript; retrying next cycle")
            return False
        if tr.status_code != 200:
            if tr.status_code in speech._RETRY_STATUS:
                logging.warning("Could not download transcript (HTTP %s); retrying next cycle", tr.status_code)
                return False
            logging.error("Transcript download failed permanently (HTTP %s)", tr.status_code)
            continue
        try:
            transcript = tr.json()
            src = transcript.get("source") if isinstance(transcript, dict) else None
            if not isinstance(src, str) or not src:
                raise ValueError("Transcript must contain a source URL")
            source_url = urlparse(src)
        except ValueError:
            logging.warning("Batch transcript has invalid JSON or a missing or invalid source URL")
            continue
        blob_path = _blob_from_source(source_url)
        if not blob_path:
            logging.warning("Batch transcript source does not identify an input blob")
            continue
        transcript["source"] = source_url._replace(query="", fragment="").geturl()
        payload = json.dumps(transcript, ensure_ascii=False).encode("utf-8")
        storage.upload(output_container, f"{blob_path}.json", payload, account="output", content_type="application/json")
        written.add(blob_path)
        logging.info("INGEST status=transcribed engine=batch ms=%d blob=%s", ms, blob_path)

    # Any submitted file with no transcript => that file failed within the job.
    for source in sources:
        if source not in written:
            storage.write_error(source, "Batch transcription produced no result for this file")
            logging.info("INGEST status=failed engine=batch ms=%d blob=%s", ms, source)
    return True


def poll_batch_jobs() -> None:
    jobs_container = os.environ.get("BATCH_JOBS_CONTAINER", "batch-jobs")

    try:
        records = storage.list_blobs(jobs_container, account="output")
    except Exception:  # noqa: BLE001 - container may not exist yet
        logging.info("No batch jobs to poll")
        return

    token = speech.token_for_speech()
    for record_name in records:
        if not record_name.endswith(".json"):
            continue
        try:
            record = json.loads(storage.download(jobs_container, record_name, account="output"))
        except Exception:  # noqa: BLE001 - skip unreadable record
            logging.warning("Unreadable batch job record: %s", record_name)
            continue

        job_url = record.get("jobUrl")
        # New records carry a `sources` list; tolerate a legacy single `source`.
        sources = record.get("sources") or ([record["source"]] if record.get("source") else [])
        if not job_url:
            continue

        resp = requests.get(
            job_url,
            headers={"Authorization": f"Bearer {token}", "User-Agent": speech.USER_AGENT},
            timeout=60,
        )
        if resp.status_code != 200:
            logging.warning("Polling %s returned HTTP %d", record_name, resp.status_code)
            continue

        job_json = resp.json()
        status = job_json.get("status")
        ms = _elapsed_ms(record)

        if status == "Succeeded":
            if _collect_succeeded(job_url, job_json, sources, token, ms):
                storage.delete_blob(jobs_container, record_name, account="output")
                logging.info("Batch job %s complete (%d file(s))", record_name, len(sources))
        elif status == "Failed":
            error = job_json.get("properties", {}).get("error", {})
            for source in sources:
                storage.write_error(source, f"Batch transcription failed: {error}")
                logging.info("INGEST status=failed engine=batch ms=%d blob=%s", ms, source)
            storage.delete_blob(jobs_container, record_name, account="output")
            logging.warning("Batch job failed (%d file(s)): %s", len(sources), error)
        else:
            logging.info("Batch job %s status=%s (%d file(s))", record_name, status, len(sources))
