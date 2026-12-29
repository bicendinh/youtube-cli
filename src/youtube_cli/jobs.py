"""Job/batch discovery, review-gate verification, ledgers, and metadata handling."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Iterable

VALID_PRIVACY = {"private", "unlisted", "public"}


def private_open(path: str | Path, flags: int) -> int:
    return os.open(path, flags, 0o600)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text())


def save_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with open(temporary, "w", opener=private_open) as output:
        json.dump(value, output, indent=2, ensure_ascii=False)
        output.write("\n")
    temporary.replace(path)


def digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def approved_job(path: Path, publishable_statuses: Iterable[str]) -> tuple[Path, Path, Path, dict[str, str]]:
    """Verify a final render against its independent acceptance report and owner draft approval."""
    output = path.resolve() / "output"
    video, captions = output / "film.mp4", output / "film.srt"
    acceptance = read_json(output / "film-reference-acceptance.json")
    approval = read_json(output / "approval.json")
    hashes = {"video_sha256": digest(video), "srt_sha256": digest(captions)}
    allowed = set(publishable_statuses)
    if acceptance.get("status") not in allowed or acceptance.get("output_sha256") != hashes["video_sha256"]:
        raise ValueError("Final independent review does not match this MP4.")
    if not approval.get("note") or approval.get("preview_sha256") != digest(output / "preview.mp4"):
        raise ValueError("Approval does not match the draft used for this final export.")
    if not captions.stat().st_size or hashes["srt_sha256"] != digest(output / "preview.srt"):
        raise ValueError("The final SRT does not match the approved full-length draft.")
    return output, video, captions, hashes


def owner_approved_preview(path: Path) -> tuple[Path, Path, Path, dict[str, str]]:
    """Verify an owner-approved preview against its render report and recorded approval hashes."""
    output = path.resolve() / "output"
    video, captions = output / "preview.mp4", output / "preview.srt"
    report = read_json(output / "preview-report.json")
    approval = read_json(output / "owner-preview-publication.json")
    hashes = {"video_sha256": digest(video), "srt_sha256": digest(captions)}
    if report.get("output_sha256") != hashes["video_sha256"] or report.get("full_decode") != "pass":
        raise ValueError("The preview does not match its successful render report.")
    if not approval.get("note") or any(approval.get(key) != value for key, value in hashes.items()):
        raise ValueError("Owner publication approval does not match these exact preview files.")
    if not captions.stat().st_size:
        raise ValueError("The approved preview has no subtitles.")
    return output, video, captions, hashes


def unreviewed_job(path: Path) -> tuple[Path, Path, Path | None, dict[str, str]]:
    """Resolve media files in a job directory when review gates are disabled in project config."""
    root = path.resolve()
    output = root / "output" if (root / "output").is_dir() else root
    video = output / "film.mp4"
    if not video.is_file():
        video = output / "preview.mp4"
    if not video.is_file():
        raise ValueError(f"{path}: expected film.mp4 or preview.mp4 in {output}.")
    captions_candidate = video.with_suffix(".srt")
    captions = captions_candidate if captions_candidate.is_file() and captions_candidate.stat().st_size > 0 else None
    hashes = {"video_sha256": digest(video)}
    if captions is not None:
        hashes["srt_sha256"] = digest(captions)
    return output, video, captions, hashes


def record_approval(path: Path, note: str, review_limit: str | None = None) -> str:
    """Tie the owner's own words to the exact preview files that they reviewed."""
    if not note.strip():
        raise ValueError("Quote the owner's approval in --note.")
    output = path.resolve() / "output"
    video, captions = output / "preview.mp4", output / "preview.srt"
    report = read_json(output / "preview-report.json")
    hashes = {"video_sha256": digest(video), "srt_sha256": digest(captions)}
    if report.get("output_sha256") != hashes["video_sha256"] or report.get("full_decode") != "pass":
        raise ValueError("The preview does not match its successful render report. Render it again first.")
    target = output / "owner-preview-publication.json"
    if target.exists():
        existing = read_json(target)
        if existing.get("note") and all(existing.get(key) == value for key, value in hashes.items()):
            return "already approved"
    payload = {"note": note.strip(), **hashes}
    if review_limit:
        payload["review_limit"] = review_limit
    save_json(target, payload)
    return "approved"


