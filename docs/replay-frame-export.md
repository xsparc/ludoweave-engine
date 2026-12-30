# Export a replay frame

F04 exports one recorded Clockwork Arena tick boundary as a PNG and a JSON
manifest. This uses the optional wgpu backend offscreen; it opens no window.
The entire recording is verified before any graphics device is constructed,
including transactions after the requested tick. A fresh replay reconstructs
the selected boundary. Live input never enters that world.

```console
uv run --frozen python examples/input_replay.py record session.json --ticks 120
uv run --frozen --extra graphics python examples/export_replay_frame.py session.json --tick 60 --output frame-60
```

The new directory contains `frame.png` and `manifest.json`. Dimensions default
to 960 by 540; `--width` and `--height` each accept 1 through 2048, with at most
1,048,576 pixels. Export is limited to 3,600 batches and input snapshots, matching
the existing viewer. The tick must be an actual recorded boundary, including
the initial or final boundary; a tick inside a multi-tick batch is rejected.

The image has no status overlay by default. Add `--status` to include a small
tick label. The camera is the existing arena camera; changing dimensions changes
resolution and can stretch the image when a different aspect ratio is chosen.
There is no video encoder, live window capture, external font or network upload.

The manifest binds exact input bytes (`recording_sha256`), canonical artifact
identity (`artifact_hash`), selected world state (`state_hash`), verified final
world state, tick, dimensions, status choice, PNG bytes and captured RGBA8 bytes.
Hashes establish correspondence, not authorship. PNGs can differ across graphics
devices or drivers even when world hashes agree; no cross-GPU pixel identity is
promised. A synthetic capture fixture tests orchestration only; the graphics
suite separately exercises actual wgpu capture and PNG decoding.

Existing destinations, including empty directories and symlinks, are refused.
Capture and encoding complete, and graphics resources close, before an exclusive
directory creation reserves the destination. Each bounded file is flushed and
synced. An exclusive hard link publishes the prepared manifest as
`manifest.json`. Use a filesystem with same-directory hard link support.
A collision at either manifest name preserves the existing file. After a
successful link, cleanup failure can leave a second name (`manifest.pending`)
for the completed manifest. Consumers must ignore directories without that marker and check image
hashes. Ordinary write failures remove only the newly created files and empty
directory. Process termination can leave an incomplete directory for manual
inspection; this is not a physical power-loss durability guarantee. Choose a
stable, operator-controlled parent directory; hostile concurrent filesystem
mutation is outside this example's contract. Replay bytes are never rewritten.

## Recovering from publication failures

Treat `manifest.json` as the commit marker. A failure syncing the pending
manifest or publishing the link can leave no bundle at all. Retry only at
a new or absent path. If removing `manifest.pending` fails after publication,
the committed manifest remains valid. Check the PNG digest before using it.
The integration suite injects failures on both sides of this boundary and
checks the recorded tick and image digest after recovery. It does not
simulate a filesystem power loss.

## Checking recovered pixels

Decode the image as tightly packed RGBA8. Compare the dimensions with the
requested surface and hash the decoded rows in order, including RGB bytes
under transparent pixels. This digest is independent of PNG compression.
The export tests use asymmetric synthetic patterns at widths 1, 3, 65 and
2048 to expose row padding, flips and channel conversion. They also reject
damaged image data and a capture with transposed dimensions before use.

## Offline bundle recheck

Run `python tools/verify_replay_frame.py recording.json --tick 2 --width 16 --height 8 --verify-bundle frame`
with the original dimensions and status option. This replays the recording
and reconstructs the selected state without opening a graphics device.
The committed manifest must match the canonical frame metadata, PNG digest
and decoded pixel digest. A pending marker alone is insufficient. Input
files stay unchanged. Use a trusted stable directory and regular files.
This detects mix-ups and damage. A party able to replace both image and
manifest can invent pixels. Visual correctness still requires rendering.
