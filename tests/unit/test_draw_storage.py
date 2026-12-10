"""Draw tab board files: atomic writes, outside changes, iCloud downloads, folder changes and moves (R5, R6)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from law.draw import storage
from law.draw.autosave import Coalescer
from law.paths import LawPaths

REPO = Path(__file__).resolve().parents[2]


def board_doc(shapes: int = 1) -> dict[str, Any]:
    records = [{"id": "document:document", "typeName": "document"}]
    records += [{"id": f"shape:{i}", "typeName": "shape", "x": i} for i in range(shapes)]
    return {"tldrawFileFormatVersion": 1, "schema": {"schemaVersion": 2, "sequences": {}}, "records": records}


@pytest.fixture
def paths(sandbox: Path) -> LawPaths:
    return LawPaths.from_env()


@pytest.fixture
def boards(paths: LawPaths) -> storage.Boards:
    return storage.Boards(paths, run=lambda cmd: 0)


# ---- atomic writes ----------------------------------------------------------

def test_atomic_write_replaces_the_file_and_leaves_no_temp(tmp_path: Path) -> None:
    tmp_path = tmp_path / "boards"
    target = tmp_path / "b.tldr"
    storage.atomic_write(target, b"one")
    storage.atomic_write(target, b"two")
    assert target.read_bytes() == b"two"
    assert [p.name for p in tmp_path.iterdir()] == ["b.tldr"]


def test_a_failed_write_keeps_the_old_board_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tmp_path = tmp_path / "boards"
    target = tmp_path / "b.tldr"
    storage.atomic_write(target, b"old board")

    def disk_full(fd: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(storage.os, "fsync", disk_full)
    with pytest.raises(OSError, match="No space"):
        storage.atomic_write(target, b"new board, half written")
    assert target.read_bytes() == b"old board"
    assert [p.name for p in tmp_path.iterdir()] == ["b.tldr"]  # the temp file was removed


def test_a_process_killed_mid_write_never_leaves_half_a_board(tmp_path: Path) -> None:
    """A real child process is SIGKILLed after writing its temp file but before the rename."""
    target = tmp_path / "b.tldr"
    storage.atomic_write(target, json.dumps(board_doc(1)).encode())
    script = (
        "import os, sys, signal\n"
        "from pathlib import Path\n"
        "from law.draw import storage\n"
        "real = Path.replace\n"
        "def die(self, other):\n"
        "    os.kill(os.getpid(), signal.SIGKILL)\n"
        "Path.replace = die\n"
        "storage.atomic_write(Path(sys.argv[1]), b'{\"tldrawFileFormatVersion\": 1, \"half')\n"
    )
    proc = subprocess.run([sys.executable, "-c", script, str(target)], capture_output=True, timeout=60,
                          env={**os.environ, "PYTHONPATH": str(REPO / "src")}, check=False)
    assert proc.returncode == -9
    assert json.loads(target.read_text()) == board_doc(1)  # the old board, complete


# ---- boards -------------------------------------------------------------------

def test_new_boards_get_unique_ids_and_file_names_in_the_law_folder(boards: storage.Boards,
                                                                   paths: LawPaths) -> None:
    a = boards.create("Login flow")
    b = boards.create("Login flow")
    assert a.id != b.id and a.id.startswith("login-flow-")
    assert (a.file, b.file) == ("Login flow.tldr", "Login flow 2.tldr")
    assert Path(a.folder) == paths.home / "boards"
    assert boards.read(a.id) is None  # nothing saved yet: the board server starts it empty
    assert (paths.state / "draw.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("name,clean", [("../../etc/passwd", "etc passwd"), ("a/b:c", "a b c"), ("  ", "Board"),
                                        (".hidden", "hidden"), ("x" * 200, "x" * 80)])
def test_board_names_become_safe_file_names(name: str, clean: str) -> None:
    assert storage.safe_name(name) == clean


def test_save_then_load_round_trips_and_records_the_time(boards: storage.Boards) -> None:
    b = boards.create("Arch")
    saved = boards.write(b.id, board_doc(3))
    assert saved.last_saved and saved.save_error is None
    assert json.loads(boards.read(b.id) or b"") == board_doc(3)
    assert boards.get(b.id).outside_change is None


@pytest.mark.parametrize("doc", [None, [], {"records": []}, {"tldrawFileFormatVersion": 1, "schema": {}},
                                 {"tldrawFileFormatVersion": True, "schema": {}, "records": []},
                                 {"tldrawFileFormatVersion": 1, "schema": {}, "records": [{"id": 1}]}])
def test_anything_but_a_tldr_document_is_refused(boards: storage.Boards, doc: Any) -> None:
    b = boards.create("x")
    with pytest.raises(ValueError):
        boards.write(b.id, doc)
    assert not b.path.exists()


def test_an_outside_change_is_loaded_and_flagged(boards: storage.Boards) -> None:
    b = boards.create("Shared")
    boards.write(b.id, board_doc(1))
    b.path.write_text(json.dumps(board_doc(5)))  # another Mac changed it through iCloud
    assert json.loads(boards.read(b.id) or b"") == board_doc(5)
    assert "changed outside LAW" in (boards.get(b.id).outside_change or "")


def test_saving_over_an_outside_change_keeps_that_version_as_a_copy(boards: storage.Boards) -> None:
    b = boards.create("Shared")
    boards.write(b.id, board_doc(1))
    b.path.write_text(json.dumps(board_doc(7)))
    boards.write(b.id, board_doc(2))
    copies = [p for p in Path(b.folder).iterdir() if "changed outside LAW" in p.name]
    assert len(copies) == 1 and json.loads(copies[0].read_text()) == board_doc(7)
    assert json.loads(b.path.read_text()) == board_doc(2)
    assert copies[0].name in (boards.get(b.id).outside_change or "")


def test_a_failed_save_is_shown_on_the_board(boards: storage.Boards) -> None:
    b = boards.create("x")
    folder = Path(b.folder)
    folder.mkdir(parents=True)
    folder.chmod(0o500)  # the folder became read-only (e.g. an unmounted or locked drive)
    try:
        with pytest.raises(OSError):
            boards.write(b.id, board_doc())
    finally:
        folder.chmod(0o700)
    error = boards.get(b.id).save_error or ""
    assert "Permission denied" in error and "~/" in error  # paths shown as ~/...
    boards.write(b.id, board_doc())
    assert boards.get(b.id).save_error is None  # the next good save clears it


def test_a_deleted_board_file_is_flagged_and_starts_empty(boards: storage.Boards) -> None:
    b = boards.create("x")
    boards.write(b.id, board_doc())
    b.path.unlink()
    assert boards.read(b.id) is None
    assert "missing" in (boards.get(b.id).outside_change or "")


def test_forget_removes_the_board_from_the_list_and_keeps_its_file(boards: storage.Boards) -> None:
    b = boards.create("x")
    boards.write(b.id, board_doc())
    boards.forget(b.id)
    assert boards.list() == [] and b.path.exists()
    with pytest.raises(KeyError):
        boards.get(b.id)


# ---- iCloud ---------------------------------------------------------------------

def test_an_evicted_icloud_board_is_downloaded_before_it_is_read(paths: LawPaths) -> None:
    calls: list[list[str]] = []
    target: dict[str, Path] = {}

    def brctl(cmd: list[str]) -> int:
        calls.append(cmd)
        storage.icloud_placeholder(target["p"]).unlink()
        target["p"].write_text(json.dumps(board_doc(2)))  # iCloud brings the file back
        return 0

    boards = storage.Boards(paths, run=brctl)
    b = boards.create("Cloud")
    target["p"] = b.path
    b.path.parent.mkdir(parents=True)
    storage.icloud_placeholder(b.path).write_text("placeholder")
    assert json.loads(boards.read(b.id) or b"") == board_doc(2)
    assert calls == [["brctl", "download", str(b.path)]]


def test_an_icloud_board_that_never_arrives_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "b.tldr"
    storage.icloud_placeholder(path).write_text("placeholder")
    with pytest.raises(OSError, match="still in iCloud"):
        storage.ensure_local(path, run=lambda cmd: 0, wait_s=0.05, poll_s=0.01)


def test_a_dataless_file_counts_as_in_icloud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "b.tldr"
    path.write_text("x")
    real_stat = Path.stat

    class Stat:
        def __init__(self, st: os.stat_result) -> None:
            self.st = st
            self.st_flags = storage.SF_DATALESS

        def __getattr__(self, name: str) -> Any:
            return getattr(self.st, name)

    monkeypatch.setattr(Path, "stat", lambda self, **k: Stat(real_stat(self, **k)))
    assert storage.is_dataless(path)


# ---- storage folder -------------------------------------------------------------

def test_presets_and_custom_folders(paths: LawPaths) -> None:
    home = paths.user_home
    assert storage.resolve_folder(paths, "law", None) == paths.home / "boards"
    assert storage.resolve_folder(paths, "downloads", None) == home / "Downloads" / "LAW Boards"
    assert storage.resolve_folder(paths, "icloud", None) == (
        home / "Library" / "Mobile Documents" / "com~apple~CloudDocs" / "LAW Boards")
    assert storage.resolve_folder(paths, "custom", "~/Work/Boards/") == home / "Work" / "Boards"
    assert storage.resolve_folder(paths, "custom", "/Volumes/x/../y") == Path("/Volumes/y")
    for bad in (None, "  ", "relative/path"):
        with pytest.raises(ValueError):
            storage.resolve_folder(paths, "custom", bad)
    assert storage.preset_of(paths, home / "Downloads" / "LAW Boards") == "downloads"
    assert storage.preset_of(paths, home / "Elsewhere") == "custom"


def test_a_missing_folder_is_created_only_when_asked(boards: storage.Boards, paths: LawPaths) -> None:
    new = paths.user_home / "Boards"
    check = boards.check_folder(new)
    assert (check.exists, check.writable) == (False, False)
    with pytest.raises(FileNotFoundError):
        boards.set_folder(new, create=False, move=False)
    boards.set_folder(new, create=True, move=False)
    assert new.is_dir() and boards.folder() == new
    assert boards.create("Next").folder == str(new)


def test_a_folder_law_cannot_write_to_is_refused(boards: storage.Boards, paths: LawPaths) -> None:
    locked = paths.user_home / "Locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        assert not boards.check_folder(locked).writable
        with pytest.raises(PermissionError):
            boards.set_folder(locked, create=False, move=False)
    finally:
        locked.chmod(0o700)


def test_keep_leaves_old_boards_where_they_are(boards: storage.Boards, paths: LawPaths) -> None:
    old = boards.create("Old")
    boards.write(old.id, board_doc())
    new = paths.user_home / "New"
    result = boards.set_folder(new, create=True, move=False)
    assert result["moved"] == [] and old.path.exists()
    assert boards.get(old.id).folder == str(paths.home / "boards")


def test_move_takes_every_board_and_renames_on_a_clash(boards: storage.Boards, paths: LawPaths) -> None:
    a = boards.create("Plan")
    boards.write(a.id, board_doc(1))
    never_saved = boards.create("Empty")
    new = paths.user_home / "New"
    new.mkdir()
    (new / "Plan.tldr").write_text("someone else's file")
    check = boards.check_folder(new)
    assert check.boards_elsewhere == 2 and check.as_dict(paths.user_home)["folder"] == "~/New"
    result = boards.set_folder(new, create=False, move=True)
    assert sorted(result["moved"]) == ["Empty", "Plan"] and result["failed"] == []
    moved = boards.get(a.id)
    assert moved.folder == str(new) and moved.file == "Plan 2.tldr"
    assert json.loads(moved.path.read_text()) == board_doc(1)
    assert (new / "Plan.tldr").read_text() == "someone else's file"
    assert not a.path.exists()
    assert boards.get(never_saved.id).folder == str(new)
    assert boards.folder() == new
    assert boards.write(a.id, board_doc(2)).outside_change is None  # the move is not an outside change


def test_choosing_the_law_default_again_stores_no_path(boards: storage.Boards, paths: LawPaths) -> None:
    boards.set_folder(paths.user_home / "X", create=True, move=False)
    boards.set_folder(paths.home / "boards", create=True, move=False)
    assert json.loads((paths.state / "draw.json").read_text())["folder"] is None


# ---- coalescing ---------------------------------------------------------------------

async def test_a_burst_of_snapshots_is_written_once_now_and_once_at_the_end_of_the_window() -> None:
    writes: list[tuple[str, Any]] = []

    async def write(board_id: str, doc: Any) -> None:
        writes.append((board_id, doc))

    saver = Coalescer(write, interval_s=0.2)
    assert await saver.submit("b", 1)
    for n in range(2, 30):
        assert not await saver.submit("b", n)
    assert writes == [("b", 1)]
    await asyncio.sleep(0.3)
    assert writes == [("b", 1), ("b", 29)]  # only the latest snapshot of the burst


async def test_boards_have_separate_windows_and_final_writes_at_once() -> None:
    writes: list[tuple[str, Any]] = []

    async def write(board_id: str, doc: Any) -> None:
        writes.append((board_id, doc))

    saver = Coalescer(write, interval_s=10)
    assert await saver.submit("a", 1) and await saver.submit("b", 1)
    assert not await saver.submit("a", 2)
    assert await saver.submit("a", 3, final=True)
    assert writes == [("a", 1), ("b", 1), ("a", 3)]
    assert not await saver.submit("b", 2)
    await saver.flush()
    assert writes[-1] == ("b", 2)
    await saver.flush()
    assert len(writes) == 4


async def test_a_failed_delayed_write_does_not_break_the_next_one() -> None:
    writes: list[Any] = []

    async def write(board_id: str, doc: Any) -> None:
        if doc == "bad":
            raise OSError("disk")
        writes.append(doc)

    saver = Coalescer(write, interval_s=0.05)
    await saver.submit("b", "first")
    await saver.submit("b", "bad")
    await asyncio.sleep(0.1)
    await asyncio.sleep(0.06)
    assert await saver.submit("b", "after")
    assert writes == ["first", "after"]
