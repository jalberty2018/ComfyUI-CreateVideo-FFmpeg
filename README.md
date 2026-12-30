# Create Video (External FFmpeg / NVENC)

Independent ComfyUI custom node. ID: `CreateVideoExternalFFmpegNVENC`.
The built-in Create Video node is not modified or replaced.

## RTX upscale, interpolation and NVENC

Connect the source RGB IMAGE batch to **Create Video (RTX Upscale + Interpolation / NVENC)** under
**video/External FFmpeg**. Connect its video output to Save Video with codec set to auto.
Use the original clip's FPS. For example, 1080 frames at 24 FPS with a frame multiplier of 2
produce 2159 frames at 48 FPS. Set the multiplier to 1 for upscale-only encoding.

The node uses the RGB8 VFX path and encodes 8-bit sRGB. It pipes each output frame to FFmpeg.
The source IMAGE batch stays allocated, while intermediate frame storage is bounded independently
of clip length. Optional audio and preview use the same encoder pipeline as the original node.

Install the optional RTX dependency with ComfyUI's Python interpreter if needed:

```bash
python -m pip install "nvidia-vfx>=0.2"
```

The node requires CUDA, a GPU supported by the selected VFX effects, and FFmpeg with the selected
video encoder. Both RTX nodes offer the original encoder menu. For these 8-bit outputs, auto selects
h264_nvenc when NVENC_ENABLED_HOST is present and libx264 otherwise. Select libx264 or libx265
for CPU encoding. Upscaling and frame interpolation still run on the NVIDIA GPU. The separate ComfyUI Nvidia VFX Nodes extension is optional.

For the encrypted download workflow, select **Create & Download Video (RTX Upscale + Interpolation / NVENC, Encrypt)**.
Connect the source RGB images and optional audio, enter the source FPS, then select the resolution scale and frame
multiplier. The node streams the processed frames into the encrypted variant's FFmpeg pipeline and provides its
usual full-resolution download, optional preview, report and encrypted ID. The existing 1 GiB limit applies
to each encoded in-memory output. Install both the RTX dependency above and the Encrypt dependencies below.

## Install

Copy this complete folder to the actual ComfyUI server's `custom_nodes` directory
and restart ComfyUI. Requires a recent ComfyUI providing
`comfy_api.latest.InputImpl.VideoFromFile`; torch/numpy are supplied by ComfyUI.
The original nodes need no additional Python packages. Encrypt variants require
`cryptography>=42` and `av>=17` (PyAV): install `requirements.txt` with
ComfyUI's Python interpreter.
FFmpeg is a separate prerequisite.

On RunPod, set `VHS_FORCE_FFMPEG_PATH=/usr/bin/ffmpeg` in the ComfyUI process
environment, or enter `/usr/bin/ffmpeg` in the node's `ffmpeg_path` field.
Resolution priority: node field, environment variable, then `ffmpeg` on PATH.
VideoHelperSuite does not need to be installed.

## Encrypt variants

Two additional nodes keep media encrypted on the ComfyUI server SSD:

| Node ID | Display name |
| --- | --- |
| `CreateSaveVideoExternalFFmpegEncrypt` | Create & Download Video (External FFmpeg / NVENC, Encrypt) |
| `PreviewVideoExternalFFmpegEncrypt` | Preview Video (No Save, Encrypt) |

Install the requirements, restart ComfyUI and refresh the browser. These nodes
are independent of ImageRefPack; that extension is not required.

### Create & Download Video (External FFmpeg / NVENC, Encrypt)

Node ID: `CreateSaveVideoExternalFFmpegEncrypt`.
This node encodes the full video, optionally shows a separate scaled preview,
and provides a manual or automatic download. No separate Save Video node is needed.

1. Connect the image batch to `images` and, if needed, an `AUDIO` output to `audio`.
2. Set `fps`, `encoder`, `quality` and the desired encoding options.
3. Set `filename_prefix` and choose `mp4` or `mkv` in `format`.
4. Enable `preview` to show the video inside the node. Set `preview_percent`
   to control the preview resolution independently of the download.
5. Set `auto_download` and run the workflow. When it is off, click
   **Download video** to receive the full video manually.

