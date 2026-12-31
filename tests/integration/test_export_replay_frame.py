"""F04 exports actual selected world state without weakening replay verification."""

import json
import os
from collections.abc import Callable, Sequence
from dataclasses import replace
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import ModuleType
from typing import cast

import pytest

from ludoweave.app.replay import InputReplay
from ludoweave.assets import AssetError
from ludoweave.assets.pipeline import decode_png
from ludoweave.render import (
    CaptureImage,
    CommandList,
    NullRenderDevice,
    Submission,
    SurfaceDescriptor,
    SurfaceHandle,
)
from ludoweave.world import ReplayDivergenceError

_ROOT = Path(__file__).resolve().parents[2]


def _module(name: str, folder: str = "examples") -> ModuleType:
    spec = spec_from_file_location(name, _ROOT / folder / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _record(path: Path, ticks: int = 4) -> InputReplay:
    artifact = cast(Callable[[int], InputReplay], _module("input_replay").record)(ticks)
    path.write_bytes(artifact.canonical_bytes())
    return artifact


def _main(module: ModuleType, arguments: Sequence[str]) -> int:
    return cast(Callable[[Sequence[str]], int], module.main)(arguments)


class _CaptureDevice(NullRenderDevice):
    """Synthetic capture proves orchestration, never graphics output."""

    def __init__(self, *, fail: bool = False) -> None:
        super().__init__()
        self.closed = False
        self.fail = fail
        self.width = 0
        self.height = 0
        self.labels: list[str] = []

    def create_surface(self, descriptor: SurfaceDescriptor) -> SurfaceHandle:
        self.width, self.height = descriptor.width, descriptor.height
        return super().create_surface(descriptor)

    def submit(self, command_lists: Sequence[CommandList]) -> Submission:
        self.labels.extend(command.label for command in command_lists)
        return super().submit(command_lists)

    def capture_surface(self, handle: SurfaceHandle) -> CaptureImage:
        if self.fail:
            raise RuntimeError("injected capture failure")
        return CaptureImage(self.width, self.height, b"\x10\x20\x30\xff" * self.width * self.height)

    def close(self) -> None:
        self.closed = True
        super().close()


@pytest.mark.parametrize("tick", [0, 2, 4])
@pytest.mark.parametrize("status", [False, True])
def test_export_selected_boundary_and_png_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tick: int, status: bool
) -> None:
    path, output = tmp_path / "recording.json", tmp_path / "frame"
    artifact = _record(path)
    original = path.read_bytes()
    module, device = _module("export_replay_frame"), _CaptureDevice()
    monkeypatch.setattr(module, "_device", lambda: device)
    args = [
        str(path),
        "--tick",
        str(tick),
        "--output",
        str(output),
        "--width",
        "16",
        "--height",
        "8",
    ]
    assert _main(module, args + (["--status"] if status else [])) == 0
    manifest = json.loads((output / "manifest.json").read_bytes())
    png = (output / "frame.png").read_bytes()
    decoded = decode_png(png)
    assert (decoded.width, decoded.height) == (16, 8)
    assert decoded.rgba8 == b"\x10\x20\x30\xff" * 128
    assert manifest["recording_sha256"] == sha256(original).hexdigest()
    assert manifest["artifact_hash"] == artifact.artifact_hash()
    expected = (
        artifact.timeline.header.initial_state_hash
        if tick == 0
        else artifact.timeline.batches[tick - 1].post_hash
    )
    assert manifest["state_hash"] == expected
    assert manifest["tick"] == tick
    assert manifest["status"] is status
    assert manifest["png_sha256"] == sha256(png).hexdigest()
    assert manifest["rgba8_sha256"] == sha256(decoded.rgba8).hexdigest()
    assert device.labels == ["replay-export"] + (["export-status"] if status else [])
    assert device.closed and path.read_bytes() == original
    assert sorted(p.name for p in output.iterdir()) == ["frame.png", "manifest.json"]


@pytest.mark.parametrize(
    "extra",
    [
        ["--tick", "-1"],
        ["--tick", "5"],
        ["--width", "0"],
        ["--height", "2049"],
        ["--width", "2048", "--height", "2048"],
    ],
)
def test_invalid_selection_rejected_before_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: list[str]
) -> None:
    path, output = tmp_path / "recording.json", tmp_path / "frame"
    _record(path)
    module = _module("export_replay_frame")
    monkeypatch.setattr(module, "_device", lambda: pytest.fail("provider constructed"))
    with pytest.raises(SystemExit) as error:
        _main(module, [str(path), "--tick", "0", "--output", str(output), *extra])
    assert error.value.code == 2
    assert not output.exists()


