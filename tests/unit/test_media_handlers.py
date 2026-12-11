"""Media handlers: the command each runs (from the registry's pinned tools and models), the file it returns, and
the plain error when an input is missing or the tool writes nothing. The tools themselves are faked."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from law import registry
from law.handlers import media
from law.paths import LawPaths
from law.queue.worker import Fatal

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    paths = LawPaths(repo=REPO, home=tmp_path / "LAW", user_home=tmp_path)
    rt = SimpleNamespace(reg=registry.load(paths.registry_file), paths=paths)
    seen: list[list[str]] = []
    writes = {"on": True}

    def silent() -> None:  # the tool writes nothing from now on (and no earlier output can stand in for it)
        import shutil

        writes["on"] = False
        shutil.rmtree(paths.outputs, ignore_errors=True)

    def outputs(cmd: list[str]) -> None:  # what each tool writes, as the real one would
        for flag in ("--output", "--output-path"):
            if flag in cmd:
                target = Path(cmd[cmd.index(flag) + 1])
                if flag == "--output-path":
                    target = target.with_name(target.name + ".txt")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("  transcribed words \n" if flag == "--output-path" else "file")
        if "--output_path" in cmd:
            folder = Path(cmd[cmd.index("--output_path") + 1])
            folder.mkdir(parents=True, exist_ok=True)
            (folder / f"{cmd[cmd.index('--file_prefix') + 1]}_000.wav").write_text("wav")

    async def fake_run_cmd(ctx: Any, cmd: list[str], **kw: Any) -> str:
        seen.append(cmd)
        if writes["on"]:
            outputs(cmd)
        return ""

    async def progress(_: str) -> None:
        return None

    monkeypatch.setattr(media, "run_cmd", fake_run_cmd)
    handlers = media.make_handlers(rt)  # type: ignore[arg-type]

    async def call(kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        ctx = SimpleNamespace(job=SimpleNamespace(payload=payload), progress=progress)
        return (await handlers[kind](ctx)).result

    return SimpleNamespace(call=call, seen=seen, rt=rt, silent=silent, tmp=tmp_path)


def _flag(cmd: list[str], name: str) -> str:
    return cmd[cmd.index(name) + 1]


async def test_image_uses_the_pinned_model_and_its_options(run: Any) -> None:
    spec = run.rt.reg.media["image"]
    out = await run.call("image", {"prompt": "a lighthouse", "seed": 7, "width": 768})
    cmd = run.seen[-1]
    assert out["image"].endswith(".png") and _flag(cmd, "--model") == spec.model
    assert _flag(cmd, "--seed") == "7" and _flag(cmd, "--width") == "768" and _flag(cmd, "--height") == "1024"
    run.silent()
    with pytest.raises(Fatal, match="produced no file"):
        await run.call("image", {"prompt": "x"})


async def test_edit_needs_real_input_images(run: Any) -> None:
    with pytest.raises(Fatal, match="needs an input image"):
        await run.call("edit", {"prompt": "dusk"})
    with pytest.raises(Fatal, match="no such image"):
        await run.call("edit", {"prompt": "dusk", "image": str(run.tmp / "gone.png")})
    src = run.tmp / "in.png"
    src.write_text("png")
    out = await run.call("edit", {"prompt": "make it dusk", "image": str(src)})
    assert out["sources"] == [str(src)] and str(src) in run.seen[-1]
    run.silent()
    with pytest.raises(Fatal, match="produced no file"):
        await run.call("edit", {"prompt": "x", "images": [str(src)]})


async def test_upscale_speech_and_transcription(run: Any) -> None:
    with pytest.raises(Fatal, match="no such image"):
        await run.call("upscale", {"image": str(run.tmp / "gone.png")})
    src = run.tmp / "in.png"
    src.write_text("png")
    assert (await run.call("upscale", {"image": str(src)}))["image"].endswith(".png")
    said = await run.call("tts", {"text": "good morning", "voice": "af_heart"})
    assert said["audio"].endswith(".wav") and _flag(run.seen[-1], "--voice") == "af_heart"
    with pytest.raises(Fatal, match="needs ref_audio"):
        await run.call("voice", {"text": "hello"})
    sample = run.tmp / "me.wav"
    sample.write_text("wav")
    assert (await run.call("voice", {"text": "hello", "ref_audio": str(sample)}))["audio"]
    assert _flag(run.seen[-1], "--ref_audio") == str(sample)
    with pytest.raises(Fatal, match="no such audio"):
        await run.call("stt", {"audio": str(run.tmp / "gone.ogg")})
    heard = await run.call("stt", {"audio": str(sample)})
    assert heard["text"] == "transcribed words"
    run.silent()
    with pytest.raises(Fatal, match="TTS produced no audio"):
        await run.call("tts", {"text": "x"})
    with pytest.raises(Fatal, match="transcription produced no file"):
        await run.call("stt", {"audio": str(sample)})


async def test_music_reads_length_and_lyrics_from_the_request(run: Any) -> None:
    out = await run.call("music", {"caption": "upbeat Malay pop, 2 min\nlyrics:\nHujan di KL\nlampu jalan"})
    cmd = run.seen[-1]
    assert out["audio"].endswith(".wav") and _flag(cmd, "--duration") == "120"
    assert "Hujan di KL" in _flag(cmd, "--lyrics") and "lyrics" not in _flag(cmd, "--caption").lower()
    await run.call("music", {"caption": "lofi beat", "duration": 45, "seed": 3})
    assert _flag(run.seen[-1], "--lyrics") == "[instrumental]" and _flag(run.seen[-1], "--seed") == "3"
    run.silent()
    with pytest.raises(Fatal, match="produced no file"):
        await run.call("music", {"caption": "x"})


async def test_video_length_and_animation_input(run: Any) -> None:
    out = await run.call("video", {"prompt": "8s, drone shot over the city", "seed": 1})
    cmd = run.seen[-1]
    assert out["video"].endswith(".mp4") and _flag(cmd, "--frames") == "129" and _flag(cmd, "--seed") == "1"
    with pytest.raises(Fatal, match="animate needs an input image"):
        await run.call("animate", {"prompt": "leaves moving"})
    photo = run.tmp / "photo.jpg"
    photo.write_text("jpg")
    await run.call("animate", {"prompt": "slow push-in", "image": str(photo)})
    assert _flag(run.seen[-1], "--image-path") == str(photo)
    run.silent()
    with pytest.raises(Fatal, match="produced no file"):
        await run.call("video", {"prompt": "x"})


async def test_a_board_recording_is_deleted_after_transcription_but_never_a_file_outside_law_tmp(run: Any) -> None:
    run.rt.paths.tmp.mkdir(parents=True, exist_ok=True)
    upload = run.rt.paths.tmp / "draw-voice-1.wav"
    upload.write_text("wav")
    assert (await run.call("stt", {"audio": str(upload), "delete_audio": True}))["text"] == "transcribed words"
    assert not upload.exists()
    mine = run.tmp / "owner-memo.wav"
    mine.write_text("wav")
    await run.call("stt", {"audio": str(mine), "delete_audio": True})
    assert mine.exists()


async def test_a_voice_note_leaves_no_transcript_and_a_spoken_reply_lives_in_law_tmp(run: Any) -> None:
    run.rt.paths.tmp.mkdir(parents=True, exist_ok=True)
    note = run.rt.paths.tmp / "tg-voice.ogg"
    note.write_text("ogg")
    got = await run.call("stt", {"audio": str(note), "delete_audio": True})
    assert got == {"text": "transcribed words"} and not note.exists()
    assert not list(run.rt.paths.outputs.rglob("stt-*")) and not list(run.rt.paths.tmp.rglob("stt-*"))


def test_old_voice_files_are_swept_and_new_ones_kept(tmp_path: Path) -> None:
    old, new = tmp_path / "tts-old.wav", tmp_path / "tts-new.wav"
    old.write_text("x")
    new.write_text("x")
    os.utime(old, (1000.0, 1000.0))
    os.utime(new, (5000.0, 5000.0))
    media.sweep_voice(tmp_path, now=1000.0 + media.VOICE_KEEP_S + 1)
    assert not old.exists() and new.exists()
