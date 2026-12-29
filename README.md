# youtube-cli

Reusable YouTube Data API v3 CLI for uploading, inspecting, updating, and scheduling videos — supporting both:

1. **Direct standalone uploads** (`--file`, `--video-id`) with zero project scaffolding.
2. **Batch & review-gated publishing pipelines** (`batch.json`, SHA-256 verification, idempotent ledgers, and daily slot scheduling).

## Installation

Requires Python 3.11+.

```sh
python3.11 -m venv .venv
.venv/bin/pip install -e .
```

Or install directly from GitHub (or a local checkout) into another repo's virtualenv:

```sh
.local/youtube-venv/bin/pip install git+https://github.com/bicendinh/youtube-cli.git
# or editable local checkout:
.local/youtube-venv/bin/pip install -e /path/to/youtube-cli
```

## Google Cloud OAuth Setup

1. Enable **YouTube Data API v3** in Google Cloud Console.
2. Create a **Desktop app** OAuth client and download its JSON.
3. Save it as `client.json` inside your configured `auth_dir` (default: `~/.config/youtube-cli/client.json`).
4. Authorize once:

```sh
youtube-cli auth
youtube-cli status
```

Tokens and lock files are stored in `auth_dir` with owner-only (`0600`) permissions.

## Per-Project Configuration (`youtube-cli.json`)

`youtube-cli` automatically searches upward from the current working directory (stopping at `.git`) for `youtube-cli.json`. You can also pass `--config <path>` or set `YOUTUBE_CLI_CONFIG`.

```json
{
  "channel_id": "UC_YOUR_CHANNEL_ID",
  "auth_dir": ".local/youtube",
  "timezone": "Asia/Ho_Chi_Minh",
  "default_time": "08:00",
  "default_language": "en-US",
  "default_audio_language": "en-US",
  "caption_name": "English",
  "category_id": "24",
  "url_format": "https://www.youtube.com/shorts/{video_id}",
  "require_review": true,
  "publishable_statuses": [
    "sample_target_review_passed",
    "best_effort_limited"
  ]
}
```

### Configuration Precedence

`CLI flags` > `Environment variables` > `youtube-cli.json` > `Defaults`

| Setting | Env Var | CLI Flag | Default |
| --- | --- | --- | --- |
| Config file | `YOUTUBE_CLI_CONFIG` | `--config` | auto-discovered `youtube-cli.json` |
| Channel lock | `YOUTUBE_CLI_CHANNEL_ID` | `--channel-id` | none (requires OAuth to resolve to 1 channel) |
| Auth directory | `YOUTUBE_CLI_AUTH_DIR` | `--auth-dir` | `~/.config/youtube-cli` |
| Timezone | `YOUTUBE_CLI_TIMEZONE` | `--timezone` | `UTC` |
| Default publish time | `YOUTUBE_CLI_DEFAULT_TIME` | *(per-command `--time`)* | `08:00` |
| Default language | `YOUTUBE_CLI_LANGUAGE` | `--language` | `en-US` |
| Default audio language | `YOUTUBE_CLI_AUDIO_LANGUAGE` | — | same as `default_language` |
| Caption track name | `YOUTUBE_CLI_CAPTION_NAME` | `--caption-name` | `English` |
| Category ID | `YOUTUBE_CLI_CATEGORY_ID` | `--category-id` | `24` |
| URL template | `YOUTUBE_CLI_URL_FORMAT` | — | `https://www.youtube.com/watch?v={video_id}` |
| Batch review gate | `YOUTUBE_CLI_REQUIRE_REVIEW` | — | `true` |

Relative `auth_dir` paths inside `youtube-cli.json` are resolved relative to the directory containing `youtube-cli.json`.

## Usage

### Mode 1: Direct Video Upload & Scheduling

Upload any standalone MP4 (with optional SRT captions and optional idempotent ledger):

```sh
youtube-cli upload \
  --file ./video.mp4 \
  --captions ./video.srt \
  --title "My Video Title" \
  --description "Short description" \
  --tags "tag1,tag2" \
  --dry-run

youtube-cli upload \
  --file ./video.mp4 \
  --captions ./video.srt \
  --title "My Video Title" \
  --description "Short description" \
  --synthetic-media
```

Check, schedule, update, reschedule, or unschedule by `--video-id`:

```sh
youtube-cli check --video-id <VIDEO_ID>
youtube-cli schedule --video-id <VIDEO_ID> --at 2027-01-10T09:00 --checks-cleared
youtube-cli update --video-id <VIDEO_ID> --title "Updated Title"
youtube-cli reschedule --video-id <VIDEO_ID> --at 2027-01-12T09:00
youtube-cli unschedule --video-id <VIDEO_ID>
```

### Mode 2: Batch / Review-Gated Publishing

Works on single job directories or batch directories containing `batch.json` (`{"topics": [{"id": "..."}]}`):

```sh
youtube-cli list --state scheduled
youtube-cli plan runs/<batch> --from 2027-01-03 --time 20:00
youtube-cli upload runs/<batch> --dry-run
youtube-cli upload runs/<batch>
youtube-cli check runs/<batch>
youtube-cli schedule runs/<batch> --from 2027-01-03 --time 20:00 --dry-run
youtube-cli schedule runs/<batch> --from 2027-01-03 --time 20:00 --checks-cleared
```

For owner-approved full-length previews:

```sh
youtube-cli approve runs/<batch> --note "<owner's words and disclosed limits>"
youtube-cli upload runs/<batch> --owner-approved-preview
youtube-cli schedule runs/<batch> --owner-approved-preview --from 2027-01-03 --time 20:00 --checks-cleared
```

For batch workflows that do not use review/acceptance JSON files, set `"require_review": false` in `youtube-cli.json`.

## Running Tests

Offline unit tests require no network access or credentials:

```sh
PYTHONPATH=src python3.11 -m unittest discover -s tests -v
```