| Setting | Effect |
| --- | --- |
| `fps` | Frame rate; duration is image count divided by FPS. No frame interpolation. |
| `encoder`, `quality` | Encoding of the full video. Lower quality values mean higher quality and usually larger files. |
| `nvenc_preset`, `ffmpeg_path` | NVIDIA encoding preset and optional server FFmpeg executable path. |
| `filename_prefix` | Download filename prefix, followed by a random suffix and extension. Slashes are replaced with underscores; this does not create an output folder. |
| `format` | MP4 or MKV container for the full video, preserving the encoded video/audio streams. |
| `auto_download` | On by default: starts the full-video download automatically. Off: waits for a manual click. |
| `preview` | Generates a separate preview inside the node; off by default. Does not disable the full-video download. |
| `preview_percent` | Preview width and height as a percentage of the original, default 50. Does not reduce download resolution or quality. |
| `bit_depth`, `color_space` | Bit depth and input color space used for the full video. HDR previews are tone-mapped to SDR. |
| `disable_metadata` | Omits embedded workflow/prompt metadata when enabled. ComfyUI's global metadata-disable setting is also respected. |
| `mastering_display`, `content_light` | Optional HDR10 metadata for supported encoding settings; see the HDR instructions below. |

Optional audio is included in the full download and preview. It is encoded as
AAC at 192 kbps, padded with silence if too short, or trimmed to the video duration.

The preview scales with the available node width and height. It has no download
link or download menu. The separate download button/link always refers to the
**full-resolution video**, including audio when supplied. Browser download
permissions may affect automatic downloads; the manual link remains available.

There are exactly two output sockets:

| Output | Meaning |
| --- | --- |
| `report` | Text describing the encoding, full-video dimensions, FPS, duration and preview dimensions when enabled. |
| `encrypted_id` | Opaque session ID of the full-video delivery. It is not a file path or a decryption key, and expires after receipt/cleanup. It can remain unconnected. |

There are no `video` or `preview_video` output sockets. Preview and download
are handled inside the node. The separate **Preview Video (No Save, Encrypt)**
node remains registered for compatible encrypted VIDEO inputs, but is not
needed or connected after this combined node.

### Updating existing workflows

The former **Create Video (External FFmpeg / NVENC, Encrypt)** and
**Save Video (Preview Switch, Encrypt)** nodes have been removed from the nodelist.
Replace that pair with the combined node, reconnect `images`/`audio`, and copy
its encoding and download settings. Use `preview` instead of `hide_preview`;
there is no separate `codec` selector because `encoder` controls the encoding.

After updating, install the requirements in ComfyUI's Python environment,
restart ComfyUI and refresh the browser with **Ctrl+F5**. Re-add the combined
node if an older workflow still displays its removed VIDEO output sockets.

### Encrypted storage and delivery

Frames reach FFmpeg through stdin. Audio and already encoded video are supplied
by a short-lived HTTP server bound exclusively to `127.0.0.1`, using an unguessable
URL and RAM-only byte-range responses. This server has no request logs and uses
no temporary files. FFmpeg stdout and bounded stderr are drained concurrently
in RAM; proxy environment variables and `FFREPORT` are removed for these media
subprocesses. Only AES-256-GCM ciphertext is written under the configured temp
directory's `ls-video-encrypted/<session>/`. Every artifact has its own random
key and nonce; keys exist only in process RAM.

The combined node supports **MP4 and MKV without re-encoding**, preserving the encoded video/audio
streams and optional workflow metadata. MP4 is fragmented to support pipe output;
it does not use a disk-based `faststart` pass. Create and preview encoding disable
B-frames to avoid a first-fragment audio/video timestamp offset. This can change
compression efficiency/file size compared with the original nodes. Encoder,
quality, 8/10-bit, color space and explicit HDR10 settings remain available. HDR
scaled previews use the original SDR tone-mapping filters. Playback still depends
on the browser's support for the selected codec/container; the download link is
available regardless. MKV is generally a download format rather than a browser
preview format.

`auto_download` defaults to **on** for the combined node. The browser receives a complete
Blob before acknowledging removal of its encrypted delivery file and key. This
confirms browser receipt, not that the user saved the file locally. Its download
link remains usable until rerun, node removal or page reload. With auto-download off, transfer starts when the user clicks Download video.
Unreceived delivery files expire after one hour (cleanup checks every minute).
Downloads/previews use `Cache-Control: no-store`; downloaded files on the user's
computer are ordinary, unencrypted videos. The string output is an **encrypted_id**,
not an output filesystem path.

