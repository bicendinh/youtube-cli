"""Command-line interface for youtube-cli."""

from __future__ import annotations

import argparse
from datetime import date, datetime, time
import fcntl
import json
import os
from pathlib import Path
import sys
from typing import Any, Sequence

from youtube_cli import api as yt_api
from youtube_cli.config import ProjectConfig, load_config
from youtube_cli.jobs import (
    VALID_PRIVACY,
    approved_job,
    digest,
    expand_jobs,
    ledger_path,
    load_metadata,
    owner_approved_preview,
    private_open,
    record_approval,
    remember_job,
    save_batch_schedule,
    save_json,
    unreviewed_job,
    upload_record,
    validate_metadata,
)
from youtube_cli.scheduling import free_slots, local_time, requested_time


def _add_global_options(parser: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    default = argparse.SUPPRESS if suppress_defaults else None
    group = parser.add_argument_group("configuration")
    group.add_argument("--config", type=Path, default=default, help="Path to youtube-cli.json")
    group.add_argument("--channel-id", default=default, help="Restrict operations to this YouTube channel ID")
    group.add_argument("--auth-dir", type=Path, default=default, help="Directory holding client.json and token.json")
    group.add_argument("--timezone", default=default, help="IANA timezone name (e.g. Asia/Ho_Chi_Minh, UTC)")
    group.add_argument("--language", default=default, help="Default video and caption language (e.g. en-US)")
    group.add_argument("--caption-name", default=default, help="Caption track display name")
    group.add_argument("--category-id", default=default, help="Default YouTube category ID")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="youtube-cli",
        description="Upload, inspect, update, and schedule videos via YouTube Data API v3.",
    )
    _add_global_options(parser, suppress_defaults=False)

    shared = argparse.ArgumentParser(add_help=False)
    _add_global_options(shared, suppress_defaults=True)

    commands = parser.add_subparsers(dest="action", required=True, metavar="COMMAND")

    def command(
        name: str,
        text: str,
        *,
        jobs: str | None = None,
        ids: bool = False,
        dry_run: bool = False,
        preview: bool = False,
    ) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text, description=text, parents=[shared])
        if jobs:
            sub.add_argument(
                "jobs",
                type=Path,
                nargs=jobs,
                metavar="JOB_OR_BATCH",
                help="Job directories, or batch directories that contain batch.json",
            )
            sub.add_argument(
                "--only",
                action="append",
                default=[],
                metavar="TOPIC",
                help="Limit a batch to this topic. Repeat for more",
            )
        if ids:
            sub.add_argument("--video-id", action="append", default=[], help="YouTube video ID. Repeat for more")
        if dry_run:
            sub.add_argument("--dry-run", action="store_true", help="Show the result without changing YouTube")
        if preview:
            sub.add_argument(
                "--owner-approved-preview",
                action="store_true",
                help="Use the exact full-length preview approved for publication despite recorded review limitations",
            )
        return sub

    def slots(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--at", help="Exact ISO 8601 time for a single video (configured timezone unless offset given)")
        sub.add_argument(
            "--from",
            dest="start",
            type=date.fromisoformat,
            metavar="YYYY-MM-DD",
            help="First day to consider. Videos take one free day each, in order",
        )
        sub.add_argument(
            "--time",
            type=time.fromisoformat,
            default=None,
            metavar="HH:MM",
            help="Local time of day in the configured timezone (defaults to config default_time)",
        )

    command("auth", "Sign in to the YouTube channel in a browser")
    command("status", "Confirm the connected channel and active configuration")

    listing = command("list", "List the videos on the channel")
    listing.add_argument("--state", choices=["scheduled", "private", "public", "unlisted"])
    listing.add_argument("--json", action="store_true", help="Print one JSON object per line")

    command("check", "Report upload problems exposed by the Data API", jobs="*", ids=True)

    approve = command("approve", "Record the owner's approval of exact previews", jobs="+")
    approve.add_argument("--note", required=True, help="The owner's own words, and what was disclosed to them")
    approve.add_argument("--review-limit", help="Review steps that were not performed")

    slots(command("plan", "Verify approved files and show candidate slots offline", jobs="+", preview=True))

    uploading = command("upload", "Upload videos (batch/job directories or a direct --file)", jobs="*", dry_run=True, preview=True)
    uploading.add_argument("--file", dest="video_file", type=Path, help="Upload a standalone video file directly (no review files required)")
    uploading.add_argument("--captions", type=Path, help="Optional SRT subtitle file when using --file")
    uploading.add_argument("--ledger", type=Path, help="Optional JSON ledger file for idempotent resume with --file")
    uploading.add_argument("--metadata", type=Path, help="Metadata JSON for a single job or --file")
    uploading.add_argument("--title", help="Video title (used with --file, or overrides --metadata)")
    uploading.add_argument("--description", help="Video description (used with --file, or overrides --metadata)")
    uploading.add_argument("--tags", help="Comma-separated tags (used with --file)")
    uploading.add_argument("--privacy", choices=sorted(VALID_PRIVACY), help="Initial privacy status for --file (default private)")
    uploading.add_argument(
        "--made-for-kids",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Mark or clear made-for-kids disclosure (--file mode)",
    )
    uploading.add_argument(
        "--synthetic-media",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Disclose or clear altered/synthetic media (--file mode)",
    )
    uploading.add_argument(
        "--paid-product-placement",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Disclose or clear paid product placement (--file mode)",
    )

    scheduling = command("schedule", "Schedule uploaded private videos", jobs="*", ids=True, dry_run=True, preview=True)
    slots(scheduling)
    checks = scheduling.add_mutually_exclusive_group()
    checks.add_argument("--checks-cleared", action="store_true", help="Someone viewed the Studio checks and they passed")
    checks.add_argument(
        "--skip-studio-checks",
        metavar="REASON",
        help="The owner chose to schedule without viewing them. The reason is recorded",
    )

    moving = command("reschedule", "Move a scheduled video", jobs="*", ids=True, dry_run=True)
    moving.add_argument("--at", required=True, help="New ISO 8601 time (configured timezone unless offset given)")

    updating = command("update", "Send edited metadata to existing uploads", jobs="*", ids=True, dry_run=True)
    updating.add_argument("--metadata", type=Path, help="Metadata JSON for a single job or single --video-id")
    updating.add_argument("--title", help="New title (for single --video-id without --metadata, or overrides)")
    updating.add_argument("--description", help="New description (for single --video-id without --metadata, or overrides)")
    updating.add_argument("--tags", help="Comma-separated tags (for single --video-id)")
    updating.add_argument(
        "--made-for-kids",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Set or clear made-for-kids disclosure (for --video-id)",
    )
    updating.add_argument(
        "--synthetic-media",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Set or clear synthetic media disclosure (for --video-id)",
    )
    updating.add_argument(
        "--paid-product-placement",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Set or clear paid product placement disclosure (for --video-id)",
    )

    command("unschedule", "Cancel publication times and keep videos private", jobs="*", ids=True, dry_run=True)
    return parser.parse_args(argv)


def show(value: dict[str, Any]) -> None:
    print(json.dumps(value, ensure_ascii=False), flush=True)


def _config_from_args(args: argparse.Namespace) -> ProjectConfig:
    overrides: dict[str, Any] = {
        "channel_id": getattr(args, "channel_id", None),
        "auth_dir": getattr(args, "auth_dir", None),
        "timezone": getattr(args, "timezone", None),
        "default_language": getattr(args, "language", None),
        "caption_name": getattr(args, "caption_name", None),
        "category_id": getattr(args, "category_id", None),
    }
    return load_config(config_path=getattr(args, "config", None), overrides=overrides)


def _parse_tags(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    tags = [part.strip() for part in raw.split(",") if part.strip()]
    if not tags:
        raise ValueError("--tags must contain at least one non-empty tag.")
    return tags


def _targets(args: argparse.Namespace) -> list[tuple[str, Path | None]]:
    """Pair each video ID with its job directory, or None for an ID given directly."""
    pairs: list[tuple[str, Path | None]] = [
        (upload_record(job)["video_id"], job) for job in (expand_jobs(args.jobs, args.only) if args.jobs else [])
    ]
    seen = {video_id for video_id, _ in pairs}
    for video_id in args.video_id:
        if video_id not in seen:
            pairs.append((video_id, None))
            seen.add(video_id)
    if not pairs:
        raise ValueError("Provide a job, a batch, or --video-id.")
    return pairs


def _metadata_for_jobs(args: argparse.Namespace, jobs: list[Path]) -> list[dict[str, Any]]:
    if args.metadata and len(jobs) > 1:
        raise ValueError("--metadata applies to a single job. Save youtube-metadata.json in each job instead.")
    return [load_metadata(args.metadata or job / "youtube-metadata.json") for job in jobs]


def _resolve_job_media(job: Path, args: argparse.Namespace, config: ProjectConfig):
    if getattr(args, "owner_approved_preview", False):
        return owner_approved_preview(job)
    if config.require_review:
        return approved_job(job, config.publishable_statuses)
    return unreviewed_job(job)


def _direct_upload_metadata(args: argparse.Namespace, config: ProjectConfig) -> dict[str, Any]:
    if args.metadata:
        data = dict(load_metadata(args.metadata))
    else:
        data = {
            "madeForKids": bool(args.made_for_kids) if args.made_for_kids is not None else False,
            "containsSyntheticMedia": bool(args.synthetic_media) if args.synthetic_media is not None else False,
            "hasPaidProductPlacement": (
                bool(args.paid_product_placement) if args.paid_product_placement is not None else False
            ),
        }
    if args.title is not None:
        data["title"] = args.title
    if args.description is not None:
        data["description"] = args.description
    if args.tags is not None:
        data["tags"] = _parse_tags(args.tags)
    if args.privacy is not None:
        data["privacyStatus"] = args.privacy
    if args.category_id is not None:
        data["categoryId"] = args.category_id
    if args.made_for_kids is not None:
        data["madeForKids"] = args.made_for_kids
    if args.synthetic_media is not None:
        data["containsSyntheticMedia"] = args.synthetic_media
    if args.paid_product_placement is not None:
        data["hasPaidProductPlacement"] = args.paid_product_placement
    return validate_metadata(data, source=args.metadata or "CLI flags")


def _upload_direct_file(args: argparse.Namespace, config: ProjectConfig) -> None:
    if args.jobs:
        raise ValueError("Cannot combine --file with job or batch directory arguments.")
    video = args.video_file.expanduser().resolve()
    if not video.is_file():
        raise ValueError(f"Video file not found: {video}")
    captions = None
    if args.captions is not None:
        captions = args.captions.expanduser().resolve()
        if not captions.is_file() or not captions.stat().st_size:
            raise ValueError(f"Captions file is missing or empty: {captions}")

    metadata = _direct_upload_metadata(args, config)
    hashes = {"video_sha256": digest(video)}
    if captions is not None:
        hashes["srt_sha256"] = digest(captions)

    api, _, playlist = yt_api.connect(config)
    existing = list(yt_api.iter_uploads(api, playlist))
    ledger = args.ledger.expanduser().resolve() if args.ledger else None

    if args.dry_run:
        taken = {entry["snippet"]["title"] for entry in existing}
        if ledger is not None and ledger.is_file():
            state = "already uploaded"
        elif metadata["title"] in taken:
            state = "title already on the channel"
        else:
            state = "ready"
        show({"file": str(video), "title": metadata["title"], "status": state})
        return

    video_id, state = yt_api.upload_video(
        api,
        existing,
        video=video,
        captions=captions,
        hashes=hashes,
        metadata=metadata,
        config=config,
        ledger=ledger,
    )
    disclosed = state.get("containsSyntheticMedia")
    payload: dict[str, Any] = {
        "video_id": video_id,
        "url": config.video_url(video_id),
        "studio": f"https://studio.youtube.com/video/{video_id}/edit",
        "privacy": metadata.get("privacyStatus", "private"),
        "containsSyntheticMedia": disclosed,
    }
    if captions is not None:
        payload["subtitles"] = metadata.get("defaultLanguage", config.default_language)
    show(payload)
    if metadata["containsSyntheticMedia"] and not disclosed:
        print(f"{video_id}: YouTube did not confirm the AI disclosure. Check it in Studio.", file=sys.stderr)


def _upload_jobs(args: argparse.Namespace, jobs: list[Path], media: list[Any], config: ProjectConfig) -> None:
    metadata = _metadata_for_jobs(args, jobs)
    titles = [data["title"] for data in metadata]
    if len(set(titles)) != len(titles):
        raise ValueError("Two jobs share the same title.")
    api, _, playlist = yt_api.connect(config)
    existing = list(yt_api.iter_uploads(api, playlist))
    if args.dry_run:
        taken = {entry["snippet"]["title"] for entry in existing}
        for job, data in zip(jobs, metadata):
            done = ledger_path(job).is_file()
            state = (
                "already uploaded"
                if done
                else "title already on the channel"
                if data["title"] in taken
                else "ready"
            )
            show({"topic": job.name, "title": data["title"], "status": state})
        return
    for (output, video, captions, hashes), data in zip(media, metadata):
        ledger = output / "youtube-upload.json"
        video_id, state = yt_api.upload_video(
            api,
            existing,
            video=video,
            captions=captions,
            hashes=hashes,
            metadata=data,
            config=config,
            ledger=ledger,
        )
        disclosed = state.get("containsSyntheticMedia")
        payload: dict[str, Any] = {
            "private_video_id": video_id,
            "studio": f"https://studio.youtube.com/video/{video_id}/edit",
            "containsSyntheticMedia": disclosed,
        }
        if captions is not None:
            payload["subtitles"] = data.get("defaultLanguage", config.default_language)
        show(payload)
        if data["containsSyntheticMedia"] and not disclosed:
            print(f"{video_id}: YouTube did not confirm the AI disclosure. Check it in Studio.", file=sys.stderr)


def _schedule_videos(args: argparse.Namespace, config: ProjectConfig) -> None:
    if not (args.dry_run or args.checks_cleared or (args.skip_studio_checks or "").strip()):
        raise ValueError(
            "View the Studio checks and pass --checks-cleared. If the owner chose to go ahead "
            "without them, pass --skip-studio-checks with the reason."
        )
    if args.jobs and args.video_id:
        raise ValueError("Pass either job/batch directories or --video-id, not both.")
    if not args.jobs and not args.video_id:
        raise ValueError("Provide at least one job, batch directory, or --video-id.")

    tz = config.tzinfo
    at_time = args.time or config.parsed_default_time

    if args.video_id:
        ids = list(dict.fromkeys(args.video_id))
        if args.at and len(ids) > 1:
            raise ValueError("--at applies to a single video. Use --from and --time for multiple videos.")
        api, channel_id, playlist = yt_api.connect(config)
        entries = yt_api.fetch_videos(api, ids, channel_id)
        for entry in entries:
            if entry["status"]["uploadStatus"] != "processed" or entry["status"]["privacyStatus"] != "private":
                raise ValueError(f"{entry['id']}: the video must be private and fully processed before scheduling.")
        waiting = [entry["id"] for entry in entries if not entry["status"].get("publishAt")]
        times = (
            [requested_time(args.at, tz)] * len(waiting)
            if args.at
            else free_slots(len(waiting), yt_api.iter_uploads(api, playlist), tz, start=args.start, at_time=at_time)
        )
        slots = dict(zip(waiting, times))
        for entry in entries:
            kept = entry["status"].get("publishAt")
            slot = local_time(kept, tz) if kept else slots[entry["id"]]
            row: dict[str, Any] = {
                "video_id": entry["id"],
                "url": config.video_url(entry["id"]),
                "scheduled_at": slot.isoformat(),
            }
            if args.dry_run:
                show({**row, "status": "already scheduled" if kept else "would schedule"})
                continue
            if not kept:
                yt_api.schedule_video(api, entry["id"], slot, channel_id=channel_id, tz=tz)
                row["studio_checks"] = (
                    "cleared" if args.checks_cleared else f"skipped: {args.skip_studio_checks.strip()}"
                )
            show(row)
        return

    jobs = expand_jobs(args.jobs, args.only)
    # Verify every job before the first change, so that one bad file cannot leave a batch half published.
    media = [_resolve_job_media(job, args, config) for job in jobs]
    if args.at and len(jobs) > 1:
        raise ValueError("--at applies to a single job. Use --from and --time for a batch.")
    records = [upload_record(job, hashes) for job, (_, _, _, hashes) in zip(jobs, media)]
    for job, record, (_, _, captions, _) in zip(jobs, records, media):
        if captions is not None and not record.get("captions_uploaded"):
            raise ValueError(f"{job.name}: finish uploading the matching SRT before scheduling.")

    api, channel_id, playlist = yt_api.connect(config)
    entries = yt_api.fetch_videos(api, [record["video_id"] for record in records], channel_id)
    for job, entry in zip(jobs, entries):
        if entry["status"]["uploadStatus"] != "processed" or entry["status"]["privacyStatus"] != "private":
            raise ValueError(f"{job.name}: the video must be private and fully processed before scheduling.")
    waiting = [entry["id"] for entry in entries if not entry["status"].get("publishAt")]
    times = (
        [requested_time(args.at, tz)] * len(waiting)
        if args.at
        else free_slots(len(waiting), yt_api.iter_uploads(api, playlist), tz, start=args.start, at_time=at_time)
    )
    slots = dict(zip(waiting, times))
    results: list[tuple[Path, dict[str, Any]]] = []
    try:
        for job, record, entry in zip(jobs, records, entries):
            kept = entry["status"].get("publishAt")
            slot = local_time(kept, tz) if kept else slots[entry["id"]]
            row = {
                "video_id": entry["id"],
                "url": config.video_url(entry["id"]),
                "scheduled_at": slot.isoformat(),
            }
            if args.dry_run:
                show({"topic": job.name, **row, "status": "already scheduled" if kept else "would schedule"})
                continue
            if not kept:
                yt_api.schedule_video(api, entry["id"], slot, channel_id=channel_id, tz=tz)
                row["studio_checks"] = (
                    "cleared" if args.checks_cleared else f"skipped: {args.skip_studio_checks.strip()}"
                )
            save_json(ledger_path(job), {**record, **row})
            results.append((job, {"title": entry["snippet"]["title"], **row}))
            show(row)
    finally:
        if results:
            save_batch_schedule(args.jobs, results)


def _update_videos(args: argparse.Namespace, config: ProjectConfig) -> None:
    if args.jobs and args.video_id:
        raise ValueError("Pass either job/batch directories or --video-id, not both.")
    if not args.jobs and not args.video_id:
        raise ValueError("Provide a job, a batch, or --video-id.")

    if args.video_id:
        ids = list(dict.fromkeys(args.video_id))
        if len(ids) > 1:
            raise ValueError("Update one --video-id at a time.")
        patch: dict[str, Any] = dict(load_metadata(args.metadata)) if args.metadata else {}
        if args.title is not None:
            if not args.title.strip() or len(args.title.strip()) > 100:
                raise ValueError("--title must be 1 to 100 non-whitespace characters.")
            patch["title"] = args.title
        if args.description is not None:
            if not args.description.strip():
                raise ValueError("--description must not be empty.")
            patch["description"] = args.description
        if args.tags is not None:
            patch["tags"] = _parse_tags(args.tags)
        if args.category_id is not None:
            patch["categoryId"] = args.category_id
        if args.made_for_kids is not None:
            patch["madeForKids"] = args.made_for_kids
        if args.synthetic_media is not None:
            patch["containsSyntheticMedia"] = args.synthetic_media
        if args.paid_product_placement is not None:
            patch["hasPaidProductPlacement"] = args.paid_product_placement
        if not patch:
            raise ValueError("Provide --metadata or at least one field flag (--title, --description, --tags, etc.).")
        api, channel_id, _ = yt_api.connect(config)
        entry = yt_api.fetch_videos(api, ids, channel_id)[0]
        show({"video_id": entry["id"], **yt_api.push_metadata(api, entry, patch, dry_run=args.dry_run)})
        return

    jobs = expand_jobs(args.jobs, args.only)
    metadata = _metadata_for_jobs(args, jobs)
    records = [upload_record(job) for job in jobs]
    api, channel_id, _ = yt_api.connect(config)
    entries = yt_api.fetch_videos(api, [record["video_id"] for record in records], channel_id)
    for job, entry, data in zip(jobs, entries, metadata):
        show({"topic": job.name, "video_id": entry["id"], **yt_api.push_metadata(api, entry, data, dry_run=args.dry_run)})


def _change_existing(args: argparse.Namespace, config: ProjectConfig) -> None:
    tz = config.tzinfo
    pairs = _targets(args)
    slot = None
    if args.action == "reschedule":
        if len(pairs) > 1:
            raise ValueError("Reschedule one video at a time.")
        slot = requested_time(args.at, tz)
    api, channel_id, _ = yt_api.connect(config)
    part = "snippet,status,contentDetails,suggestions" if args.action == "check" else "snippet,status"
    entries = yt_api.fetch_videos(api, [video_id for video_id, _ in pairs], channel_id, part)
    failed = False
    for (video_id, job), entry in zip(pairs, entries):
        if args.action == "check":
            issues = yt_api.video_restrictions(entry)
            failed = failed or bool(issues)
            show(
                {
                    **yt_api.video_summary(entry, tz),
                    "issues": issues,
                    "studio": f"https://studio.youtube.com/video/{video_id}/edit",
                }
            )
        elif args.dry_run:
            extra = (
                {"would_move_to": slot.isoformat()}
                if args.action == "reschedule" and slot is not None
                else {"would_unschedule": "publishAt" in entry["status"]}
            )
            show({**yt_api.video_summary(entry, tz), **extra})
        elif args.action == "reschedule" and slot is not None:
            result = {
                "scheduled_at": yt_api.schedule_video(
                    api, video_id, slot, channel_id=channel_id, tz=tz, reschedule=True
                ).isoformat()
            }
            remember_job(job, result)
            show({"video_id": video_id, **result})
        else:
            result = {"status": yt_api.unschedule_video(api, entry)}
            remember_job(job, {"scheduled_at": None})
            show({"video_id": video_id, **result})
    if args.action == "check":
        print("Copyright and ad checks are not in the API. View them in Studio.", file=sys.stderr)
        if failed:
            sys.exit(1)


def run(args: argparse.Namespace, config: ProjectConfig | None = None) -> None:
    cfg = config or _config_from_args(args)
    tz = cfg.tzinfo

    if args.action in {"auth", "status"}:
        _, channel_id, _ = yt_api.connect(cfg, login=args.action == "auth")
        payload: dict[str, Any] = {
            "connected_channel": channel_id,
            "timezone": cfg.timezone,
            "auth_dir": str(cfg.auth_dir),
        }
        if cfg.config_path is not None:
            payload["config"] = str(cfg.config_path)
        show(payload)
        return

    if args.action == "list":
        api, _, playlist = yt_api.connect(cfg)
        rows = [yt_api.video_summary(entry, tz) for entry in yt_api.iter_uploads(api, playlist)]
        rows = [row for row in rows if args.state in (None, row["state"])]
        rows.sort(key=lambda row: row.get("scheduled_at", ""))
        for row in rows:
            if args.json:
                show(row)
            else:
                when = (
                    datetime.fromisoformat(row["scheduled_at"]).strftime("%a %d %b %Y %H:%M")
                    if "scheduled_at" in row
                    else row["state"]
                )
                print(f"{when:<22} {row['video_id']}  {row['title']}")
        return

    if args.action == "approve":
        for job in expand_jobs(args.jobs, args.only):
            show({"topic": job.name, "status": record_approval(job, args.note, args.review_limit)})
        return

    if args.action in {"check", "reschedule", "unschedule"}:
        _change_existing(args, cfg)
        return

    if args.action == "update":
        _update_videos(args, cfg)
        return

    if args.action == "schedule":
        _schedule_videos(args, cfg)
        return

    if args.action == "upload":
        if args.video_file is not None:
            _upload_direct_file(args, cfg)
            return
        if not args.jobs:
            raise ValueError("Provide a job/batch directory, or pass --file <video.mp4>.")
        jobs = expand_jobs(args.jobs, args.only)
        media = [_resolve_job_media(job, args, cfg) for job in jobs]
        _upload_jobs(args, jobs, media, cfg)
        return

    if args.action == "plan":
        jobs = expand_jobs(args.jobs, args.only)
        media = [_resolve_job_media(job, args, cfg) for job in jobs]
        if args.at and len(jobs) > 1:
            raise ValueError("--at applies to a single job. Use --from and --time for a batch.")
        at_time = args.time or cfg.parsed_default_time
        times = (
            [requested_time(args.at, tz)]
            if args.at
            else free_slots(len(jobs), [], tz, start=args.start, at_time=at_time)
        )
        for (_, video, captions, _), slot in zip(media, times):
            show(
                {
                    "channel": cfg.channel_id,
                    "mp4": str(video),
                    "srt": str(captions) if captions is not None else None,
                    "earliest_local_slot": slot.isoformat(),
                }
            )
        return

    raise ValueError(f"Unsupported command: {args.action}")


def main(argv: Sequence[str] | None = None, *, default_config: Path | None = None) -> None:
    args = parse_args(argv)
    if default_config is not None and args.config is None and not os.environ.get("YOUTUBE_CLI_CONFIG"):
        args.config = default_config
    config = _config_from_args(args)
    config.auth_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(config.auth_dir / "lock", "a", opener=private_open) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        run(args, config=config)


def entrypoint(argv: Sequence[str] | None = None, *, default_config: Path | None = None) -> None:
    try:
        main(argv, default_config=default_config)
    except (OSError, ValueError, KeyError, IndexError) as error:
        sys.exit(str(error))
    except Exception as error:
        try:
            from google.auth.exceptions import RefreshError
            from googleapiclient.errors import HttpError
        except ImportError:
            raise

        if isinstance(error, RefreshError):
            sys.exit("The YouTube sign-in has expired or was revoked. Run the auth command and sign in again.")
        if not isinstance(error, HttpError):
            raise
        sys.exit(f"YouTube API error ({error.resp.status}): {error.reason}")