def test_corruption_after_selected_boundary_is_never_exported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, output = tmp_path / "recording.json", tmp_path / "frame"
    artifact = _record(path)
    last = replace(artifact.timeline.batches[-1], post_hash="sha256:" + "0" * 64)
    altered = replace(
        artifact,
        timeline=replace(
            artifact.timeline, batches=(*artifact.timeline.batches[:-1], last), checkpoints=()
        ),
    )
    path.write_bytes(altered.canonical_bytes())
    module = _module("export_replay_frame")
    monkeypatch.setattr(module, "_device", lambda: pytest.fail("provider constructed"))
    with pytest.raises(ReplayDivergenceError):
        _main(module, [str(path), "--tick", "0", "--output", str(output)])
    assert not output.exists()


def test_existing_output_preserved_before_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "existing"
    output.mkdir()
    sentinel = output / "private.txt"
    sentinel.write_text("preserved")
    module = _module("export_replay_frame")
    monkeypatch.setattr(module, "_device", lambda: pytest.fail("provider constructed"))
    with pytest.raises(SystemExit):
        _main(module, ["missing.json", "--tick", "0", "--output", str(output)])
    assert sentinel.read_text() == "preserved"


def test_capture_failure_closes_device_without_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, output = tmp_path / "recording.json", tmp_path / "frame"
    _record(path)
    module, device = _module("export_replay_frame"), _CaptureDevice(fail=True)
    monkeypatch.setattr(module, "_device", lambda: device)
    with pytest.raises(RuntimeError, match="injected capture"):
        _main(module, [str(path), "--tick", "2", "--output", str(output)])
    assert device.closed and not output.exists()


def test_write_failure_closes_device_and_removes_only_owned_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, output = tmp_path / "recording.json", tmp_path / "frame"
    _record(path)
    module, device = _module("export_replay_frame"), _CaptureDevice()
    monkeypatch.setattr(module, "_device", lambda: device)

    def fail(_descriptor: int) -> None:
        assert device.closed
        raise OSError("injected sync failure")

    monkeypatch.setattr("os.fsync", fail)
    with pytest.raises(OSError, match="injected sync"):
        _main(module, [str(path), "--tick", "2", "--output", str(output)])
    assert device.closed and not output.exists()


def test_late_output_collision_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, output = tmp_path / "recording.json", tmp_path / "frame"
    _record(path)
    module, device = _module("export_replay_frame"), _CaptureDevice()

    def provider() -> _CaptureDevice:
        output.mkdir()
        (output / "sentinel").write_text("keep")
        return device

    monkeypatch.setattr(module, "_device", provider)
    with pytest.raises(FileExistsError):
        _main(module, [str(path), "--tick", "2", "--output", str(output)])
    assert device.closed and (output / "sentinel").read_text() == "keep"


@pytest.mark.parametrize("collision", ["manifest.pending", "manifest.json"])
def test_manifest_collision_preserves_foreign_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, collision: str
) -> None:
    path, output = tmp_path / "recording.json", tmp_path / "frame"
    _record(path)
    module, device = _module("export_replay_frame"), _CaptureDevice()
    monkeypatch.setattr(module, "_device", lambda: device)
    sync = os.fsync
    foreign = output / collision

    def inject(descriptor: int) -> None:
        sync(descriptor)
        if not foreign.exists():
            foreign.write_bytes(b"keep")

    monkeypatch.setattr(os, "fsync", inject)
    with pytest.raises(FileExistsError):
        _main(module, [str(path), "--tick", "2", "--output", str(output)])
    assert device.closed and list(output.iterdir()) == [foreign]
    assert foreign.read_bytes() == b"keep"