The combined node releases its internal full-video and preview sources after
creating independent encrypted browser deliveries. Only those pending deliveries
need to remain on disk until receipt or expiry. After a crash/restart, regenerate:
there is intentionally no key recovery. A crash may leave unreadable `.enc` files
behind. These Encrypt nodes execute again on each queued run to avoid reusing
expired browser delivery IDs; upstream generation can still be cached.

Download metadata is muxed with PyAV into a seekable RAM buffer. This allows
large embedded workflows to be written with valid MP4 headers without plaintext
temporary files. Regenerate any damaged downloads produced by older versions.

**Memory boundary:** this implementation buffers each encoded video in RAM while
encoding, encrypting, decrypting or delivering it. The limit is 1 GiB per encoded
artifact and 1 GiB for raw audio; peak RAM can be several times that size, in
addition to input tensors. There is deliberately no plaintext disk fallback.
Use shorter/lower-resolution clips if RAM is insufficient. The browser also needs
RAM for the complete downloaded video.

The SSD guarantee covers this Encrypt chain's own media handling. Other nodes processing the same input images or audio can still write plaintext. As with encrypted image
nodes, the host must not spool RAM to swap/core dumps. Protect the ComfyUI service
and connection as usual; encryption at rest does not protect a compromised live
process. No RunPod/GPU deployment is performed by installing these local files.

## Workflow

The `report` output lists resolution (width × height in pixels), FPS and duration
in seconds on separate lines for `video` and `preview_video`. Duration is frame
count divided by the encoded frame rate, shown to three decimal places. When
preview is off, its line reads `preview_video: disabled`.

Set **disable_metadata = true** on Create Video to prevent workflow/prompt
metadata supplied by downstream Save Video nodes from being passed to FFmpeg.
This applies to both `video` and `preview_video` when saved directly, including
with the built-in Save Video and Save Video (Preview Switch). It avoids
`Argument list too long` errors caused by large workflow metadata. The saved
file will not include that workflow/prompt; video/audio and color tags remain
unchanged. Default is false to preserve existing workflows. Nodes that decode
or recreate the VIDEO object may not retain this setting.

`IMAGE -> Create Video (External FFmpeg / NVENC) -> Save Video`

Optional AUDIO input: one mono or stereo batch. Audio is encoded as AAC,
padded with silence if shorter than the video and trimmed if longer.

Enable **preview** to show a separate temporary video player below this node.
Set **preview_percent** (1–100, default 50) to scale both width and height:
50% turns a 1920×1080 video into a 960×540 preview. Dimensions round down to
even pixels, with a minimum of 2. The `video` output and Save Video always
retain the original full resolution. Preview is off by default, including for
existing workflows, and no preview file is generated while off.

The third output, **preview_video** (VIDEO), provides the scaled preview for
connecting to other video nodes or Save Video. It is empty (`None`) when preview
is off; enable preview before using this output downstream. The existing
`video` and `report` outputs keep their positions. After updating, restart
ComfyUI and refresh the browser; recreate the node if the new socket is missing.

The preview uses a separate H.264 8-bit encode with libx264 and preserves audio,
frame rate and duration. This requires libx264 even when the main encoder uses
NVENC and adds encoding time. HLG and PQ previews are explicitly converted to
linear floating-point RGB, tone-mapped with Mobius, then encoded as limited-range
SDR BT.709 with BT.709 primaries/transfer/matrix tags. Only the preview is
converted; the full-resolution HDR video is unchanged. FFmpeg must include
`zscale` (libzimg), `tonemap` and `sidedata` for HDR previews; filter failures are
reported rather than producing an incorrectly colored preview. Tone mapping uses
100-nit SDR reference white and FFmpeg's peak detection/fallback when no reliable
source metadata exists. This is a viewing preview, not a calibrated SDR grade.
The VIDEO API classifies this preview as `sRGB` (its SDR category); the actual
encoded transfer tag is BT.709. Preview files use ComfyUI's normal temp cleanup.
Restart ComfyUI and refresh the browser after installing this update.

The `report` STRING output shows the encoder actually used, for example
`Encoder used: h264_nvenc` or `Encoder used: libx264`, including when `auto`
is selected. Connect it to a text display node for debugging.

On Save Video select **format mp4 (or auto)** and **codec auto**. MKV is also
supported. The node's VIDEO object overrides saving to use external FFmpeg
stream-copy, preserving encoded video/audio and adding workflow metadata.
No second video encoding occurs. Re-encoding options on Save Video are rejected;
set quality on this node instead. WebM is not supported by this implementation.

