# Validation

2026-12-03: Encrypt variants added. All 17 Python unittest cases (11 existing,
6 new with multiple color/depth subcases) and 3 JavaScript tests pass locally.
The Encrypt tests use real PyTorch tensors and the imageio-ffmpeg CPU executable;
only the ComfyUI server/API are stubbed. Verified:

- 8/10-bit sRGB/HLG/PQ encoding and scaled SDR previews through pipes.
- AAC audio with padding, exact decoded video frame count, and MP4/MKV stream-copy
  payload preservation, including workflow metadata.
- No Python temporary media/stderr files: those APIs are made to fail in the
  complete create/audio/preview/save chain test. Store artifacts contain ciphertext.
- AES-GCM authentication failure after tampering; inability to read after key loss.
- Cancellation, failed FFmpeg, encoded-size limits, output expiry, and rejection
  of ordinary VIDEO inputs or plaintext save destinations.
- Browser-delivery HTTP endpoints, no-store headers, acknowledgement deletion,
  and preservation of the reusable encrypted VIDEO after download.
- Frontend auto/manual download, preview mode, retry after failed transfer,
  acknowledgement ordering and Blob URL cleanup.

Fragmented MP4 with reordered B-frames exposed an initial timestamp offset in the
audio test. Encrypt encoding now uses `-bf 0` and delayed movie headers; the test
passes with the original frame count. B-frame compression efficiency is therefore
not identical to the existing disk-based encoder.

NVENC hardware, live ComfyUI/browser playback, RunPod and Ubuntu FFmpeg 6.1 have
not been executed for the Encrypt variants. Native VIDEO decoding is delegated
to ComfyUI's BytesIO-capable VideoFromFile; its runtime integration remains to be
verified on a live installation.

Commands (with requirements, torch, numpy, aiohttp and imageio-ffmpeg installed):

```bash
python -m unittest -v test_encrypted test_encoding
node --test test_encrypted_frontend.mjs
```

2026-10-24: all 11 tests pass with Windows FFmpeg 7.1 (imageio-ffmpeg),
NumPy tensors and ComfyUI stubs. Added real HLG/PQ preview encoding checks:
BT.709 tags, changed pixel luminance, scaled dimensions and removal of HDR
side data. Verified libx265 Main 10 PQ/BT.2020 output, supplied mastering
luminance and MaxCLL/MaxFALL, and identical encoded payloads after MP4/MKV
stream-copy. Blank and individually supplied metadata fields were decoded
to confirm that absent fields are not synthesized. Invalid values and
incompatible encoder/color/depth combinations are rejected. Existing tests
for SDR, preview switching and workflow metadata also pass.
NVENC hardware, live ComfyUI/browser playback and Ubuntu FFmpeg 6.1 were
not executed in this run.

2026-10-14: `test_encoding.py` passes all three tests, including six real
libx264 encode/decode/remux combinations (8/10-bit x sRGB/HLG/PQ), using the
Windows FFmpeg 7.1 executable bundled with imageio-ffmpeg 0.6.0. NumPy-backed
tensor and ComfyUI shims are used; no real PyTorch/ComfyUI installation is available.

Verified in this run:
- Correct output pixel formats and primaries/matrix/transfer tags after Save Video.
- Encoded video payload hashes unchanged by stream-copy; all four test frames decode.
- Float16 input is promoted before 16-bit RGB scaling to prevent overflow.
- Auto bit depth, NVIDIA auto encoder selection, and P010 selection for 10-bit NVENC.
- Clear rejection of 10-bit H.264 NVENC, invalid settings and unavailable encoders.
- Save rejects requests to change the encoded bit depth.

The first test run exposed missing transfer/primaries tags with this FFmpeg build.
Setting frame properties explicitly with `setparams` fixed all six combinations.
Ubuntu 24.04/FFmpeg 6.1 compatibility was reviewed against upstream source and
Ubuntu package information (links in README); it was not executed on Ubuntu.
NVENC hardware encoding, UI discovery, real PyTorch and HDR display playback still
require verification on the target server. No remote server was accessed.

To rerun: install numpy and imageio-ffmpeg in a test environment, then run
`python test_encoding.py` from this directory. These are test-only dependencies.

## Earlier baseline

2026-09-17: four automated test cases passed using an actual external FFmpeg
executable and libx264 on Windows. This environment has no ComfyUI/PyTorch/GPU;
ComfyUI interfaces and tensor operations were replaced with test shims backed by
NumPy. These tests do not establish compatibility with a particular installed
ComfyUI release or prove that NVENC works on the target RunPod.

Verified:
- Encoding 12 RGB frames; decoding yields all 12 at the expected dimensions.
- Saving MP4, MKV and an in-memory file; workflow/prompt metadata survive.
- Compressed video packet hashes match before/after Save Video stream-copy.
- Short audio is padded and long audio is trimmed to the video duration.
- Explicit FFmpeg path takes precedence over VHS_FORCE_FFMPEG_PATH.
- Invalid dimensions, unavailable executable and incompatible save options fail clearly.
- Cancellation kills the subprocess and removes its incomplete source file.
- NVENC command construction selects the requested encoder, CQ, preset and HEVC tag.

Still required on the target installation: restart ComfyUI, verify node discovery,
run a small workflow with h264_nvenc and Save Video codec=auto, then check playback.
