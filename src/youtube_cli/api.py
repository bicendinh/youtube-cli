"""YouTube Data API v3 authentication and video operations."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from youtube_cli.config import ProjectConfig
from youtube_cli.jobs import read_json, save_json
from youtube_cli.scheduling import local_time

SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]


def connect(config: ProjectConfig, *, login: bool = False) -> tuple[Any, str, str]:
    """Authenticate and return (api, channel_id, uploads_playlist_id)."""
    from google.oauth2.credentials import Credentials
    from google_auth_httplib2 import AuthorizedHttp
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    from httplib2 import Http

    token = config.auth_dir / "token.json"
    client = config.auth_dir / "client.json"
    if login:
        if not client.is_file():
            raise ValueError(f"Save the Desktop OAuth client JSON at {client}.")
        credentials = InstalledAppFlow.from_client_secrets_file(str(client), SCOPES).run_local_server(
            host="127.0.0.1",
            port=0,
            prompt="consent",
            authorization_prompt_message="",
            timeout_seconds=600,
        )
    else:
        if not token.is_file():
            raise ValueError(f"Authorize the YouTube channel first with the auth command (expected {token}).")
        credentials = Credentials.from_authorized_user_file(str(token), SCOPES)
    transport = AuthorizedHttp(credentials, http=Http(timeout=15))
    api = build("youtube", "v3", http=transport, cache_discovery=False)
    matches = api.channels().list(part="contentDetails", mine=True).execute(num_retries=2).get("items", [])
    if config.channel_id:
        channel = next((entry for entry in matches if entry["id"] == config.channel_id), None)
        if channel is None or len(matches) != 1:
            raise ValueError(f"OAuth did not resolve exclusively to configured channel {config.channel_id}.")
    else:
        if len(matches) != 1:
            raise ValueError(
                "OAuth did not resolve to a single channel. Set channel_id in youtube-cli.json or pass --channel-id."
            )
        channel = matches[0]
    save_json(token, json.loads(credentials.to_json()))
    return api, channel["id"], channel["contentDetails"]["relatedPlaylists"]["uploads"]


def iter_uploads(api: Any, playlist: str):
    """Yield video resources from a channel's uploads playlist."""
    page = None
    while True:
        listing = api.playlistItems().list(
            part="contentDetails",
            playlistId=playlist,
            maxResults=50,
            pageToken=page,
        ).execute()
        ids = [entry["contentDetails"]["videoId"] for entry in listing.get("items", [])]
        if ids:
            yield from api.videos().list(part="snippet,status", id=",".join(ids)).execute().get("items", [])
        page = listing.get("nextPageToken")
        if page is None:
            return


def fetch_videos(api: Any, ids: Iterable[str], channel_id: str, part: str = "snippet,status") -> list[dict[str, Any]]:
    """Read videos by ID, in the given order, and confirm that they belong to the connected channel."""
    id_list, found = list(ids), {}
    for start in range(0, len(id_list), 50):
        chunk = ",".join(id_list[start : start + 50])
        for entry in api.videos().list(part=part, id=chunk).execute().get("items", []):
            found[entry["id"]] = entry
    for video_id in id_list:
        if video_id not in found:
            raise ValueError(f"YouTube did not find video {video_id}.")
        if found[video_id]["snippet"]["channelId"] != channel_id:
            raise ValueError(f"Video {video_id} does not belong to channel {channel_id}.")
    return [found[video_id] for video_id in id_list]


def video_summary(entry: dict[str, Any], tz: ZoneInfo) -> dict[str, Any]:
    status = entry["status"]
    slot = status.get("publishAt")
    return {
        "video_id": entry["id"],
        "title": entry["snippet"]["title"],
        "state": "scheduled" if slot else status["privacyStatus"],
        "upload_status": status["uploadStatus"],
        **({"scheduled_at": local_time(slot, tz).isoformat()} if slot else {}),
    }


def video_restrictions(entry: dict[str, Any]) -> list[str]:
    """List the problems that the Data API reports. Copyright and ad checks are only visible in Studio."""
    status, details = entry["status"], entry.get("contentDetails", {})
    issues = []
    if status["uploadStatus"] != "processed":
        issues.append(f"upload status: {status['uploadStatus']}")
    issues += [f"{key}: {status[key]}" for key in ("rejectionReason", "failureReason") if status.get(key)]
    issues += [
        f"{key}: {json.dumps(details[key])}"
        for key in ("regionRestriction", "contentRating")
        if details.get(key)
    ]
    suggestions = entry.get("suggestions", {})
    issues += [
        f"{key}: {', '.join(suggestions[key])}"
        for key in ("processingErrors", "processingWarnings")
        if suggestions.get(key)
    ]
    return issues