Encoders: `auto` (default), `h264_nvenc`, `hevc_nvenc`, `av1_nvenc`, `libx264` (CPU), `libx265` (CPU HEVC).
`auto` selects `h264_nvenc` for 8-bit or `hevc_nvenc` for 10-bit when
`NVENC_ENABLED_HOST` is present (regardless of its value), otherwise `libx264`.
Explicit encoder selections override this automatic choice.
NVENC requires a compatible NVIDIA GPU, driver, FFmpeg build and container GPU
video-driver access. AV1 encoding requires a GPU supporting AV1 NVENC.
No silent CPU fallback occurs. Lower quality numbers mean higher quality and
larger files (NVENC CQ / x264/x265 CRF). NVENC presets run from p1 to p7; CPU uses medium.

Native Create Video color inputs are supported:

- `bit_depth`: `auto`, `8`, `10`. Auto selects 8-bit for sRGB, 10-bit for HDR/HDR PQ.
- `color_space`: `sRGB`, `HDR` (BT.2020/HLG), `HDR PQ` (BT.2020/PQ).

These describe the **input** RGB values, just as in native Create Video. Selecting
HDR does not transform sRGB images into HDR. Supply images already encoded with
the selected transfer function and primaries. Values are clamped to [0, 1].
The node converts RGB to limited-range YUV 4:2:0 with the appropriate BT.709 or
BT.2020 matrix and writes primaries/transfer/matrix tags. 10-bit uses a 16-bit RGB
pipe to avoid intermediate 8-bit quantization. Width/height must be even; no alpha.
Explicit 8-bit HDR is allowed like the native node, but 10-bit is recommended.
Optional HDR10 static metadata is supported with **encoder=libx265**,
**color_space=HDR PQ**, and **bit_depth=auto/10**. This produces 10-bit HEVC
YUV 4:2:0 with BT.2020 primaries and SMPTE ST 2084 (PQ).

- `mastering_display`: `G(x,y)B(x,y)R(x,y)WP(x,y)L(max,min)` using integer
  chromaticities in units of 0.00002 and luminance in units of 0.0001 nit.
- `content_light`: `MaxCLL,MaxFALL` in integer nits, both positive, with
  MaxFALL no greater than MaxCLL.

