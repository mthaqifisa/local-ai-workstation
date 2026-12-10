"""Board files for the Draw tab (R5, R6 of the brief; ADR-0037).

The native LAW API writes every board, so any folder works (iCloud Drive included) without Colima mounts. A board is
a standard `.tldr` file. The machine-specific settings (chosen folder, board index, per-board AI choice and counts)
live in `~/LAW/state/draw.json`, never in the repo; paths are shown as `~/...`.

Writes are atomic: a temp file in the same folder is written, flushed to disk and renamed over the board, so a crash
or an iCloud sync mid-write never leaves half a board. A board file that changed outside LAW (another Mac, an iCloud
conflict) is kept as a copy before LAW overwrites it, and the board shows a warning.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from law.draw.providers import ProviderId
from law.paths import LawPaths, display

Preset = Literal["law", "downloads", "icloud", "custom"]
PRESETS: tuple[Preset, ...] = ("law", "downloads", "icloud", "custom")
ICLOUD_DRIVE = Path("Library") / "Mobile Documents" / "com~apple~CloudDocs"
SF_DATALESS = 0x40000000  # macOS st_flags bit: the file's data is in iCloud, not on this Mac
TLDR_SUFFIX = ".tldr"
MAX_NAME = 80


def preset_folder(paths: LawPaths, preset: Preset) -> Path:
    """The folder a preset stands for. `custom` has no folder of its own."""
    if preset == "law":
        return paths.home / "boards"
    if preset == "downloads":
        return paths.user_home / "Downloads" / "LAW Boards"
    if preset == "icloud":
        return paths.user_home / ICLOUD_DRIVE / "LAW Boards"
    raise ValueError("a custom folder needs a path")


def resolve_folder(paths: LawPaths, preset: Preset, path: str | None) -> Path:
    """The absolute folder for a storage choice; a custom path may start with `~`."""
    if preset != "custom":
        return preset_folder(paths, preset)
    if not path or not path.strip():
        raise ValueError("type a folder")
    raw = path.strip()
    folder = paths.user_home / raw[1:].lstrip("/") if raw == "~" or raw.startswith("~/") else Path(raw)
    if not folder.is_absolute():
        raise ValueError("the folder must be a full path, such as ~/Documents/Boards")
    return Path(os.path.normpath(folder))


def preset_of(paths: LawPaths, folder: Path) -> Preset:
    named: tuple[Preset, ...] = ("law", "downloads", "icloud")
    for preset in named:
        if preset_folder(paths, preset) == folder:
            return preset
    return "custom"


def safe_name(name: str) -> str:
    """A board name as a file name: no path separators, control characters or leading dots."""
    cleaned = re.sub(r"[\x00-\x1f/:\\]", " ", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lstrip(". ")
    return cleaned[:MAX_NAME].rstrip() or "Board"


def slug(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40].strip("-") or "board"
    return f"{base}-{secrets.token_hex(3)}"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Board(BaseModel):
    id: str
    name: str
    folder: str  # absolute; shown to users through `display`
    file: str  # file name inside `folder`
    created: float = Field(default_factory=time.time)
    last_saved: float | None = None
    last_sha: str | None = None  # hash of what LAW last wrote or read: tells an outside change apart
    save_error: str | None = None
    outside_change: str | None = None  # set when the file changed outside LAW; cleared when the owner dismisses it
    ai: ProviderId = "local"  # which AI draws on this board (law.draw.providers)
    cloud_calls: int = 0

    @property
    def path(self) -> Path:
        return Path(self.folder) / self.file


class AiSettings(BaseModel):
    """Cloud choices for the board AI. Empty until the owner picks a cloud provider; keys live in .env, not here."""

    models: dict[str, str] = Field(default_factory=dict)  # provider id -> model id
    custom_url: str | None = None  # base URL of the owner's OpenAI-compatible service


class DrawState(BaseModel):
    folder: str | None = None  # None: the LAW default (~/LAW/boards)
    boards: dict[str, Board] = Field(default_factory=dict)
    ai: AiSettings = Field(default_factory=AiSettings)


Runner = Callable[[list[str]], int]


def _run(cmd: list[str]) -> int:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=60, check=False).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 1


def is_dataless(path: Path) -> bool:
    """True when macOS keeps only a placeholder here and the data is in iCloud."""
    try:
        return bool(getattr(path.stat(), "st_flags", 0) & SF_DATALESS)
    except OSError:
        return False


def icloud_placeholder(path: Path) -> Path:
    """Older macOS names an evicted file `.<name>.icloud`."""
    return path.with_name(f".{path.name}.icloud")


def ensure_local(path: Path, run: Runner = _run, wait_s: float = 60.0, poll_s: float = 0.25) -> None:
    """Make sure an iCloud file is downloaded before LAW reads it. Raises OSError if it does not arrive in time."""
    if not is_dataless(path) and not (not path.exists() and icloud_placeholder(path).exists()):
        return
    run(["brctl", "download", str(path)])
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if path.exists() and not is_dataless(path):
            return
        time.sleep(poll_s)
    raise OSError(f"{display(path)} is still in iCloud and did not download in {wait_s:.0f} s")


def atomic_write(path: Path, data: bytes) -> None:
    """Write `data` to `path` so readers see the old file or the new one, never a mix."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}-{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    with contextlib.suppress(OSError):  # make the rename itself durable
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def check_tldr(doc: Any) -> None:
    """Refuse anything that is not shaped like a `.tldr` document."""
    if not isinstance(doc, dict):
        raise ValueError("a board must be a JSON object")
    version = doc.get("tldrawFileFormatVersion")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise ValueError("a board needs tldrawFileFormatVersion")
    if not isinstance(doc.get("schema"), dict):
        raise ValueError("a board needs a schema")
    records = doc.get("records")
    if not isinstance(records, list) or not all(
            isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("typeName"), str)
            for r in records):
        raise ValueError("a board needs a records list of objects with id and typeName")