def expand_jobs(paths: Iterable[str | Path], only: Iterable[str] = ()) -> list[Path]:
    """Accept job directories and batch directories. A batch keeps the topic order of its batch.json."""
    only_list = list(only)
    jobs: list[Path] = []
    for path in map(Path, paths):
        if (path / "batch.json").is_file():
            batch = [path / topic["id"] for topic in read_json(path / "batch.json")["topics"]]
        elif (
            (path / "project.json").is_file()
            or (path / "output").is_dir()
            or (path / "youtube-metadata.json").is_file()
        ):
            batch = [path]
        else:
            raise ValueError(f"{path} is neither a job directory nor a batch directory with batch.json.")
        jobs.extend(job for job in batch if job not in jobs)
    unknown = set(only_list) - {job.name for job in jobs}
    if unknown:
        raise ValueError(f"No such topic: {', '.join(sorted(unknown))}.")
    jobs = [job for job in jobs if not only_list or job.name in only_list]
    if not jobs:
        raise ValueError("Provide at least one job or batch directory.")
    return jobs


def validate_metadata(metadata: dict[str, Any], source: str | Path = "metadata") -> dict[str, Any]:
    """Validate full upload metadata."""
    for key in ("title", "description"):
        if not isinstance(metadata.get(key), str) or not metadata[key].strip():
            raise ValueError(f"{source}: provide a {key}.")
    if len(metadata["title"].strip()) > 100:
        raise ValueError(f"{source}: the title is longer than 100 characters.")
    for flag in ("madeForKids", "containsSyntheticMedia", "hasPaidProductPlacement"):
        if type(metadata.get(flag)) is not bool:
            raise ValueError(f"{source}: set {flag} to true or false.")
    if "tags" in metadata:
        tags = metadata["tags"]
        if not isinstance(tags, list) or not all(isinstance(tag, str) and tag.strip() for tag in tags):
            raise ValueError(f"{source}: tags must be a list of non-empty strings.")
    if "privacyStatus" in metadata and metadata["privacyStatus"] not in VALID_PRIVACY:
        raise ValueError(f"{source}: privacyStatus must be one of {', '.join(sorted(VALID_PRIVACY))}.")
    return metadata


def load_metadata(path: Path) -> dict[str, Any]:
    return validate_metadata(read_json(path), source=path)


def ledger_path(job: Path) -> Path:
    output = job / "output"
    return (output if output.is_dir() else job) / "youtube-upload.json"


def upload_record(job: Path, hashes: dict[str, str] | None = None) -> dict[str, Any]:
    ledger = ledger_path(job)
    if not ledger.is_file():
        raise ValueError(f"{job.name}: upload it first. There is no upload record.")
    state = read_json(ledger)
    if not state.get("video_id"):
        raise ValueError(f"{job.name}: the upload did not return an ID. Check Studio before retrying.")
    if hashes and any(state.get(key) != value for key, value in hashes.items()):
        raise ValueError(f"{job.name}: the upload record belongs to different files.")
    return state


def remember_job(job: Path | None, changes: dict[str, Any]) -> None:
    if job is None:
        return
    save_json(ledger_path(job), {**upload_record(job), **changes})
    target = job.parent / "youtube-schedule.json"
    if target.is_file():
        save_json(target, [{**row, **changes} if row.get("topic") == job.name else row for row in read_json(target)])


def save_batch_schedule(job_paths: Iterable[Path], results: list[tuple[Path, dict[str, Any]]]) -> None:
    """Keep one schedule file per batch, updated topic by topic."""
    for path in job_paths:
        if not (path / "batch.json").is_file():
            continue
        order = [topic["id"] for topic in read_json(path / "batch.json")["topics"]]
        target = path / "youtube-schedule.json"
        rows = {row["topic"]: row for row in (read_json(target) if target.is_file() else [])}
        for job, result in results:
            if job.resolve().parent == path.resolve():
                rows[job.name] = {**rows.get(job.name, {}), "topic": job.name, **result}
        save_json(target, [rows[topic] for topic in order if topic in rows])
