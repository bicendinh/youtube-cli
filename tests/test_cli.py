"""Offline unit tests for youtube-cli."""

from __future__ import annotations

import contextlib
from datetime import date, datetime, time, timedelta
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from youtube_cli import api as yt_api
from youtube_cli import cli
from youtube_cli.config import ProjectConfig, load_config
from youtube_cli.jobs import digest, expand_jobs
from youtube_cli.scheduling import free_slots, requested_time

TEST_CHANNEL = "UC_TEST_CHANNEL_001"
TEST_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
TOMORROW = datetime.now(TEST_TZ).date() + timedelta(days=1)


def iso(day: date, hour: int = 20, tz: ZoneInfo = TEST_TZ) -> str:
    return datetime.combine(day, time(hour), tz).isoformat()


class Call:
    def __init__(self, function):
        self.execute = lambda **_: function()


class FakeYouTube:
    """In-memory fake mirroring the YouTube Data API rules that youtube-cli relies on."""

    def __init__(self, channel_id: str = TEST_CHANNEL):
        self.channel_id = channel_id
        self.store: dict[str, dict] = {}
        self.disclosed: dict[str, bool | None] = {}
        self.tracks: dict[str, list[dict]] = {}
        self.writes: list[tuple[str, str]] = []
        self.fail_on: str | None = None

    def add(self, video_id: str, title: str = "Old", publish: str | None = None, privacy: str = "private", **status):
        self.store[video_id] = {
            "id": video_id,
            "snippet": {
                "title": title,
                "description": "Old text",
                "channelId": self.channel_id,
                "categoryId": "24",
                "tags": ["alarm"],
                "defaultLanguage": "en-US",
                "defaultAudioLanguage": "en-US",
            },
            "status": {
                "privacyStatus": privacy,
                "uploadStatus": "processed",
                "embeddable": True,
                "publicStatsViewable": True,
                "license": "youtube",
                "selfDeclaredMadeForKids": False,
                **({"publishAt": publish} if publish else {}),
                **status,
            },
        }

    def copy(self, value):
        return json.loads(json.dumps(value))

    def videos(self):
        api = self

        class Videos:
            def list(self, part, id):
                return Call(lambda: {"items": [api.copy(api.store[v]) for v in id.split(",") if v in api.store]})

            def insert(self, part, body, media_body):
                def go():
                    video_id = f"new{len(api.store)}"
                    api.writes.append(("insert", video_id))
                    api.add(
                        video_id,
                        body["snippet"]["title"],
                        privacy=body["status"].get("privacyStatus", "private"),
                    )
                    api.store[video_id]["snippet"].update(body["snippet"])
                    api.disclosed[video_id] = body["status"]["containsSyntheticMedia"]
                    return {"id": video_id, "status": {"containsSyntheticMedia": api.disclosed[video_id]}}

                return Call(go)

            def update(self, part, body):
                def go():
                    if api.fail_on == body["id"]:
                        raise ValueError("network failure")
                    api.writes.append(("update", body["id"]))
                    entry = api.store[body["id"]]
                    if "snippet" in body:
                        entry["snippet"] = {"channelId": api.channel_id, **body["snippet"]}
                    status = dict(body["status"])
                    api.disclosed[body["id"]] = status.pop("containsSyntheticMedia", api.disclosed.get(body["id"]))
                    entry["status"] = {
                        "uploadStatus": "processed",
                        "embeddable": False,
                        "publicStatsViewable": False,
                        **status,
                    }
                    result = api.copy(entry)
                    result["status"]["containsSyntheticMedia"] = api.disclosed[body["id"]]
                    return result

                return Call(go)

        return Videos()

    def captions(self):
        api = self

        class Captions:
            def list(self, part, videoId):
                return Call(lambda: {"items": api.tracks.get(videoId, [])})

            def insert(self, part, body, media_body):
                return Call(lambda: api.tracks.setdefault(body["snippet"]["videoId"], []).append(body))

        return Captions()