@dataclass(frozen=True)
class FolderCheck:
    folder: Path
    exists: bool
    writable: bool
    boards_elsewhere: int  # boards that would move if the owner chooses to move them

    def as_dict(self, home: Path) -> dict[str, Any]:
        return {"folder": display(self.folder, home), "exists": self.exists, "writable": self.writable,
                "boards_to_move": self.boards_elsewhere}


def _writable(folder: Path) -> bool:
    if not folder.is_dir():
        return False
    probe = folder / f".law-write-test-{secrets.token_hex(4)}"
    try:
        probe.write_bytes(b"")
        probe.unlink()
        return True
    except OSError:
        return False


class Boards:
    """The board index and files. Thread-safe: the API calls it from worker threads."""

    def __init__(self, paths: LawPaths, run: Runner = _run) -> None:
        self.paths = paths
        self.file = paths.state / "draw.json"
        self.run = run
        self._lock = threading.RLock()

    # ---- state ------------------------------------------------------------
    def _load(self) -> DrawState:
        try:
            return DrawState.model_validate_json(self.file.read_text())
        except FileNotFoundError:
            return DrawState()

    def _save(self, state: DrawState) -> None:
        atomic_write(self.file, state.model_dump_json(indent=2).encode())
        self.file.chmod(0o600)

    @contextlib.contextmanager
    def _edit(self) -> Iterator[DrawState]:
        with self._lock:
            state = self._load()
            yield state
            self._save(state)

    def folder(self) -> Path:
        state = self._load()
        return Path(state.folder) if state.folder else preset_folder(self.paths, "law")

    def list(self) -> list[Board]:
        return sorted(self._load().boards.values(), key=lambda b: -(b.last_saved or b.created))

    def get(self, board_id: str) -> Board:
        board = self._load().boards.get(board_id)
        if board is None:
            raise KeyError(f"no board {board_id}")
        return board

    def show(self, board: Board) -> dict[str, Any]:
        """A board as the Console shows it (paths as ~/...)."""
        out = board.model_dump(exclude={"last_sha"})
        out["folder"] = display(board.folder, self.paths.user_home)
        return out

    # ---- boards -----------------------------------------------------------
    def create(self, name: str) -> Board:
        """A new board in the current folder. Its file is written by the first save, when the room first opens."""
        clean = safe_name(name)
        with self._edit() as state:
            folder = Path(state.folder) if state.folder else preset_folder(self.paths, "law")
            taken = {b.file for b in state.boards.values() if b.folder == str(folder)}
            file = self._free_file(folder, clean, taken)
            board = Board(id=slug(clean), name=clean, folder=str(folder), file=file)
            while board.id in state.boards:
                board.id = slug(clean)
            state.boards[board.id] = board
        return board

    def _free_file(self, folder: Path, name: str, taken: set[str]) -> str:
        for n in range(1, 1000):
            file = f"{name}{TLDR_SUFFIX}" if n == 1 else f"{name} {n}{TLDR_SUFFIX}"
            if file not in taken and not (folder / file).exists() and not icloud_placeholder(folder / file).exists():
                return file
        raise ValueError(f"too many boards named {name!r} in this folder")

    def rename(self, board_id: str, name: str) -> Board:
        """Rename a board; its file keeps its name (renaming a synced file mid-session invites conflicts)."""
        with self._edit() as state:
            board = state.boards.get(board_id)
            if board is None:
                raise KeyError(f"no board {board_id}")
            board.name = safe_name(name)
            return board

    def forget(self, board_id: str) -> Board:
        """Remove a board from the list. Its file stays where it is."""
        with self._edit() as state:
            board = state.boards.pop(board_id, None)
        if board is None:
            raise KeyError(f"no board {board_id}")
        return board

    def delete(self, board_id: str) -> tuple[Board, Path | None]:
        """Remove a board from the list and move its file to LAW's trash (kept there for `trash_days`).

        Returns the board and where the file went (None when it had never been saved or was already gone).
        """
        board = self.forget(board_id)
        if not board.path.is_file():
            return board, None
        self.paths.trash.mkdir(parents=True, exist_ok=True)
        dest = self.paths.trash / f"board-{board.id}-{time.strftime('%Y%m%d-%H%M%S')}.tldr"
        shutil.move(board.path, dest)
        return board, dest

    def update(self, board_id: str, **fields: Any) -> Board:
        with self._edit() as state:
            board = state.boards.get(board_id)
            if board is None:
                raise KeyError(f"no board {board_id}")
            for key, value in fields.items():
                setattr(board, key, value)
            return board

    def ai_settings(self) -> AiSettings:
        return self._load().ai

    def set_ai(self, *, provider: str | None = None, model: str | None = None,
               custom_url: str | None = None) -> AiSettings:
        """Record a provider's model (empty clears it) and/or the custom service URL."""
        with self._edit() as state:
            if provider is not None and model is not None:
                if model.strip():
                    state.ai.models[provider] = model.strip()
                else:
                    state.ai.models.pop(provider, None)
            if custom_url is not None:
                state.ai.custom_url = custom_url.strip().rstrip("/") or None
            return state.ai.model_copy(deep=True)

    def count_cloud_call(self, board_id: str) -> int:
        with self._edit() as state:
            board = state.boards.get(board_id)
            if board is None:
                raise KeyError(f"no board {board_id}")
            board.cloud_calls += 1
            return board.cloud_calls

    # ---- files ------------------------------------------------------------
    def read(self, board_id: str) -> bytes | None:
        """The board's file, downloaded from iCloud first if needed; None if it was never saved."""
        board = self.get(board_id)
        path = board.path
        if not path.exists() and not icloud_placeholder(path).exists():
            if board.last_sha:
                self.update(board_id, outside_change="the board file is missing; LAW starts it again from empty")
            return None
        ensure_local(path, self.run)
        data = path.read_bytes()
        digest = sha(data)
        with self._edit() as state:
            live = state.boards[board_id]
            if live.last_sha and live.last_sha != digest:
                live.outside_change = (f"{live.file} changed outside LAW (another Mac or iCloud); the changed file "
                                       "was loaded")
            live.last_sha = digest
        return data

    def write(self, board_id: str, doc: Any) -> Board:
        """Save a board atomically. An outside change since LAW's last write is kept as a copy first."""
        check_tldr(doc)
        data = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode()
        board = self.get(board_id)
        path = board.path
        try:
            Path(board.folder).mkdir(parents=True, exist_ok=True)
            note = self._keep_outside_change(board, path)
            atomic_write(path, data)
        except OSError as exc:
            self.update(board_id, save_error=f"could not save to {display(path, self.paths.user_home)}: "
                                             f"{exc.strerror or exc}")
            raise
        with self._edit() as state:
            live = state.boards[board_id]
            live.last_sha, live.last_saved, live.save_error = sha(data), time.time(), None
            if note:
                live.outside_change = note
            return live

    def _keep_outside_change(self, board: Board, path: Path) -> str | None:
        if not board.last_sha or not path.exists() or is_dataless(path):
            return None
        current = path.read_bytes()
        if sha(current) == board.last_sha:
            return None
        stamp = time.strftime("%Y-%m-%d %H%M%S")
        copy = path.with_name(f"{path.stem} (changed outside LAW {stamp}){TLDR_SUFFIX}")
        atomic_write(copy, current)
        return (f"{board.file} had changed outside LAW; that version was kept as {copy.name} and the board "
                "saved over it")

    # ---- storage folder ---------------------------------------------------
    def check_folder(self, folder: Path) -> FolderCheck:
        moving = sum(1 for b in self.list() if Path(b.folder) != folder)
        return FolderCheck(folder, folder.is_dir(), _writable(folder), moving)

    def set_folder(self, folder: Path, *, create: bool, move: bool) -> dict[str, Any]:
        """Use `folder` for new boards; with `move`, move every board file there too.

        Returns what moved and what could not. A board whose file is in use by another program is moved anyway:
        macOS moves open files safely, and the next save writes to the new place.
        """
        if not folder.is_dir():
            if not create:
                raise FileNotFoundError(f"{display(folder, self.paths.user_home)} does not exist")
            folder.mkdir(parents=True, exist_ok=True)
        if not _writable(folder):
            raise PermissionError(f"LAW cannot write to {display(folder, self.paths.user_home)}")
        moved: list[str] = []
        failed: list[str] = []
        with self._edit() as state:
            state.folder = None if folder == preset_folder(self.paths, "law") else str(folder)
            if move:
                taken = {b.file for b in state.boards.values() if Path(b.folder) == folder}
                for board in state.boards.values():
                    if Path(board.folder) == folder:
                        continue
                    try:
                        self._move(board, folder, taken)
                        taken.add(board.file)
                        moved.append(board.name)
                    except OSError as exc:
                        failed.append(f"{board.name}: {exc.strerror or exc}")
        return {"folder": display(folder, self.paths.user_home), "moved": moved, "failed": failed}

    def _move(self, board: Board, folder: Path, taken: set[str]) -> None:
        src = board.path
        free = board.file not in taken and not (folder / board.file).exists()
        file = board.file if free else self._free_file(folder, Path(board.file).stem, taken)
        if src.exists() or icloud_placeholder(src).exists():
            ensure_local(src, self.run)
            dst = folder / file
            data = src.read_bytes()
            atomic_write(dst, data)  # copy, check, then remove: a failed copy never loses the board
            if sha(dst.read_bytes()) != sha(data):
                dst.unlink(missing_ok=True)
                raise OSError(f"the copy of {board.file} did not match")
            src.unlink()
        board.folder, board.file = str(folder), file

