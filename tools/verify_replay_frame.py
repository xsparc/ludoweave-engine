"""Recheck a Clockwork Arena frame against the original replay without a renderer."""

import argparse
import json
from collections.abc import Sequence
from hashlib import sha256
from pathlib import Path

from ludoweave.app import RecordedInputSource
from ludoweave.app.replay import InputReplay
from ludoweave.assets.pipeline import decode_png
from ludoweave.samples import create_clockwork_arena
from ludoweave.samples.clockwork_arena import (
    ARENA_LOCK_HASH,
    ARENA_PLATFORM_PROFILE,
    ARENA_PROJECT_SCHEMA,
    ArenaTickExecutor,
)
from ludoweave.world import ReplayRunner


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact", type=Path)
    parser.add_argument("--tick", type=int, required=True, help="absolute recorded boundary")
    parser.add_argument("--verify-bundle", type=Path, required=True)
    parser.add_argument("--width", type=int, default=960)
    parser.add_argument("--height", type=int, default=540)
    parser.add_argument(
        "--status", action="store_true", help="expect a tick label (default: hidden)"
    )
    args = parser.parse_args(argv)
    if (
        not 1 <= args.width <= 2048
        or not 1 <= args.height <= 2048
        or args.width * args.height > 1_048_576
    ):
        parser.error("dimensions must be 1..2048 with at most 1048576 pixels")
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
    directory = args.verify_bundle
    with (directory / "manifest.json").open("rb") as marker:
        recorded = marker.read(4097)
    with (directory / "frame.png").open("rb") as image:
        png = image.read(5_242_881)
    if len(recorded) > 4096 or len(png) > 5_242_880:
        parser.error("frame bundle exceeds export limits")
    decoded = decode_png(png)
    if (decoded.width, decoded.height) != (args.width, args.height):
        parser.error("image dimensions differ from the requested frame")
    pixels = decoded.rgba8
    manifest = {
        "schema": "ludoweave.input-replay-frame/1",
        "recording_sha256": sha256(data).hexdigest(),
        "artifact_hash": artifact.artifact_hash(),
        "verification": "pass",
        "verified_final_state_hash": verified.session.state_hash,
        "tick": args.tick,
        "state_hash": restored.session.state_hash,
        "width": args.width,
        "height": args.height,
        "status": bool(args.status),
        "renderer": "wgpu",
        "image": "frame.png",
        "png_sha256": sha256(png).hexdigest(),
        "rgba8_sha256": sha256(pixels).hexdigest(),
    }
    encoded = (json.dumps(manifest, sort_keys=True) + "\n").encode("utf-8")
    if recorded != encoded:
        parser.error("frame bundle does not match the replay and export settings")
    print(encoded.decode("utf-8"), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
