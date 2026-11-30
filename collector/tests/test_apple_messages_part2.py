import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from miroir_collector.config import load_config
from miroir_collector.errors import Failure
from miroir_collector.sources.apple_messages import AppleMessages, AppleMessagesCursor
from miroir_collector.state import State

from .masking_fixtures import MASKER
from .test_apple_messages_source import NOW, SCHEMA

SOURCE = "miroir_collector.sources.apple_messages"
SECOND = 1700000000


class AppleMessagesPart2Tests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.home = self.root / "restored home"
        self.attachments = self.home / "Library/Messages/Attachments"
        self.attachments.mkdir(parents=True)
        self.db = self.attachments.parent / "chat.db"
        self.out = self.root / "batch.gz"
        self.source = AppleMessages()
        self.script(SCHEMA)

    def script(self, sql):
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript(sql)

    def options(self, **options):
        return self.source.options_model.model_validate(
            {"database": str(self.db), "home": str(self.home), **options}
        )

    def collect_media_rows(self):
        return self.source.collect(
            self.options(media=True), None, self.out, NOW, masker=MASKER
        )

    def attachment(self, key, filename, contents=None):
        with closing(sqlite3.connect(self.db)) as db, db:
            rowid = db.execute(
                "INSERT INTO attachment(guid, filename) VALUES (?, ?)", (key, filename)
            ).lastrowid
            db.execute(
                "INSERT OR IGNORE INTO message(ROWID, guid, date) VALUES (1, 'first', 800000000)"
            )
            db.execute("INSERT INTO message_attachment_join VALUES (1, ?)", (rowid,))
        if contents is not None:
            (self.attachments / Path(filename).name).write_bytes(contents)

    def test_attachment_paths_and_counts(self):
        inside = "~/Library/Messages/Attachments/"
        self.attachment("have", inside + "Clip.MOV", b"movie")
        self.attachment("have", inside + "Clip.MOV")
        self.attachment("missing", inside + "missing.jpg")
        self.attachment("null-key", inside + "noextension", b"data")
        self.attachment("empty", inside + "empty.jpg", b"")
        self.attachment("folder", inside + "folder.jpg")
        (self.attachments / "folder.jpg").mkdir()
        outside = self.attachments.parent / "outside.jpg"
        outside.write_bytes(b"not an attachment")
        (self.attachments / "link.jpg").symlink_to(outside)
        self.attachment("absolute", str(outside))
        self.attachment("traversal", inside + "../outside.jpg")
        self.attachment("symlink", inside + "link.jpg")
        options = self.options(media=True)
        self.assertIn(self.attachments, self.source.source_dirs(options))
        media = self.source.media(options)
        self.assertIsNone(media.limit(None))
        cursor = self.collect_media_rows().cursor.acknowledged(0)
        with patch(
            f"{SOURCE}.time.time",
            return_value=(self.attachments / "Clip.MOV").stat().st_ctime + 120,
        ):
            page = media.page(media.start(), media.limit(cursor), 500, cursor=cursor)
            self.assertEqual(
                page.counts, {"examined": 5, "missing": 1, "invalid": 6, "too_large": 0}
            )
            self.assertEqual(
                [(i.key, i.path, i.size) for i in page.items],
                [("have.mov", self.attachments / "Clip.MOV", 5)],
            )
            self.assertIsNone(media.page(page.position, 2**62, 500, cursor=cursor))

    def test_attachment_position_ties_settling_and_late_files(self):
        stamps = {
            "z.jpg": SECOND,
            "a.jpg": SECOND,
            "big.jpg": SECOND + 1,
            "new.jpg": SECOND + 50,
        }
        stat = Path.stat

        def timed_stat(path, *args, **kwargs):
            info = stat(path, *args, **kwargs)
            if path.parent == self.attachments and path.name in stamps:
                return SimpleNamespace(
                    st_ctime=stamps[path.name],
                    st_size=info.st_size,
                    st_mode=info.st_mode,
                )
            return info

        for key in ("z", "a", "big", "new", "late"):
            self.attachment(
                key,
                str(self.attachments / f"{key}.jpg"),
                None if key == "late" else b"x" * (1048577 if key == "big" else 1),
            )
        media = self.source.media(self.options(media=True, media_max_mb=1))
        cursor = self.collect_media_rows().cursor.acknowledged(0)

        def page_after(after):
            return media.page(after, 2**62, 1, cursor=cursor)

        with (
            patch.object(Path, "stat", timed_stat),
            patch(f"{SOURCE}.time.time", return_value=SECOND + 62) as clock,
        ):
            page = page_after(0)
            self.assertEqual([i.key for i in page.items], ["a.jpg", "z.jpg"])
            self.assertEqual((page.position, page.more), (SECOND + 60, True))
            self.assertEqual(page.counts["missing"], 1)
            page = page_after(page.position)
            self.assertEqual(page.counts["missing"], 0)
            self.assertEqual(
                (page.position, page.more, page.items), (SECOND + 61, False, [])
            )
            self.assertEqual(page.counts["too_large"], 1)
            self.assertIsNone(page_after(page.position))
            clock.return_value = SECOND + 111
            page = page_after(page.position)
            self.assertEqual([i.key for i in page.items], ["new.jpg"])
            self.assertIsNone(page_after(page.position))
            (self.attachments / "late.jpg").write_bytes(b"late")
            stamps["late.jpg"] = SECOND + 60
            clock.return_value += 10
            self.assertEqual(
                [i.key for i in page_after(page.position).items], ["late.jpg"]
            )

    def test_unreadable_messages_database_for_media(self):
        self.attachment("sample", "~/Library/Messages/Attachments/sample.jpg")
        cursor = self.collect_media_rows().cursor.acknowledged(0)
        self.db.write_text("not SQLite")
        media = self.source.media(self.options(media=True))
        with self.assertRaises(Failure) as error:
            media.page(0, 2**62, 1, cursor=cursor)
        self.assertEqual(
            (error.exception.step, error.exception.reason), ("collect", "source")
        )

    def test_legacy_names_option_warns_and_still_collects(self):
        config_path = self.root / "collector.json"
        config_path.write_text(
            json.dumps(
                {
                    "state_dir": str(self.root / "state"),
                    "sources": [
                        {
                            "id": "messages",
                            "source": "apple_messages",
                            "receive_url": "https://miroir.example/receive",
                            "token_env": "TEST_TOKEN",
                            "options": {"database": str(self.db), "names": True},
                        }
                    ],
                }
            )
        )
        with self.assertLogs(SOURCE, "WARNING") as logs:
            (entry,) = load_config(config_path).sources
        self.assertEqual(
            [record.getMessage() for record in logs.records],
            ["names is no longer an option; contact names come from Nextcloud"],
        )
        self.assertNotIn("names", entry.options.model_dump())
        self.script("INSERT INTO message(guid, date) VALUES ('first', 800000000)")
        batch = entry.source.collect(entry.options, None, self.out, NOW, masker=MASKER)
        self.assertIsNotNone(batch)
        self.assertEqual(batch.counts["message"], 1)

    def test_legacy_cursor_drops_contacts_digest_on_next_write(self):
        state = State(self.root / "state")
        state.directory.mkdir()
        state.save_cursor({"message": 12, "contacts_digest": "a" * 64})
        cursor = AppleMessagesCursor.parse(state.read_cursor())
        self.assertEqual(cursor.public_status(), {"message": 12})

        self.script(
            "INSERT INTO message(ROWID, guid, date) VALUES "
            "(12, 'old', 800000000), (13, 'new', 800000001)"
        )
        batch = self.source.collect(
            self.options(), cursor, self.out, NOW, masker=MASKER
        )
        self.assertIsNotNone(batch)
        self.assertEqual(batch.counts["message"], 1)
        state.save_cursor(batch.cursor.acknowledged(NOW).model_dump(exclude_unset=True))
        raw = state.read_cursor()
        self.assertEqual(raw["message"], 13)
        self.assertNotIn("contacts_digest", raw)
