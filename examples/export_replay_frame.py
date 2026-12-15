"""Export one fully verified Clockwork Arena replay boundary as PNG and JSON."""

import argparse
import json
import os
import struct
import zlib
from collections.abc import Sequence
from contextlib import suppress
from hashlib import sha256
from pathlib import Path

from ludoweave.app import RecordedInputSource
from ludoweave.app.replay import InputReplay
from ludoweave.render import (
    Camera2D,
    CaptureImage,
    Color,
    CommandList,
    DiagnosticTextCommand,
    PipelineDescriptor,
    RenderDevice,
    RenderExtractor,
    SurfaceDescriptor,
    SurfaceKind,
    TextureData,
    TextureDescriptor,
    TextureFormat,
    TextureUsage,
)
from ludoweave.samples import create_clockwork_arena
from ludoweave.samples.clockwork_arena import (
    ARENA_LOCK_HASH,
    ARENA_PLATFORM_PROFILE,
    ARENA_PROJECT_SCHEMA,
    ArenaTickExecutor,
    ClockworkArena,
)
from ludoweave.world import ReplayRunner


def _device() -> RenderDevice:
    from ludoweave.render.backends.wgpu import WgpuRenderDevice

    return WgpuRenderDevice()


def _png(capture: CaptureImage) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    stride = capture.width * 4
    scanlines = b"".join(
        b"\0" + capture.pixels[start : start + stride]
        for start in range(0, len(capture.pixels), stride)
    )
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", capture.width, capture.height, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(scanlines))
        + chunk(b"IEND", b"")
    )


def _publish(output: Path, png: bytes, manifest: bytes) -> None:
    # Exclusive directory creation is the final race-safe no-overwrite gate.
    # manifest.json is the commit marker: readers must ignore incomplete bundles.
    output.mkdir(mode=0o700)
    image = output / "frame.png"
    pending = output / "manifest.pending"
    committed = output / "manifest.json"
    owned: list[Path] = []
    try:
        for path, data in ((image, png), (pending, manifest)):
            with path.open("xb") as stream:
                owned.append(path)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        # Publish only if the marker does not already exist.
        os.link(pending, committed)
    except BaseException:
        for path in owned:
            with suppress(OSError):
                path.unlink()
        with suppress(OSError):
            output.rmdir()
        raise
    # The bundle is committed even if removing the temporary name fails.
    with suppress(OSError):
        pending.unlink()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact", type=Path)
    parser.add_argument("--tick", type=int, required=True, help="absolute recorded boundary")
    parser.add_argument("--output", type=Path, required=True, help="new output directory")
    parser.add_argument("--width", type=int, default=960)
    parser.add_argument("--height", type=int, default=540)
    parser.add_argument(
        "--status", action="store_true", help="include a tick label (default: hidden)"
    )
    args = parser.parse_args(argv)
    if (
        not 1 <= args.width <= 2048
        or not 1 <= args.height <= 2048
        or args.width * args.height > 1_048_576
    ):
        parser.error("dimensions must be 1..2048 with at most 1048576 pixels")
    if args.output.exists() or args.output.is_symlink():
        parser.error("output must not already exist")
    with args.artifact.open("rb") as stream:
        data = stream.read(67_108_865)
    artifact = InputReplay.from_json(data)
    timeline = artifact.timeline
    if len(timeline.batches) > 3600 or len(artifact.snapshots) > 3600:
        parser.error("frame export supports at most 3600 batches and ticks")
    positions = {timeline.header.initial_tick: 0}
    for index, batch in enumerate(timeline.batches, 1):
        positions.setdefault(batch.end_tick, index)
    if args.tick not in positions:
        parser.error("tick must be a recorded boundary within the artifact")

    composition = create_clockwork_arena(RecordedInputSource())
    runner = ReplayRunner(
        composition.codec,
        project_schema=ARENA_PROJECT_SCHEMA,
        dependency_lock_hash=ARENA_LOCK_HASH,
        platform_profile=ARENA_PLATFORM_PROFILE,
    )
    # Verify the entire artifact, including everything after the selected tick.
    verified = artifact.replay(runner, ArenaTickExecutor)
    kernel = ArenaTickExecutor(artifact)
    restored = runner.replay(timeline, tick_executor=kernel, max_batches=positions[args.tick])
    arena = ClockworkArena(restored.session, composition.codec, kernel)
    device = _device()
    try:
        surface = device.create_surface(
            SurfaceDescriptor(
                args.width, args.height, TextureFormat.RGBA8_UNORM, SurfaceKind.OFFSCREEN
            )
        )
        texture = device.create_texture(
            TextureDescriptor(
                1,
                1,
                TextureFormat.RGBA8_UNORM,
                TextureUsage.SAMPLED | TextureUsage.COPY_DESTINATION,
            ),
            TextureData(b"\xff\xff\xff\xff", 4),
        )
        pipeline = device.create_pipeline(PipelineDescriptor(TextureFormat.RGBA8_UNORM))
        commands = [
            RenderExtractor().build_command_list(
                arena.presentation(texture),
                target=surface,
                pipeline=pipeline,
                label="replay-export",
            )
        ]
        if args.status:
            commands.append(
                CommandList(
                    "export-status",
                    (
                        DiagnosticTextCommand(
                            f"REPLAY TICK {args.tick}", -228.0, 126.0, Color(1.0, 1.0, 1.0, 1.0)
                        ),
                    ),
                    surface,
                    Camera2D(viewport_width=480.0, viewport_height=270.0).orthographic_matrix(),
                )
            )
        device.submit(tuple(commands))
        device.poll()
        capture = device.capture_surface(surface)
        if (capture.width, capture.height) != (args.width, args.height):
            raise RuntimeError("capture dimensions disagree with requested surface")
        png = _png(capture)
    finally:
        device.close()
    manifest = {
        "schema": "ludoweave.input-replay-frame/1",
        "recording_sha256": sha256(data).hexdigest(),
        "artifact_hash": artifact.artifact_hash(),
        "verification": "pass",
        "verified_final_state_hash": verified.session.state_hash,
        "tick": args.tick,
        "state_hash": arena.session.state_hash,
        "width": capture.width,
        "height": capture.height,
        "status": bool(args.status),
        "renderer": "wgpu",
        "image": "frame.png",
        "png_sha256": sha256(png).hexdigest(),
        "rgba8_sha256": sha256(capture.pixels).hexdigest(),
    }
    encoded = (json.dumps(manifest, sort_keys=True) + "\n").encode("utf-8")
    _publish(args.output, png, encoded)
    print(encoded.decode("utf-8"), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