Both fields default to blank. Fill them only with reliable mastering information
or measurements of the actual content. No mastering display, MaxCLL or MaxFALL
is guessed from the selected color space. The mastering display's primaries can
differ from the BT.2020 encoding primaries. Invalid values and incompatible
encoder/color/depth combinations are rejected before encoding. Static metadata
is written as HEVC SEI using [x265's metadata options](https://x265.readthedocs.io/en/stable/cli.html#cmdoption-master-display).
NVENC and libx264 do not support these optional fields in this node; select
libx265 explicitly when using them (`auto` selection is unchanged).
`disable_metadata` controls workflow/prompt data only, not HDR10 signaling.
The SDR preview removes HDR mastering/content-light side data.
Save Video stream-copy preserves the encoded bit depth and color tags.
Existing workflows default to 8-bit sRGB when these new optional inputs are absent.

The native advanced `codec` control is covered here by the existing `encoder`
selector. Native `codec=none` (deferred encoding) is not applicable: this node
always encodes with external FFmpeg when executed.

### Ubuntu 24.04 support

Ubuntu Noble ships FFmpeg 6.1.1 (package revision varies with updates).
The required RGB formats, scale matrices and HLG/PQ color tags are supported.

| Encoder | 8-bit | 10-bit | Requirements |
| --- | --- | --- | --- |
| `libx265` | Yes | Yes, with a 10-bit-capable build | CPU HEVC; optional HDR10 static metadata |
| `libx264` | Yes | Yes, with a 10-bit-capable build | CPU; 10-bit H.264 player support varies |
| `h264_nvenc` | Yes | No in the targeted FFmpeg 6.1 path | NVIDIA GPU/driver |
| `hevc_nvenc` | Yes | Yes | GPU supporting HEVC Main 10 |
| `av1_nvenc` | Yes | Yes | GPU supporting AV1 NVENC |

The node checks the actual executable's advertised encoder pixel formats before
encoding. GPU/driver availability is checked by FFmpeg when the encoder starts;
an advertised encoder alone does not establish that the GPU supports it.
10-bit H.264 NVENC is rejected explicitly instead of silently reducing precision.
For HDR on NVIDIA, use `encoder=hevc_nvenc`, `bit_depth=auto`, and the color space
matching your input. Keep Save Video codec on `auto`.

Check your server build with:

```bash
ffmpeg -version
ffmpeg -hide_banner -h encoder=libx264
ffmpeg -hide_banner -h encoder=hevc_nvenc
ffmpeg -hide_banner -h encoder=av1_nvenc
ffprobe -v error -select_streams v:0 -show_entries stream=codec_name,pix_fmt,color_range,color_space,color_transfer,color_primaries -of json output.mp4
```

References: [native Create Video](https://github.com/Comfy-Org/ComfyUI/blob/master/comfy_extras/nodes_video.py),
[native RGB conversion](https://github.com/Comfy-Org/ComfyUI/blob/master/comfy_api/latest/_input_impl/video_types.py),
[Ubuntu package](https://packages.ubuntu.com/noble/ffmpeg),
[FFmpeg 6.1 NVENC implementation](https://github.com/FFmpeg/FFmpeg/blob/n6.1.1/libavcodec/nvenc.c),
[FFmpeg scale filter](https://ffmpeg.org/ffmpeg-filters.html#scale).

Frames are streamed individually; the entire image batch is not copied to CPU.
Encoding occurs when Create Video executes, rather than being deferred to Save Video.

Encoding and direct Save Video saving use the external FFmpeg executable, not
PyAV. The native VIDEO wrapper inherits ComfyUI decoding/editing operations:
downstream extraction, trim or crop nodes may use PyAV or return native VIDEO
objects. The external-only saving guarantee applies to the direct connection
shown above. ComfyUI itself still requires its normal PyAV installation.

Encoded source files remain in ComfyUI's temp directory for cached VIDEO outputs;
they are not removed immediately after saving because the output may be reused.
Manage these with normal ComfyUI temp-directory cleanup when no workflow uses them.

## Preview Video (No Save)

Connect a VIDEO to **Preview Video (No Save)** to display it without saving to
the output directory. Connect Create Video's `preview_video` for the scaled
version (enable `preview` there), or `video` for full resolution. An empty
preview input clears the player. The node passes the original VIDEO through.

Browser playback uses a temporary MP4 in ComfyUI's temp directory, removed by
normal temp cleanup. No workflow/prompt metadata is added. External FFmpeg
videos are stream-copied; other VIDEO implementations use their normal MP4
save method. Browser codec support still applies; H.264 8-bit is the most
compatible choice. Restart ComfyUI and refresh the browser after updating.

## Save Video (Preview Switch)

Use `VIDEO -> Save Video (Preview Switch)` to save a video with optional display.
**hide_preview ON** (default) saves the file and shows a **Download video** button
in the preview area without loading a video player;
**OFF** saves and displays the saved video. Running with ON also clears a preview
from a previous execution. This switch only affects this node's preview.

**auto_download OFF** (default) leaves downloading manual. Set **auto_download ON**
to automatically download the saved video through your browser when the node
returns its result. This works with `hide_preview` both ON and OFF. The file is
also saved in ComfyUI's output directory as usual. Your browser may request
permission for multiple automatic downloads. Existing workflows without this
optional input default to OFF.

Saved videos are always reported as standard `video` outputs for ComfyUI's
**Media Assets > Generated**, independently of `hide_preview`. Restart ComfyUI,
refresh the browser and run the save node again after updating. Historical
executions from older versions are not rewritten.
Video players fill the available preview area when the node is resized,
preserving the video's aspect ratio. This applies to all three video nodes.
New results preserve the node's current size, including when switching between
the player and download button. Nodes only grow if the content needs more room;
you can still manually shrink them.

Like Save Video, the node supports `filename_prefix`, automatic numbering,
`format`, `codec`, and embedded workflow metadata (unless disabled in ComfyUI).
It outputs the unchanged `video` and `saved_path`. Use `format=auto/mp4` and
`codec=auto` for the external FFmpeg node to preserve its encoded full-resolution
video without re-encoding. No reduced preview copy is generated by this save node.

## Server smoke test

Run inside the same environment/container as ComfyUI:

```bash
/usr/bin/ffmpeg -f lavfi -i color=size=1280x720:rate=30 -t 1 -c:v h264_nvenc -f null -
```

Then run a small image batch through the node into Save Video. Check frame count,
fps, audio and output playback. On a CPU-only machine choose `libx264`.
