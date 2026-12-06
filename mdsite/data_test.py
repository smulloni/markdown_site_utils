import datetime
import os
import subprocess
import tempfile
import unittest

from mdsite.data import DB, GitHistoryError, PathConflict


class DBTests(unittest.TestCase):
    def setUp(self):
        self.data_dir = os.path.join(
            os.path.dirname(os.path.realpath(__file__)), "testdata"
        )
        self.db = DB(self.data_dir)

    def testParseTOML(self):
        result = self.db.get_data("toml")
        self.assertEqual(result["owner"]["name"], "Tom Preston-Werner")
        self.assertEqual(
            result["owner"]["dob"].isoformat(),
            datetime.datetime(1979, 5, 27, 7, 32, tzinfo=datetime.UTC).isoformat(),
        )
        self.assertIs(result["owner"]["dob"].tzinfo, datetime.UTC)

    def testParseYAML(self):
        result = self.db.get_data("yaml")
        self.assertEqual(result["owner"]["name"], "YAML Guy")
        self.assertEqual(result["database"]["enabled"], True)
        self.assertEqual(result["database"]["connection_max"], 5000)

    def testParseJSON(self):
        result = self.db.get_data("json")
        self.assertEqual(result["title"], "Well, Well!")

    def testConflict(self):
        with self.assertRaises(PathConflict):
            self.db.get_data("conflict")

    def testConfig(self):
        config = self.db.get_config("/")
        self.assertEqual(config["template"], "base.tmpl")
        config = self.db.get_config("/nougat")
        self.assertEqual(config["template"], "dessert.tmpl")

    def testListing(self):
        data = self.db.get_data("/")
        self.assertEqual(
            data["listing"],
            (["conflict", "nougat"], ["conflict", "json", "nohead", "toml", "yaml"]),
        )

    def testRecursiveListing(self):
        listing = self.db.get_recursive_listing("/")
        self.assertEqual(
            listing,
            {
                "": (
                    ["conflict", "nougat"],
                    ["conflict", "json", "nohead", "toml", "yaml"],
                ),
                "conflict": ([], ["index"]),
                "nougat": ([], []),
            },
        )

    def testRecursiveData(self):
        all_data = self.db.get_recursive_data("/nougat")
        self.assertEqual(set(all_data), {"nougat"})

    def testNoDataHeader(self):
        data = self.db.get_data("nohead")
        self.assertTrue(data.get("content", ""))
        self.assertIn("This markdown file", data.get("content", ""))

    def testLastModIsAwareUTC(self):
        for path in ("toml", "nougat"):
            last_mod = self.db.get_data(path)["last_mod"]
            self.assertEqual(last_mod.tzinfo, datetime.UTC)
            fs_path = os.path.join(self.data_dir, path)
            if not os.path.isdir(fs_path):
                fs_path += ".md"
            self.assertAlmostEqual(
                last_mod.timestamp(), os.path.getmtime(fs_path), delta=1e-6
            )

    def testDirectoryLastModComesFromIndexFile(self):
        with tempfile.TemporaryDirectory() as data_dir:
            leaf_dir = os.path.join(data_dir, "a", "b")
            os.makedirs(leaf_dir)
            index_path = os.path.join(leaf_dir, "index.md")
            with open(index_path, "w") as fp:
                fp.write("# Leaf\n")
            # Make the index file and its directory disagree, as they do
            # when index.md is edited in place.
            os.utime(index_path, (1_000_000_000, 1_000_000_000))
            os.utime(leaf_dir, (2_000_000_000, 2_000_000_000))
            db = DB(data_dir)
            expected = datetime.datetime.fromtimestamp(1_000_000_000, tz=datetime.UTC)
            self.assertEqual(db.get_data("/a/b/index")["last_mod"], expected)
            self.assertEqual(db.get_data("/a/b")["last_mod"], expected)

    def testUnknownLastModSourceIsRejected(self):
        with self.assertRaises(ValueError):
            DB(self.data_dir, last_mod="ctime")


T1 = 1_700_000_000
T2 = 1_710_000_000
MTIME = 1_000_000_000


def utc(ts):
    return datetime.datetime.fromtimestamp(ts, tz=datetime.UTC)


