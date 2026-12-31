"""Run copy_for_youtube.py end to end on a faked date, with a stubbed Discord library."""
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "copy_for_youtube.py")
RUNNER = """
import datetime, runpy, sys
fixed = datetime.datetime(*map(int, sys.argv[1].split("-")), 9, 0)
class Fake(datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        return fixed
datetime.datetime = Fake
script = sys.argv[2]
sys.argv = [script] + sys.argv[3:]
sys.path.insert(0, sys.argv[0].rsplit("/", 1)[0])
runpy.run_path(script, run_name="__main__")
"""

EPOCH = "[700101] "  # mtime 0 in Korean time
STUB = """
class DiscordWebhook:
    def __init__(self, url): pass
    def add_embed(self, embed): pass
    def execute(self): pass
class DiscordEmbed:
    def __init__(self, **kw): pass
    def set_author(self, **kw): pass
    def set_timestamp(self): pass
    def add_embed_field(self, name, value, inline): print(name, value)
"""


def atom(kind, body):
    return struct.pack(">I4s", len(body) + 8, kind) + body


def movie(created=0, shot=b""):
    mvhd = atom(b"mvhd", struct.pack(">II", 0, created) + bytes(92))
    return atom(b"ftyp", b"qt  ") + atom(b"mdat", bytes(64)) + atom(b"moov", mvhd + (atom(b"meta", shot) if shot else b""))


class YearlySourceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        shutil.copy(SCRIPT, self.path("copy_for_youtube.py"))
        self.write("discord_webhook.py", STUB)
        self.write("run.py", RUNNER)
        for year in (2025, 2026, 2027):
            self.video(f"photo/MF_{year}/iPhone_{year}/IMG_{year}.MOV")

    def path(self, *parts):
        return os.path.join(self.tmp, *parts)

    def write(self, name, text):
        os.makedirs(os.path.dirname(self.path(name)), exist_ok=True)
        with open(self.path(name), "w", encoding="utf-8") as f:
            f.write(text)

    def video(self, name, data=b"x", mtime=0):
        os.makedirs(os.path.dirname(self.path(name)), exist_ok=True)
        with open(self.path(name), "wb") as f:
            f.write(data)
        os.utime(self.path(name), (mtime, mtime))

    def rows(self, sql):
        with sqlite3.connect(self.path("w.db")) as db:
            return db.execute(sql).fetchall()

    def run_on(self, date, *args, source="photo/MF_{year}", **extra):
        config = dict(source_dir=self.path(source), upload_dir=self.path("up"),
                      completed_dir=self.path("up/Complete"), db_path=self.path("w.db"),
                      min_size_mb=0, webhook_url="http://stub", **extra)
        self.write("config.json", json.dumps(config))
        return subprocess.run([sys.executable, self.path("run.py"), date, self.path("copy_for_youtube.py"), *args],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                              env=dict(os.environ, TZ="Asia/Seoul", PYTHONIOENCODING="utf-8"))

    def uploaded(self):
        up = self.path("up")
        names = os.listdir(up) if os.path.isdir(up) else []
        return sorted(f.replace(EPOCH, "") for f in names if os.path.isfile(os.path.join(up, f)))

    def test_first_year_keeps_older_folder_out(self):
        self.assertEqual(self.run_on("2026-11-30", first_year=2026).returncode, 0)
        self.assertEqual(self.uploaded(), ["IMG_2026.MOV"])

    def test_new_year_picks_up_both_and_late_files_once(self):
        self.run_on("2026-11-30", first_year=2026)
        self.video("photo/MF_2026/iPhone_2026/LATE.MOV")
        os.remove(self.path("up", EPOCH + "IMG_2026.MOV"))
        self.assertEqual(self.run_on("2027-01-01", first_year=2026).returncode, 0)
        self.assertEqual(self.uploaded(), ["IMG_2027.MOV", "LATE.MOV"])
        with sqlite3.connect(self.path("w.db")) as db:
            self.assertEqual(db.execute("select count(*) from files").fetchone()[0], 3)

    def test_missing_year_folder_is_skipped_not_created(self):
        shutil.rmtree(self.path("photo/MF_2027"))
        result = self.run_on("2027-01-01", first_year=2026)
        self.assertEqual(result.returncode, 0)
        self.assertIn("MF_2027", result.stderr)
        self.assertFalse(os.path.exists(self.path("photo/MF_2027")))
        self.assertEqual(self.uploaded(), ["IMG_2026.MOV"])

    def test_no_folder_at_all_fails(self):
        self.assertEqual(self.run_on("2031-01-01", first_year=2026).returncode, 1)

    def test_year_without_first_year_is_refused(self):
        self.assertEqual(self.run_on("2026-11-30").returncode, 1)
        self.assertEqual(self.uploaded(), [])

    def test_fixed_source_dir_still_works(self):
        self.assertEqual(self.run_on("2027-01-01", source="photo/MF_2025").returncode, 0)
        self.assertEqual(self.uploaded(), ["IMG_2025.MOV"])

    def test_capture_time_sources(self):
        folder = "photo/MF_2026/iPhone_2026/"
        utc = 1797598810 + 2082844800  # 2026-12-18 22:00:10 KST
        self.video(folder + "A.MOV", movie(utc, b"..2026-07-01T08:30:00-0700.."))
        self.video(folder + "B.MOV", movie(utc))
        self.video(folder + "C.MOV", movie(0))
        self.video(folder + "D.MOV", b"\x00\x00\x00\x20moov\x00\x00")
        self.assertEqual(self.run_on("2026-11-30", first_year=2026).returncode, 0)
        self.assertEqual(self.uploaded(), ["C.MOV", "D.MOV", "IMG_2026.MOV",
                                           "[260701] A.MOV", "[261218] B.MOV"])
        self.assertEqual(os.listdir(self.path("up/.incoming")), [])

    def test_completed_follows_the_new_name(self):
        self.run_on("2026-11-30", first_year=2026)
        self.write("up/Complete/IMG_2026.MOV", "an older video with the plain name")
        self.run_on("2026-11-30", first_year=2026)
        self.assertEqual(self.rows("select status from files"), [(1,)])
        os.replace(self.path("up", EPOCH + "IMG_2026.MOV"), self.path("up/Complete", EPOCH + "IMG_2026.MOV"))
        self.run_on("2026-11-30", first_year=2026)
        self.assertEqual(self.rows("select status from files"), [(2,)])

    def test_same_name_and_time_gets_a_number(self):
        self.video("photo/MF_2026/other/IMG_2026.MOV")
        self.run_on("2026-11-30", first_year=2026)
        self.assertEqual(self.uploaded(), ["IMG_2026.MOV", "IMG_2026_2.MOV"])

    def test_long_name_leaves_room_for_the_title_limit(self):
        self.video("photo/MF_2026/" + "n" * 120 + ".mov")
        self.run_on("2026-11-30", first_year=2026)
        longest = max(len(os.path.splitext(f)[0]) for f in os.listdir(self.path("up")))
        self.assertEqual(longest, 82)

    def test_old_database_is_upgraded(self):
        old = self.path("photo/MF_2026/iPhone_2026/IMG_2026.MOV")
        with sqlite3.connect(self.path("w.db")) as db:
            db.execute("create table files (filepath text primary key, filename text, status integer default 0,"
                       " detected_at datetime default current_timestamp, history text default '')")
            db.execute("insert into files (filepath, filename, status) values (?, 'IMG_2026.MOV', 1)", (old,))
        self.write("up/Complete/IMG_2026.MOV", "x")
        self.assertEqual(self.run_on("2026-11-30", first_year=2026).returncode, 0)
        self.assertEqual(self.rows("select status, upload_name from files"), [(2, None)])
        self.assertEqual(self.uploaded(), [])

    def test_report_warns_only_when_backup_is_stale(self):
        from datetime import datetime, timedelta
        day = lambda n: (datetime.now() + timedelta(days=n)).strftime("%Y-%m-%d")
        config = dict(source="photo/MF_2026", stale_days=3)
        self.assertIn("멈춘", self.run_on(day(5), "notify", **config).stdout)
        fresh = self.run_on(day(1), "notify", **config).stdout
        self.assertIn("마지막 백업", fresh)
        self.assertNotIn("멈춘", fresh)
        self.assertNotIn("아이폰 백업", self.run_on(day(5), "notify", source="photo/MF_2026").stdout)

    def test_synology_preview_copies_are_ignored(self):
        self.video("photo/MF_2026/iPhone_2026/@eaDir/IMG_2026.MOV/SYNOPHOTO_FILM_H.mp4")
        self.run_on("2026-11-30", first_year=2026)
        self.assertEqual(self.uploaded(), ["IMG_2026.MOV"])

    AUTO = dict(first_year=2026, backup_subdir="iPhone_{year}")

    def test_new_year_folder_is_created(self):
        shutil.rmtree(self.path("photo/MF_2027"))
        result = self.run_on("2027-01-01", **self.AUTO)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(os.listdir(self.path("photo/MF_2027")), ["iPhone_2027"])
        self.assertFalse(os.path.exists(self.path("photo/MF_2028")))

    def test_next_year_folder_is_created_only_in_december(self):
        shutil.rmtree(self.path("photo/MF_2027"))
        self.run_on("2026-11-30", **self.AUTO)
        self.assertFalse(os.path.exists(self.path("photo/MF_2027")))
        self.run_on("2026-12-01", **self.AUTO)
        self.assertTrue(os.path.isdir(self.path("photo/MF_2027/iPhone_2027")))

    def test_missing_subfolder_is_added_and_existing_folders_are_untouched(self):
        shutil.rmtree(self.path("photo/MF_2027/iPhone_2027"))
        os.chmod(self.path("photo/MF_2026/iPhone_2026"), 0o750)
        before = os.stat(self.path("photo/MF_2026/iPhone_2026"))
        self.run_on("2026-12-31", **self.AUTO)
        after = os.stat(self.path("photo/MF_2026/iPhone_2026"))
        self.assertTrue(os.path.isdir(self.path("photo/MF_2027/iPhone_2027")))
        self.assertEqual((before.st_mode, before.st_mtime_ns, before.st_ctime_ns),
                         (after.st_mode, after.st_mtime_ns, after.st_ctime_ns))

    def test_nothing_is_created_when_the_volume_is_missing(self):
        shutil.rmtree(self.path("photo"))
        result = self.run_on("2027-01-01", **self.AUTO)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Cannot prepare", result.stderr)
        self.assertFalse(os.path.exists(self.path("photo")))

    def test_early_switch_in_december_is_copied_once(self):
        self.run_on("2026-12-31", **self.AUTO)
        self.assertEqual(self.uploaded(), ["IMG_2026.MOV", "IMG_2027.MOV"])
        for name in ("IMG_2026.MOV", "IMG_2027.MOV"):
            os.remove(self.path("up", EPOCH + name))
        self.run_on("2027-01-01", **self.AUTO)
        self.assertEqual(self.uploaded(), [])

    def test_report_asks_to_switch_until_the_new_folder_is_used(self):
        os.remove(self.path("photo/MF_2027/iPhone_2027/IMG_2027.MOV"))
        config = dict(self.AUTO, stale_days=3)
        self.assertIn("MF_2027/iPhone_2027(으)로", self.run_on("2027-01-01", "notify", **config).stdout)
        self.video("photo/MF_2027/iPhone_2027/IMG_1.HEIC")
        self.assertNotIn("📅", self.run_on("2027-01-01", "notify", **config).stdout)

    def test_backup_subdir_needs_yearly_source(self):
        self.assertEqual(self.run_on("2027-01-01", source="photo/MF_2026", backup_subdir="x").returncode, 1)

    def test_large_videos_go_to_their_own_folder(self):
        shutil.copy(os.path.join(os.path.dirname(SCRIPT), "large_upload.py"), self.path("large_upload.py"))
        self.video("photo/MF_2026/iPhone_2026/BIG.MOV", bytes(2 * 1024 * 1024))
        # 인증 DB가 없어도 복사와 보고는 계속되어야 함
        result = self.run_on("2026-12-20", "notify", first_year=2026, large_mb=1, credentials_db=self.path("none.db"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(os.listdir(self.path("up/Large")), [EPOCH + "BIG.MOV"])
        self.assertNotIn("BIG.MOV", self.uploaded())
        self.assertIn("IMG_2026.MOV", self.uploaded())
        self.assertIn("큰 영상: 1건", result.stdout)
        self.assertIn("Large uploads stopped", result.stderr)

    def test_large_mb_needs_credentials(self):
        self.assertEqual(self.run_on("2026-12-20", first_year=2026, large_mb=1).returncode, 1)


if __name__ == "__main__":
    unittest.main()