@pytest.mark.parametrize("stage", ["manifest-sync", "publish", "pending-cleanup"])
def test_export_commit_boundary_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    path, output = tmp_path / "input.json", tmp_path / "frame"
    artifact = _record(path)
    original = path.read_bytes()
    module = _module("export_replay_frame")
    args = [str(path), "--tick", "2", "--output", str(output), "--width", "16", "--height", "8"]
    pending = output / "manifest.pending"
    committed = output / "manifest.json"
    sync, unlink = os.fsync, Path.unlink
    device = _CaptureDevice()
    injected = False

    def interrupt() -> None:
        nonlocal injected
        injected = True
        assert device.closed
        raise OSError("injected publication failure")

    def fail_second_sync(descriptor: int) -> None:
        if pending.exists():
            interrupt()
        sync(descriptor)

    def fail_link(source: Path, destination: Path) -> None:
        assert source == pending and destination == committed
        interrupt()

    def fail_cleanup(target: Path, missing_ok: bool = False) -> None:
        if target == pending:
            assert committed.is_file()
            interrupt()
        unlink(target, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(module, "_device", lambda: device)
        if stage == "pending-cleanup":
            patch.setattr(Path, "unlink", fail_cleanup)
            assert _main(module, args) == 0
            assert pending.samefile(committed)
        else:
            if stage == "manifest-sync":
                patch.setattr(os, "fsync", fail_second_sync)
            else:
                patch.setattr(os, "link", fail_link)
            with pytest.raises(OSError, match="injected publication"):
                _main(module, args)
            assert not output.exists()
    assert injected and device.closed and path.read_bytes() == original
    if stage != "pending-cleanup":
        retry = _CaptureDevice()
        monkeypatch.setattr(module, "_device", lambda: retry)
        assert _main(module, args) == 0
        assert retry.closed
    manifest = json.loads(committed.read_bytes())
    assert manifest["state_hash"] == artifact.timeline.batches[1].post_hash
    assert manifest["png_sha256"] == sha256((output / "frame.png").read_bytes()).hexdigest()
    assert path.read_bytes() == original


@pytest.mark.parametrize("width,height", [(1, 5), (3, 1), (65, 7), (2048, 2)])
def test_capture_rows_and_alpha_survive_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, width: int, height: int
) -> None:
    # Distinct rows and channels reveal flips, padding and alpha conversion.
    pixels = bytes(
        channel
        for y in range(height)
        for x in range(width)
        for channel in (x % 256, y, (x + y * 17) % 256, (0, 127, 255)[(x + y) % 3])
    )

    class PatternDevice(_CaptureDevice):
        def capture_surface(self, handle: SurfaceHandle) -> CaptureImage:
            return CaptureImage(self.width, self.height, pixels)

    module, device = _module("export_replay_frame"), PatternDevice()
    monkeypatch.setattr(module, "_device", lambda: device)
    path, output = tmp_path / "recording.json", tmp_path / "frame"
    _record(path)
    assert (
        _main(
            module,
            [
                str(path),
                "--tick",
                "1",
                "--output",
                str(output),
                "--width",
                str(width),
                "--height",
                str(height),
            ],
        )
        == 0
    )
    png = (output / "frame.png").read_bytes()
    decoded = decode_png(png)
    assert (decoded.width, decoded.height, decoded.rgba8) == (width, height, pixels)
    manifest = json.loads((output / "manifest.json").read_bytes())
    assert manifest["rgba8_sha256"] == sha256(pixels).hexdigest()
    assert manifest["png_sha256"] == sha256(png).hexdigest()
    damaged = bytearray(png)
    damaged[damaged.index(b"IDAT") + 4] ^= 1
    with pytest.raises(AssetError):
        decode_png(bytes(damaged))
    assert device.closed


def test_transposed_capture_is_never_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class TransposedDevice(_CaptureDevice):
        def capture_surface(self, handle: SurfaceHandle) -> CaptureImage:
            return CaptureImage(self.height, self.width, bytes(self.width * self.height * 4))

    module, device = _module("export_replay_frame"), TransposedDevice()
    monkeypatch.setattr(module, "_device", lambda: device)
    path, output = tmp_path / "recording.json", tmp_path / "frame"
    _record(path)
    with pytest.raises(RuntimeError, match="capture dimensions"):
        _main(
            module,
            [str(path), "--tick", "1", "--output", str(output), "--width", "3", "--height", "2"],
        )
    assert device.closed and not output.exists()


def test_recheck_published_frame_without_renderer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, output = tmp_path / "recording.json", tmp_path / "frame"
    _record(path)
    module = _module("export_replay_frame")
    monkeypatch.setattr(module, "_device", _CaptureDevice)
    args = [str(path), "--tick", "2", "--width", "16", "--height", "8"]
    assert _main(module, [*args, "--output", str(output)]) == 0
    module = _module("verify_replay_frame", "tools")
    verify = [*args, "--verify-bundle", str(output)]
    marker = output / "manifest.json"
    image = output / "frame.png"
    original = marker.read_bytes()
    assert _main(module, verify) == 0
    for extra in [["--status"], ["--tick", "3"], ["--width", "8"]]:
        with pytest.raises(SystemExit):
            _main(module, verify + extra)
    assert marker.read_bytes() == original
    marker.rename(output / "manifest.pending")
    with pytest.raises(FileNotFoundError):
        _main(module, verify)
    for altered in [original + b" ", b"x" * 4097]:
        marker.write_bytes(altered)
        with pytest.raises(SystemExit):
            _main(module, verify)
        assert marker.read_bytes() == altered
    marker.write_bytes(original)
    png = image.read_bytes()
    image.write_bytes(png[:-1])
    with pytest.raises(AssetError):
        _main(module, verify)
    image.write_bytes(png)
    assert _main(module, verify) == 0
