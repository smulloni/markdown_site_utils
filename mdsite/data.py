import datetime
import json
import os
import pathlib
import subprocess
import tomllib

import markdown2
import yaml
from markupsafe import Markup

BEGIN_FILE = 0
IN_DATA = 1
DATA_DONE = 2
DATA_SEPS = {
    "{": ("}", lambda x: json.loads("{" + x + "}")),
    "+++": ("+++", tomllib.loads),
    "---": ("---", yaml.safe_load),
}

LAST_MOD_SOURCES = ("mtime", "git")


class GitHistoryError(RuntimeError):
    """Raised when last_mod="git" but no full git history is available."""


def _getmtime(path):
    mtime = os.path.getmtime(path)
    return datetime.datetime.fromtimestamp(mtime, tz=datetime.UTC)


def _git(data_dir, *args):
    try:
        result = subprocess.run(
            ["git", "-C", data_dir, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
    except FileNotFoundError as exc:
        raise GitHistoryError("git is not installed") from exc
    except subprocess.CalledProcessError as exc:
        raise GitHistoryError(
            f"git {args[0]} failed in {data_dir}: {exc.stderr.strip()}"
        ) from exc
    return result.stdout


def _git_commit_times(data_dir):
    """Map each file under data_dir that git has history for (as a POSIX path
    relative to data_dir) to the committer time of the last commit that
    changed it, as an aware UTC datetime."""
    if _git(data_dir, "rev-parse", "--is-shallow-repository").strip() == "true":
        raise GitHistoryError(
            f"{data_dir} is in a shallow clone; its commit dates would be wrong. "
            "Fetch full history (git fetch --unshallow)."
        )
    # %x00 marks each commit's line, so it can't be confused with a path.
    # --relative makes paths relative to data_dir; quotePath=false keeps
    # non-ASCII names unescaped.
    log = _git(
        data_dir,
        "-c",
        "core.quotePath=false",
        "log",
        "--relative",
        "--name-only",
        "--no-renames",
        "--format=%x00%ct",
        "--",
        ".",
    )
    times = {}
    when = None
    for line in log.splitlines():
        if line.startswith("\0"):
            when = datetime.datetime.fromtimestamp(int(line[1:]), tz=datetime.UTC)
        elif line:
            # Newest commits come first, so the first sighting wins.
            times.setdefault(line, when)
    return times


def _getlisting(dir):
    _, dirs, files = next(os.walk(dir))
    files = [f[:-3] for f in files if f.endswith(".md")]
    return sorted(dirs), sorted(files)


def parse_file(file_path):
    raw_data = []
    content = []
    state = BEGIN_FILE
    end_sep = None
    data_parser = None
    with open(file_path) as fp:
        for line in fp:
            if state == BEGIN_FILE:
                stripped = line.strip()
                if stripped in DATA_SEPS:
                    state = IN_DATA
                    end_sep, data_parser = DATA_SEPS[stripped]
                else:
                    state = DATA_DONE
                    content.append(line)
            elif state == IN_DATA:
                if line.strip() == end_sep:
                    state = DATA_DONE
                else:
                    raw_data.append(line)
            elif state == DATA_DONE:
                content.append(line)
            else:
                raise AssertionError("Unreached")
    if raw_data:
        if not data_parser:
            raise ValueError("malformed input")
        data = data_parser("".join(raw_data))
    else:
        data = {}
    html = Markup(
        markdown2.markdown(
            "".join(content), extras=["markdown-in-html", "smarty-pants"]
        )
    )
    return data, html


class PathConflict(ValueError):
    pass


CONFIG_FILES = (
    ("config.toml", tomllib.loads),
    ("config.yaml", yaml.safe_load),
    ("config.json", json.loads),
)


class DB:
    def __init__(self, data_dir, last_mod="mtime"):
        """`last_mod` chooses where `last_mod` values come from: "mtime" (the
        file's modification time) or "git" (the committer time of the last
        commit that changed the file; files git doesn't track fall back to
        their mtime). Git history is read once, on first use, per DB."""
        if last_mod not in LAST_MOD_SOURCES:
            raise ValueError(
                f"last_mod must be one of {LAST_MOD_SOURCES}, not {last_mod!r}"
            )
        self.data_dir = data_dir
        self.last_mod_source = last_mod
        self._commit_times = None

    def _last_mod(self, fs_path):
        if self.last_mod_source == "git":
            if self._commit_times is None:
                self._commit_times = _git_commit_times(self.data_dir)
            rel = pathlib.Path(os.path.relpath(fs_path, self.data_dir)).as_posix()
            when = self._commit_times.get(rel)
            if when is not None:
                return when
        return _getmtime(fs_path)

    def get_config(self, path):
        """Return hierarchically overrideable configuration,
        stored in config.{toml,yaml,json} files."""

        def eval_config(directory):
            for filename, parser in CONFIG_FILES:
                p = os.path.join(directory, filename)
                if os.path.exists(p):
                    with open(p) as fp:
                        raw = fp.read()
                    return parser(raw)
            return {}

        d = self.data_dir
        config = eval_config(d)
        path_elems = [_f for _f in path.split(os.path.sep) if _f]
        for elem in path_elems:
            d = os.path.join(d, elem)
            if os.path.isdir(d):
                config.update(eval_config(d))
            else:
                break
        return config

    def _clean_path(self, path):
        path = os.path.normpath(path)
        if path.startswith("/"):
            path = path[1:]
        return path, os.path.join(self.data_dir, path)

    def get_data(self, path, listing=None):
        path, file_path = self._clean_path(path)
        if os.path.isdir(file_path):
            if os.path.isfile(file_path + ".md"):
                raise PathConflict(f"path {path} is both a file and a directory")
            if listing is None:
                listing = _getlisting(file_path)
            index_path = os.path.join(file_path, "index.md")
            # Use the index file's time, as get_data("<dir>/index") would;
            # fall back to the directory's mtime if there is no index file.
            mtime = self._last_mod(
                index_path if os.path.exists(index_path) else file_path
            )
            file_path = index_path
        else:
            file_path += ".md"
            if not os.path.exists(file_path):
                return {}
            mtime = self._last_mod(file_path)
        if os.path.basename(file_path) == "index.md" and not os.path.exists(file_path):
            data = {"content": ""}
        else:
            data, md_content = parse_file(file_path)
            data["content"] = md_content
        data["listing"] = listing
        data["last_mod"] = mtime
        data["path"] = f"/{path}"
        data["id"] = "index" if path == "" else os.path.basename(path)
        return data

    def get_recursive_listing(self, path="/"):
        listing = {}
        path, file_path = self._clean_path(path)
        for root, dirs, files in os.walk(file_path):
            files = [f[:-3] for f in files if f.endswith(".md")]
            relroot = os.path.relpath(root, self.data_dir)
            if relroot.startswith("."):
                relroot = relroot[1:]
            listing[relroot] = (
                sorted(os.path.join(relroot, d) for d in dirs),
                sorted(files),
            )
        return listing

    def get_recursive_data(self, path="/"):
        data = {}
        listings = self.get_recursive_listing(path)
        for path, listing in listings.items():
            data[path] = self.get_data(path, listing)
        return data