class GitLastModTests(unittest.TestCase):
    """last_mod="git": each repository is built here, with pinned commit
    dates and no dependence on the user's git configuration."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = os.path.join(self._tmp.name, "repo")
        os.makedirs(self.repo)
        self.git("init", "-q")

    def git(self, *args, when=None, cwd=None):
        env = {
            "PATH": os.environ["PATH"],
            "HOME": self._tmp.name,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        if when is not None:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"@{when} +0000"
        subprocess.run(
            ["git", *args],
            cwd=cwd or self.repo,
            env=env,
            check=True,
            capture_output=True,
        )

    def write(self, rel, text="+++\ntitle = 'x'\n+++\nbody\n"):
        path = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fp:
            fp.write(text)
        # A distinctive mtime, so a fallback to it is visible.
        os.utime(path, (MTIME, MTIME))
        return path

    def commit(self, when, *paths):
        self.git("add", *paths)
        self.git("commit", "-q", "-m", "c", when=when)

    def test_last_mod_is_the_last_commit_that_changed_the_file(self):
        self.write("a.md")
        self.write("b.md")
        self.commit(T1, "a.md", "b.md")
        self.write("b.md", "changed\n")
        self.commit(T2, "b.md")
        db = DB(self.repo, last_mod="git")
        self.assertEqual(db.get_data("a")["last_mod"], utc(T1))
        self.assertEqual(db.get_data("b")["last_mod"], utc(T2))

    def test_uncommitted_edits_keep_the_commit_time(self):
        self.write("a.md")
        self.commit(T1, "a.md")
        self.write("a.md", "edited but not committed\n")
        self.assertEqual(
            DB(self.repo, last_mod="git").get_data("a")["last_mod"], utc(T1)
        )

    def test_untracked_files_fall_back_to_mtime(self):
        self.write("a.md")
        self.commit(T1, "a.md")
        self.write("new.md")
        db = DB(self.repo, last_mod="git")
        self.assertEqual(db.get_data("new")["last_mod"], utc(MTIME))

    def test_directory_uses_its_index_commit_time(self):
        self.write("section/index.md")
        self.commit(T1, "section/index.md")
        db = DB(self.repo, last_mod="git")
        self.assertEqual(db.get_data("/section")["last_mod"], utc(T1))

    def test_data_dir_may_be_a_subdirectory_of_the_repository(self):
        self.write("site/data/a.md")
        self.commit(T1, "site/data/a.md")
        db = DB(os.path.join(self.repo, "site", "data"), last_mod="git")
        self.assertEqual(db.get_data("a")["last_mod"], utc(T1))

    def test_non_ascii_file_names(self):
        self.write("café.md")
        self.commit(T1, "café.md")
        self.assertEqual(
            DB(self.repo, last_mod="git").get_data("café")["last_mod"], utc(T1)
        )

    def test_directory_outside_a_repository_is_an_error(self):
        outside = os.path.join(self._tmp.name, "plain")
        os.makedirs(outside)
        with open(os.path.join(outside, "a.md"), "w") as fp:
            fp.write("x\n")
        # Keep git from finding a repository above the temporary directory.
        os.environ["GIT_CEILING_DIRECTORIES"] = self._tmp.name
        self.addCleanup(os.environ.pop, "GIT_CEILING_DIRECTORIES", None)
        with self.assertRaises(GitHistoryError):
            DB(outside, last_mod="git").get_data("a")

    def test_shallow_clone_is_an_error(self):
        self.write("a.md")
        self.commit(T1, "a.md")
        self.write("a.md", "again\n")
        self.commit(T2, "a.md")
        clone = os.path.join(self._tmp.name, "shallow")
        self.git(
            "clone",
            "-q",
            "--depth",
            "1",
            f"file://{self.repo}",
            clone,
            cwd=self._tmp.name,
        )
        with self.assertRaises(GitHistoryError):
            DB(clone, last_mod="git").get_data("a")

    def test_mtime_remains_the_default(self):
        self.write("a.md")
        self.commit(T1, "a.md")
        self.assertEqual(DB(self.repo).get_data("a")["last_mod"], utc(MTIME))


if __name__ == "__main__":
    unittest.main()