class ConfigTest(unittest.TestCase):
    def test_config_precedence_and_relative_auth_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            nested = root / "runs" / "batch"
            nested.mkdir(parents=True)
            cfg_file = root / "youtube-cli.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "channel_id": "UC_FROM_FILE",
                        "auth_dir": ".local/yt",
                        "timezone": "Asia/Ho_Chi_Minh",
                        "default_time": "09:30",
                        "default_language": "en-US",
                        "caption_name": "Project English",
                        "url_format": "https://www.youtube.com/shorts/{video_id}",
                        "require_review": False,
                    }
                )
            )
            discovered = load_config(cwd=nested, env={})
            self.assertEqual(discovered.channel_id, "UC_FROM_FILE")
            self.assertEqual(discovered.auth_dir, (root / ".local" / "yt").resolve())
            self.assertEqual(discovered.timezone, "Asia/Ho_Chi_Minh")
            self.assertEqual(discovered.parsed_default_time, time(9, 30))
            self.assertEqual(discovered.caption_name, "Project English")
            self.assertFalse(discovered.require_review)
            self.assertEqual(discovered.video_url("abc"), "https://www.youtube.com/shorts/abc")

            env_override = load_config(
                cwd=nested,
                env={"YOUTUBE_CLI_CHANNEL_ID": "UC_FROM_ENV", "YOUTUBE_CLI_TIMEZONE": "UTC"},
            )
            self.assertEqual(env_override.channel_id, "UC_FROM_ENV")
            self.assertEqual(env_override.timezone, "UTC")

            cli_override = load_config(
                cwd=nested,
                env={"YOUTUBE_CLI_CHANNEL_ID": "UC_FROM_ENV"},
                overrides={"channel_id": "UC_FROM_CLI"},
            )
            self.assertEqual(cli_override.channel_id, "UC_FROM_CLI")

    def test_invalid_timezone_or_missing_config_raises(self):
        with self.assertRaisesRegex(ValueError, "Invalid IANA timezone"):
            load_config(env={}, overrides={"timezone": "Not/A_Zone"})
        with self.assertRaisesRegex(ValueError, "Config file not found"):
            load_config(config_path="/nonexistent/youtube-cli.json", env={})


class CliWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.batch = self.root / "batch"
        self.api = FakeYouTube(channel_id=TEST_CHANNEL)
        self.config = ProjectConfig(
            channel_id=TEST_CHANNEL,
            auth_dir=self.root / ".auth",
            timezone="Asia/Ho_Chi_Minh",
            default_time="08:00",
            default_language="en-US",
            default_audio_language="en-US",
            caption_name="Project English",
            category_id="24",
            url_format="https://www.youtube.com/shorts/{video_id}",
            require_review=True,
        )
        for name, value in (
            ("connect", lambda cfg, login=False: (self.api, cfg.channel_id or TEST_CHANNEL, "playlist")),
            ("iter_uploads", lambda api, playlist: list(self.api.store.values())),
            ("_media_upload", lambda path, mimetype, resumable=False: {"path": str(path), "mimetype": mimetype}),
        ):
            patch = mock.patch.object(yt_api, name, value)
            patch.start()
            self.addCleanup(patch.stop)

        topics = ["second", "first", "third"]
        self.batch.mkdir()
        (self.batch / "batch.json").write_text(json.dumps({"topics": [{"id": topic} for topic in topics]}))
        for topic in topics:
            output = self.batch / topic / "output"
            output.mkdir(parents=True)
            (output / "preview.mp4").write_bytes(topic.encode())
            (output / "preview.srt").write_text(f"1\n{topic}\n")
            (output / "preview-report.json").write_text(
                json.dumps({"output_sha256": digest(output / "preview.mp4"), "full_decode": "pass"})
            )
            (output.parent / "youtube-metadata.json").write_text(
                json.dumps(
                    {
                        "title": f"Title {topic}",
                        "description": "Text",
                        "madeForKids": False,
                        "containsSyntheticMedia": True,
                        "hasPaidProductPlacement": False,
                    }
                )
            )

    def run_cli(self, *args, config: ProjectConfig | None = None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            cli.run(cli.parse_args([str(arg) for arg in args]), config=config or self.config)
        return [json.loads(line) for line in out.getvalue().splitlines() if line.startswith("{")]

    def uploaded(self):
        self.run_cli("approve", self.batch, "--note", "Approved")
        self.run_cli("upload", self.batch, "--owner-approved-preview")
        self.api.writes.clear()

    def schedule(self, *extra, checks=("--checks-cleared",)):
        return self.run_cli(
            "schedule",
            self.batch,
            "--owner-approved-preview",
            "--from",
            TOMORROW,
            "--time",
            "20:00",
            *checks,
            *extra,
        )

    def record(self, topic: str):
        return json.loads((self.batch / topic / "output" / "youtube-upload.json").read_text())

    def test_batch_upload_and_schedule_keep_topic_order_and_skip_taken_days(self):
        self.api.add("taken", publish=iso(TOMORROW + timedelta(days=1), 8))
        self.uploaded()
        rows = self.schedule()
        self.assertEqual(
            [row["scheduled_at"] for row in rows],
            [iso(TOMORROW), iso(TOMORROW + timedelta(days=2)), iso(TOMORROW + timedelta(days=3))],
        )
        saved = json.loads((self.batch / "youtube-schedule.json").read_text())
        self.assertEqual([row["topic"] for row in saved], ["second", "first", "third"])
        self.assertEqual(self.record("second")["studio_checks"], "cleared")
        self.assertTrue(all(self.api.disclosed[row["video_id"]] for row in rows))
        # Caption track uses configured caption_name.
        first_vid = self.record("second")["video_id"]
        self.assertEqual(self.api.tracks[first_vid][0]["snippet"]["name"], "Project English")

    def test_schedule_requires_checks_or_a_recorded_reason(self):
        self.uploaded()
        with self.assertRaisesRegex(ValueError, "Studio checks"):
            self.schedule(checks=())
        self.schedule(checks=("--skip-studio-checks", "Owner said go"))
        self.assertEqual(self.record("first")["studio_checks"], "skipped: Owner said go")

    def test_dry_runs_change_nothing(self):
        self.uploaded()
        before = self.api.copy(self.api.store)
        self.assertEqual({row["status"] for row in self.schedule("--dry-run", checks=())}, {"would schedule"})
        self.run_cli("upload", self.batch, "--owner-approved-preview", "--dry-run")
        self.run_cli("update", self.batch, "--dry-run")
        self.run_cli("unschedule", self.batch, "--dry-run")
        self.assertEqual((self.api.writes, self.api.store), ([], before))
        self.assertFalse((self.batch / "youtube-schedule.json").exists())

    def test_rerun_after_a_failure_finishes_the_batch(self):
        self.uploaded()
        self.api.fail_on = self.record("third")["video_id"]
        with self.assertRaisesRegex(ValueError, "network failure"):
            self.schedule()
        self.assertEqual(len(json.loads((self.batch / "youtube-schedule.json").read_text())), 2)
        self.api.fail_on = None
        self.api.writes.clear()
        rows = self.schedule()
        self.assertEqual(len(self.api.writes), 1)
        self.assertEqual(
            [row["scheduled_at"] for row in rows],
            [iso(TOMORROW + timedelta(days=offset)) for offset in range(3)],
        )

    def test_one_changed_file_stops_the_whole_batch(self):
        self.uploaded()
        (self.batch / "third" / "output" / "preview.mp4").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            self.schedule()
        with self.assertRaisesRegex(ValueError, "render report"):
            self.run_cli("approve", self.batch / "third", "--note", "Approved")
        self.assertEqual(self.api.writes, [])

    def test_unapproved_preview_is_refused(self):
        with self.assertRaises(OSError):
            self.run_cli("upload", self.batch, "--owner-approved-preview")
        self.assertEqual(self.api.writes, [])

    def test_update_keeps_schedule_tags_and_disclosure(self):
        self.uploaded()
        self.schedule()
        path = self.batch / "first" / "youtube-metadata.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "title": "Better title"}))
        slot = self.api.store[self.record("first")["video_id"]]["status"]["publishAt"]
        (row,) = self.run_cli("update", self.batch, "--only", "first")
        entry = self.api.store[row["video_id"]]
        self.assertEqual((entry["snippet"]["title"], entry["snippet"]["tags"]), ("Better title", ["alarm"]))
        self.assertEqual((entry["status"]["publishAt"], entry["status"]["embeddable"]), (slot, True))
        self.assertTrue(row["containsSyntheticMedia"])

    def test_reschedule_and_unschedule_update_the_records(self):
        self.uploaded()
        self.schedule()
        later = iso(TOMORROW + timedelta(days=30))
        self.run_cli("reschedule", self.batch / "first", "--at", later)
        self.assertEqual(self.record("first")["scheduled_at"], later)
        self.run_cli("unschedule", self.batch, "--only", "first")
        self.assertNotIn("publishAt", self.api.store[self.record("first")["video_id"]]["status"])
        saved = {row["topic"]: row for row in json.loads((self.batch / "youtube-schedule.json").read_text())}
        self.assertIsNone(saved["first"]["scheduled_at"])
        self.assertIsNotNone(saved["second"]["scheduled_at"])

    def test_check_reports_api_issues_and_exits_nonzero(self):
        self.api.add("bad", rejectionReason="copyright")
        self.api.add("good")
        self.assertEqual(self.run_cli("check", "--video-id", "good")[0]["issues"], [])
        with self.assertRaises(SystemExit):
            self.run_cli("check", "--video-id", "bad")

    def test_foreign_and_unknown_videos_are_refused(self):
        self.api.add("foreign")
        self.api.store["foreign"]["snippet"]["channelId"] = "someone-else"
        for video_id in ("foreign", "missing"):
            with self.assertRaises(ValueError):
                self.run_cli("unschedule", "--video-id", video_id)

    def test_direct_file_upload_schedule_and_update_without_review_files(self):
        video_file = self.root / "standalone.mp4"
        video_file.write_bytes(b"standalone-video-bytes")
        srt_file = self.root / "standalone.srt"
        srt_file.write_text("1\n00:00:00,000 --> 00:00:02,000\nHello\n")
        ledger = self.root / "upload-ledger.json"

        # Dry run first
        (dry,) = self.run_cli(
            "upload",
            "--file",
            video_file,
            "--title",
            "Standalone Clip",
            "--description",
            "Direct upload without review JSONs",
            "--tags",
            "demo,clip",
            "--dry-run",
        )
        self.assertEqual(dry["status"], "ready")
        self.assertEqual(self.api.writes, [])

        # Real upload with optional captions and ledger
        (uploaded,) = self.run_cli(
            "upload",
            "--file",
            video_file,
            "--captions",
            srt_file,
            "--ledger",
            ledger,
            "--title",
            "Standalone Clip",
            "--description",
            "Direct upload without review JSONs",
            "--tags",
            "demo,clip",
            "--synthetic-media",
        )
        vid = uploaded["video_id"]
        self.assertEqual(uploaded["subtitles"], "en-US")
        self.assertTrue(uploaded["containsSyntheticMedia"])
        self.assertEqual(self.api.store[vid]["snippet"]["tags"], ["demo", "clip"])
        self.assertTrue(ledger.is_file())

        # Schedule directly by --video-id
        (scheduled,) = self.run_cli(
            "schedule",
            "--video-id",
            vid,
            "--at",
            iso(TOMORROW, 18),
            "--checks-cleared",
        )
        self.assertEqual(scheduled["scheduled_at"], iso(TOMORROW, 18))

        # Partial inline update by --video-id preserves description and schedule
        (updated,) = self.run_cli(
            "update",
            "--video-id",
            vid,
            "--title",
            "Standalone Clip v2",
        )
        self.assertEqual(updated["changed"], ["title"])
        self.assertEqual(self.api.store[vid]["snippet"]["title"], "Standalone Clip v2")
        self.assertEqual(self.api.store[vid]["snippet"]["description"], "Direct upload without review JSONs")
        self.assertIn("publishAt", self.api.store[vid]["status"])

    def test_direct_file_upload_without_captions(self):
        video_file = self.root / "nocap.mp4"
        video_file.write_bytes(b"video-only")
        (uploaded,) = self.run_cli(
            "upload",
            "--file",
            video_file,
            "--title",
            "No Captions Video",
            "--description",
            "Uploaded directly without SRT",
        )
        self.assertNotIn("subtitles", uploaded)
        self.assertEqual(self.api.tracks, {})

    def test_batch_mode_with_require_review_disabled(self):
        cfg = ProjectConfig(
            channel_id=TEST_CHANNEL,
            auth_dir=self.root / ".auth",
            timezone="UTC",
            require_review=False,
        )
        job = self.root / "simple-job"
        job.mkdir()
        (job / "film.mp4").write_bytes(b"simple-film")
        (job / "youtube-metadata.json").write_text(
            json.dumps(
                {
                    "title": "Simple Job Video",
                    "description": "No review files needed",
                    "madeForKids": False,
                    "containsSyntheticMedia": False,
                    "hasPaidProductPlacement": False,
                }
            )
        )
        (uploaded,) = self.run_cli("upload", job, config=cfg)
        self.assertIn("private_video_id", uploaded)
        (scheduled,) = self.run_cli(
            "schedule",
            job,
            "--from",
            TOMORROW,
            "--checks-cleared",
            config=cfg,
        )
        self.assertTrue(scheduled["url"].startswith("https://www.youtube.com/watch?v="))

    def test_past_times_and_unknown_topics_are_refused(self):
        with self.assertRaisesRegex(ValueError, "passed"):
            requested_time("2020-01-01T08:00", TEST_TZ)
        self.assertGreater(free_slots(1, [], TEST_TZ, start=date(2020, 1, 1))[0], datetime.now(TEST_TZ))
        with self.assertRaisesRegex(ValueError, "No such topic"):
            expand_jobs([self.batch], ["nope"])

    def test_global_flags_work_before_and_after_subcommand(self):
        a = cli.parse_args(["--channel-id", "UC_A", "--timezone", "UTC", "list", "--state", "private"])
        b = cli.parse_args(["list", "--state", "private", "--channel-id", "UC_A", "--timezone", "UTC"])
        self.assertEqual((a.channel_id, a.timezone, a.state), ("UC_A", "UTC", "private"))
        self.assertEqual((b.channel_id, b.timezone, b.state), ("UC_A", "UTC", "private"))


if __name__ == "__main__":
    unittest.main()