def writable_status(status: dict[str, Any]) -> dict[str, Any]:
    # An omitted containsSyntheticMedia keeps its stored value. The API never returns it from videos.list.
    preserved = (
        "privacyStatus",
        "publishAt",
        "embeddable",
        "publicStatsViewable",
        "license",
        "selfDeclaredMadeForKids",
    )
    return {key: status[key] for key in preserved if key in status}


def push_metadata(
    api: Any,
    entry: dict[str, Any],
    metadata: dict[str, Any],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply full or partial metadata to an existing upload while keeping its schedule and untouched fields."""
    old = entry["snippet"]
    snippet = {
        key: old[key]
        for key in ("title", "description", "categoryId", "tags", "defaultLanguage", "defaultAudioLanguage")
        if key in old
    }
    for key in ("title", "description"):
        if key in metadata:
            snippet[key] = metadata[key]
    if "categoryId" in metadata:
        snippet["categoryId"] = str(metadata["categoryId"])
    if "tags" in metadata:
        snippet["tags"] = list(metadata["tags"])
    if "defaultLanguage" in metadata:
        snippet["defaultLanguage"] = metadata["defaultLanguage"]
    if "defaultAudioLanguage" in metadata:
        snippet["defaultAudioLanguage"] = metadata["defaultAudioLanguage"]

    changes = [
        key
        for key in ("title", "description", "categoryId")
        if key in metadata and str(old.get(key, "")).strip() != str(snippet.get(key, "")).strip()
    ]
    if "tags" in metadata and old.get("tags", []) != snippet.get("tags", []):
        changes.append("tags")
    if "madeForKids" in metadata and entry["status"].get("selfDeclaredMadeForKids") != metadata["madeForKids"]:
        changes.append("madeForKids")

    if dry_run:
        result: dict[str, Any] = {"would_change": changes}
        if "containsSyntheticMedia" in metadata:
            result["note"] = "containsSyntheticMedia is sent again; YouTube does not let it be read."
        return result

    status = writable_status(entry["status"])
    if "madeForKids" in metadata:
        status["selfDeclaredMadeForKids"] = metadata["madeForKids"]
    if "containsSyntheticMedia" in metadata:
        status["containsSyntheticMedia"] = metadata["containsSyntheticMedia"]

    parts = ["snippet", "status"]
    body: dict[str, Any] = {"id": entry["id"], "snippet": snippet, "status": status}
    if "hasPaidProductPlacement" in metadata:
        parts.append("paidProductPlacementDetails")
        body["paidProductPlacementDetails"] = {"hasPaidProductPlacement": metadata["hasPaidProductPlacement"]}

    updated = api.videos().update(part=",".join(parts), body=body).execute()
    if updated["status"].get("publishAt") != entry["status"].get("publishAt"):
        raise ValueError(f"{entry['id']}: the schedule changed during the update. Inspect it in Studio.")
    response: dict[str, Any] = {"changed": changes}
    if "containsSyntheticMedia" in metadata:
        response["containsSyntheticMedia"] = updated["status"].get("containsSyntheticMedia")
    return response


def unschedule_video(api: Any, entry: dict[str, Any]) -> str:
    if not entry["status"].get("publishAt"):
        return "not scheduled"
    body = writable_status(entry["status"])
    del body["publishAt"]
    status = api.videos().update(part="status", body={"id": entry["id"], "status": body}).execute()["status"]
    if status.get("publishAt") or status["privacyStatus"] != "private":
        raise ValueError(f"{entry['id']}: YouTube did not confirm the cancelled schedule. Inspect it in Studio.")
    return "private"


def _media_upload(path: Path, mimetype: str, *, resumable: bool = False) -> Any:
    from googleapiclient.http import MediaFileUpload

    return MediaFileUpload(str(path), mimetype=mimetype, resumable=resumable)


def upload_video(
    api: Any,
    videos: Iterable[dict[str, Any]],
    *,
    video: Path,
    captions: Path | None,
    hashes: dict[str, str],
    metadata: dict[str, Any],
    config: ProjectConfig,
    ledger: Path | None = None,
) -> tuple[str, dict[str, Any]]:
    """Upload a video (and optional SRT captions), tracking idempotent progress when a ledger path is given."""

    if ledger is not None and ledger.exists():
        state = read_json(ledger)
        if any(state.get(key) != val for key, val in hashes.items()):
            raise ValueError("The previous upload record belongs to different media.")
        if not state.get("video_id"):
            raise ValueError("A prior upload did not return an ID. Check Studio before retrying.")
    else:
        if any(v["snippet"]["title"] == metadata["title"] for v in videos):
            raise ValueError("An upload with this title already exists on the channel. Check Studio.")
        language = metadata.get("defaultLanguage", config.default_language)
        audio_language = metadata.get("defaultAudioLanguage", config.default_audio_language)
        snippet: dict[str, Any] = {
            "title": metadata["title"],
            "description": metadata["description"],
            "categoryId": str(metadata.get("categoryId", config.category_id)),
            "defaultLanguage": language,
            "defaultAudioLanguage": audio_language,
        }
        if "tags" in metadata:
            snippet["tags"] = list(metadata["tags"])
        status = {
            "privacyStatus": metadata.get("privacyStatus", "private"),
            "selfDeclaredMadeForKids": metadata["madeForKids"],
            "containsSyntheticMedia": metadata["containsSyntheticMedia"],
            "embeddable": True,
            "publicStatsViewable": True,
            "license": "youtube",
        }
        paid = {"hasPaidProductPlacement": metadata["hasPaidProductPlacement"]}
        if ledger is not None:
            save_json(ledger, hashes)
        response = api.videos().insert(
            part="snippet,status,paidProductPlacementDetails",
            body={"snippet": snippet, "status": status, "paidProductPlacementDetails": paid},
            media_body=_media_upload(video, "video/mp4", resumable=True),
        ).execute(num_retries=3)
        state = {
            **hashes,
            "video_id": response["id"],
            "containsSyntheticMedia": response.get("status", {}).get("containsSyntheticMedia"),
        }
        if ledger is not None:
            save_json(ledger, state)

    video_id = state["video_id"]
    if captions is not None:
        language = metadata.get("defaultLanguage", config.default_language)
        tracks = api.captions().list(part="snippet", videoId=video_id).execute().get("items", [])
        if not any(
            t["snippet"]["name"] == config.caption_name and t["snippet"]["language"] == language
            for t in tracks
        ):
            api.captions().insert(
                part="snippet",
                body={
                    "snippet": {
                        "videoId": video_id,
                        "language": language,
                        "name": config.caption_name,
                        "isDraft": False,
                    },
                },
                media_body=_media_upload(captions, "application/octet-stream"),
            ).execute()
        state = {**state, "captions_uploaded": True}
        if ledger is not None:
            save_json(ledger, state)
    return video_id, state


def schedule_video(
    api: Any,
    video_id: str,
    slot: datetime,
    *,
    channel_id: str,
    tz: ZoneInfo,
    reschedule: bool = False,
    now: datetime | None = None,
) -> datetime:
    """Schedule or reschedule a private, processed video to a future publication slot."""
    entries = api.videos().list(part="snippet,status", id=video_id).execute().get("items", [])
    if not entries:
        raise ValueError("YouTube did not find the requested video.")
    entry = entries[0]
    status = entry["status"]
    if entry["snippet"]["channelId"] != channel_id or status["privacyStatus"] != "private":
        raise ValueError(f"The video must be private and belong to channel {channel_id}.")
    if status["uploadStatus"] != "processed":
        raise ValueError("YouTube is still processing the video or rejected the upload.")
    existing = status.get("publishAt")
    if reschedule and not existing:
        raise ValueError("Rescheduling requires a video with an existing publication time.")
    if existing:
        previous_slot = local_time(existing, tz)
        if not reschedule or previous_slot == slot:
            return previous_slot
    current = now or datetime.now(tz)
    if slot <= current:
        raise ValueError("The slot has passed. Choose a future time.")
    body = writable_status(status)
    body.update(privacyStatus="private", publishAt=slot.astimezone(timezone.utc).isoformat())
    updated = api.videos().update(part="status", body={"id": video_id, "status": body}).execute()
    result = updated["status"]
    if (
        result["privacyStatus"] != "private"
        or not result.get("publishAt")
        or datetime.fromisoformat(result["publishAt"].replace("Z", "+00:00")) != slot
    ):
        raise ValueError("YouTube did not confirm the requested schedule. Inspect this upload in Studio.")
    return slot
