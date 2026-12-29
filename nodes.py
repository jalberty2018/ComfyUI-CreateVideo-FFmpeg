"""External FFmpeg encoding with a native ComfyUI VIDEO output."""
import json
import math
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
from fractions import Fraction
from contextlib import ExitStack, closing

import torch
import folder_paths
import comfy.model_management
import comfy.utils
from comfy_api.latest import InputImpl


ENCODERS = ("auto", "h264_nvenc", "hevc_nvenc", "av1_nvenc", "libx264", "libx265")
COLOR_SPACES = {
    "sRGB": ("bt709", "bt709", "iec61966-2-1"),
    "HDR": ("bt2020", "bt2020", "arib-std-b67"),
    "HDR PQ": ("bt2020", "bt2020", "smpte2084"),
}


def encoding_settings(encoder, bit_depth, color_space):
    if color_space not in COLOR_SPACES:
        raise ValueError("color_space must be sRGB, HDR or HDR PQ")
    if bit_depth not in ("auto", 8, 10, "8", "10"):
        raise ValueError("bit_depth must be auto, 8 or 10")
    depth = (8 if color_space == "sRGB" else 10) if bit_depth == "auto" else int(bit_depth)
    if encoder not in ENCODERS:
        raise ValueError("Unsupported encoder")
    if encoder == "auto":
        encoder = ("hevc_nvenc" if depth == 10 else "h264_nvenc") if "NVENC_ENABLED_HOST" in os.environ else "libx264"
    if encoder == "h264_nvenc" and depth == 10:
        raise ValueError("10-bit H.264 NVENC is not supported by Ubuntu 24.04 FFmpeg 6.1. Use hevc_nvenc, av1_nvenc or libx264.")
    pixel_format = ("p010le" if encoder.endswith("_nvenc") else "yuv420p10le") if depth == 10 else "yuv420p"
    matrix, primaries, transfer = COLOR_SPACES[color_space]
    colorspace = "bt709" if color_space == "sRGB" else "bt2020nc"
    # Tag filter frames too: encoder initialization may inherit their properties.
    filters = (f"scale=in_range=full:out_range=limited:out_color_matrix={matrix},"
               f"format={pixel_format},setparams=range=limited:color_primaries={primaries}:"
               f"color_trc={transfer}:colorspace={colorspace}")
    color_args = ["-vf", filters,
                  "-pix_fmt", pixel_format, "-color_range", "tv",
                  "-colorspace", colorspace,
                  "-color_primaries", primaries, "-color_trc", transfer]
    return encoder, depth, color_args


def hdr10_args(encoder, depth, color_space, mastering_display="", content_light=""):
    """Only emit explicitly supplied static metadata, never guessed defaults."""
    mastering_display, content_light = mastering_display.strip(), content_light.strip()
    if mastering_display or content_light:
        if encoder != "libx265" or depth != 10 or color_space != "HDR PQ":
            raise ValueError("HDR10 metadata requires encoder=libx265, bit_depth=10 (or auto), color_space=HDR PQ.")
    params = []
    if mastering_display:
        match = re.fullmatch(r"G\((\d+),(\d+)\)B\((\d+),(\d+)\)R\((\d+),(\d+)\)WP\((\d+),(\d+)\)L\((\d+),(\d+)\)", mastering_display)
        if not match:
            raise ValueError("mastering_display must use G(x,y)B(x,y)R(x,y)WP(x,y)L(max,min) integer units.")
        values = list(map(int, match.groups()))
        if (any(v > 50000 for v in values[:8]) or
                any(values[i] + values[i + 1] > 50000 or values[i + 1] == 0 for i in range(0, 8, 2)) or
                not 0 <= values[9] < values[8] <= 100000000):
            raise ValueError("Invalid mastering-display chromaticities or luminance (maximum 10000 nits).")
        params.append("master-display=" + mastering_display)
    if content_light:
        match = re.fullmatch(r"(\d+),(\d+)", content_light)
        if not match or not 0 < int(match[2]) <= int(match[1]) <= 65535:
            raise ValueError("content_light must be MaxCLL,MaxFALL in integer nits, with 0 < MaxFALL <= MaxCLL <= 65535. Leave blank if unknown.")
        params += ["max-cll=" + content_light, "cll=1"]
    elif encoder == "libx265":
        params.append("cll=0")
    return ["-x265-params", ":".join(params)] if params else []


def preview_color_args(width, height, color_space):
    if color_space == "sRGB":
        return ["-vf", f"scale={width}:{height}"]
    transfer = COLOR_SPACES[color_space][2]
    filters = (
        f"zscale=w={width}:h={height}:pin=bt2020:tin={transfer}:min=bt2020nc:rin=limited:t=linear:npl=100,"
        "format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=mobius:desat=2,"
        "zscale=t=bt709:m=bt709:r=limited,format=yuv420p,"
        "sidedata=mode=delete:type=MASTERING_DISPLAY_METADATA,"
        "sidedata=mode=delete:type=CONTENT_LIGHT_LEVEL")
    return ["-vf", filters, "-color_range", "tv", "-colorspace", "bt709",
            "-color_primaries", "bt709", "-color_trc", "bt709"]


def check_pixel_format(ffmpeg, encoder, pixel_format):
    result = subprocess.run([ffmpeg, "-hide_banner", "-h", f"encoder={encoder}"],
                            stdin=subprocess.DEVNULL, capture_output=True)
    help_text = (result.stdout + result.stderr).decode("utf-8", "replace")
    supported = next((line.split(":", 1)[1].split() for line in help_text.splitlines()
                      if "Supported pixel formats:" in line), [])
    if result.returncode or pixel_format not in supported:
        raise RuntimeError(f"This FFmpeg build does not advertise {encoder} with {pixel_format}. "
                           "Install an FFmpeg build supporting this encoder/bit depth or select another encoder.")


def resolve_ffmpeg(value=""):
    candidate = value.strip() or os.environ.get("VHS_FORCE_FFMPEG_PATH") or "ffmpeg"
    resolved = shutil.which(candidate)
    if not resolved:
        raise RuntimeError(
            f"FFmpeg not found: {candidate!r}. Set ffmpeg_path or "
            "VHS_FORCE_FFMPEG_PATH to the executable inside the ComfyUI server/container."
        )
    return resolved


def run_ffmpeg(command):
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True)
    if result.returncode:
        raise RuntimeError("External FFmpeg failed:\n" + result.stderr.decode("utf-8", "replace")[-12000:])


def value_of(value):
    return getattr(value, "value", value)


class ExternalFFmpegVideo(InputImpl.VideoFromFile):
    """Use external stream-copy for Save Video; inherited decoding stays compatible."""

    def __init__(self, path, ffmpeg, width, height, count, fps, encoder, bit_depth=8, color_space="sRGB", disable_metadata=False):
        super().__init__(path)
        self.path = path
        self.ffmpeg = ffmpeg
        self.width, self.height = width, height
        self.count, self.fps, self.encoder = count, fps, encoder
        self.bit_depth, self.color_space = bit_depth, color_space
        self.disable_metadata = disable_metadata

    def get_dimensions(self):
        return self.width, self.height

    def get_frame_count(self):
        return self.count

    def get_frame_rate(self):
        return self.fps

    def get_duration(self):
        return float(self.count / self.fps)

    def get_bit_depth(self):
        return self.bit_depth

    def get_color_space(self):
        return self.color_space

    def get_container_format(self):
        return "mp4"

    def save_to(self, path, format="auto", codec="auto", metadata=None,
                bit_depth=None, crf=None, color_space=None, preset=None):
        container, codec = value_of(format), value_of(codec)
        source_codec = {"h264_nvenc": "h264", "libx264": "h264",
                        "hevc_nvenc": "hevc", "libx265": "hevc", "av1_nvenc": "av1"}[self.encoder]
        if codec not in (None, "auto", source_codec):
            raise ValueError("Set Save Video codec to auto; select the encoder on Create Video (External FFmpeg / NVENC).")
        if crf is not None or bit_depth not in (None, self.bit_depth) or color_space not in (None, "auto", self.color_space):
            raise ValueError("This VIDEO is already encoded. Set quality on Create Video; disable re-encoding in Save Video.")
        is_file = isinstance(path, (str, os.PathLike))
        if container in (None, "auto"):
            container = Path(path).suffix.lower().lstrip(".") if is_file else "mp4"
            container = container or "mp4"
        if container not in ("mp4", "mkv"):
            raise ValueError("External FFmpeg VIDEO supports Save Video format mp4 or mkv. Use mp4/auto, not webm.")
        if is_file and os.path.abspath(path) == os.path.abspath(self.path):
            raise ValueError("The output must differ from the temporary source video.")
        # Always stage output so failed FFmpeg never leaves a partial destination.
        directory = os.path.dirname(os.path.abspath(path)) if is_file else folder_paths.get_temp_directory()
        os.makedirs(directory, exist_ok=True)
        fd, staged = tempfile.mkstemp(suffix="." + container, prefix="ffmpeg-save-", dir=directory)
        os.close(fd)
        try:
            command = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                       "-i", self.path, "-map", "0:v:0", "-map", "0:a?", "-c", "copy"]
            for key, value in ({} if self.disable_metadata else (metadata or {})).items():
                command += ["-metadata", f"{key}={value if isinstance(value, str) else json.dumps(value)}"]
            if container == "mp4":
                command += ["-movflags", "+faststart+use_metadata_tags"]
            command += ["-f", "matroska" if container == "mkv" else "mp4", staged]
            run_ffmpeg(command)
            if is_file:
                os.replace(staged, path)
            else:
                with open(staged, "rb") as source:
                    shutil.copyfileobj(source, path)
        finally:
            if os.path.exists(staged):
                os.unlink(staged)


class CreateVideoExternalFFmpeg:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "images": ("IMAGE", {"tooltip": "RGB image batch to encode as video. Width and height must be even. Input must already be in the selected color space; no alpha."}),
                "fps": ("FLOAT", {"default": 30.0, "min": 1.0, "max": 240.0, "step": 0.01,
                    "tooltip": "Frames per second. Video duration is the number of input images divided by fps. Does not generate or interpolate frames."}),
                "encoder": (list(ENCODERS), {"default": "auto",
                    "tooltip": "auto: uses h264_nvenc for 8-bit or hevc_nvenc for 10-bit when NVENC_ENABLED_HOST is present, otherwise libx264. AV1 requires a compatible NVIDIA GPU. H.264 NVENC is limited to 8-bit for Ubuntu 24.04 FFmpeg 6.1. Failed GPU encoding does not fall back to CPU."}),
                "quality": ("INT", {"default": 20, "min": 1, "max": 51,
                    "tooltip": "Encoding quality from 1 to 51: lower values give higher quality and usually larger files. Uses CQ for NVENC and CRF for libx264/libx265. Default: 20. Set quality here; Save Video preserves the encoded stream."}),
                "nvenc_preset": (["p1", "p2", "p3", "p4", "p5", "p6", "p7"], {"default": "p4",
                    "tooltip": "NVIDIA encoding speed/quality tradeoff: p1 is fastest, p7 is slowest with better compression efficiency. p4 is the default balance. Applies only to NVENC; CPU encoders always use medium."}),
                "ffmpeg_path": ("STRING", {"default": "",
                    "tooltip": "FFmpeg executable on the ComfyUI server/container. Leave empty to use VHS_FORCE_FFMPEG_PATH, then ffmpeg on PATH. Example: /usr/bin/ffmpeg. NVENC requires an FFmpeg build with the selected encoder and access to a compatible NVIDIA GPU/driver."}),
            },
            "optional": {
                "audio": ("AUDIO", {"tooltip": "Optional audio: one mono or stereo waveform batch. Encoded as AAC at 192 kbps. Short audio is padded with silence; long audio is trimmed to the video duration."}),
                "bit_depth": (["auto", 8, 10], {"default": "auto", "tooltip": "Auto uses 8-bit for sRGB and 10-bit for HDR. Explicit bit depth is independent of color space."}),
                "color_space": (["sRGB", "HDR", "HDR PQ"], {"default": "sRGB", "tooltip": "Color space of the input images: sRGB, BT.2020/HLG (HDR), or BT.2020/PQ (HDR PQ). Does not convert SDR into HDR."}),
                "preview": ("BOOLEAN", {"default": False, "tooltip": "Generate a separate scaled video preview inside this node. HDR previews are tone-mapped to SDR BT.709 (requires zscale and tonemap). The video output always keeps full resolution."}),
                "preview_percent": ("INT", {"default": 50, "min": 1, "max": 100, "step": 1, "tooltip": "Preview width and height as a percentage of the original; 50 halves both dimensions. Rounded down to even pixels, minimum 2."}),
                "disable_metadata": ("BOOLEAN", {"default": False, "tooltip": "ON: ignore workflow/prompt metadata supplied by Save Video for both video outputs. Prevents oversized metadata command-line errors. OFF: include metadata as usual."}),
                "mastering_display": ("STRING", {"default": "", "tooltip": "Optional verified HDR10 mastering data; libx265 + 10-bit HDR PQ only. G(x,y)B(x,y)R(x,y)WP(x,y)L(max,min), chromaticities in 0.00002 and luminance in 0.0001 nit units. Leave blank if unknown."}),
                "content_light": ("STRING", {"default": "", "tooltip": "Optional measured MaxCLL,MaxFALL in integer nits (e.g. 1000,400). libx265 + 10-bit HDR PQ only. Leave blank if unknown; no values are inferred."}),
            },
        }

    RETURN_TYPES = ("VIDEO", "STRING", "VIDEO")
    RETURN_NAMES = ("video", "report", "preview_video")
    FUNCTION = "create_video"
    OUTPUT_NODE = True
    CATEGORY = "video/External FFmpeg"
    DESCRIPTION = "Encode 8/10-bit sRGB, HDR (HLG) or HDR PQ with external FFmpeg/NVENC. Connect to Save Video with codec auto."

    def create_video(self, images, fps, encoder, quality, nvenc_preset, ffmpeg_path="", audio=None,
                     bit_depth="auto", color_space="sRGB", preview=False, preview_percent=50, disable_metadata=False,
                     mastering_display="", content_light=""):
        if images.ndim != 4 or images.shape[-1] != 3 or images.shape[0] < 1:
            raise ValueError("Expected a nonempty IMAGE batch [frames, height, width, 3] (RGB).")
        count, height, width, _ = images.shape
        if not math.isfinite(fps) or not 1 <= fps <= 240:
            raise ValueError("fps must be between 1 and 240")
        return self._encode(images, count, height, width, fps, encoder, quality, nvenc_preset, ffmpeg_path,
                            audio, bit_depth, color_space, preview, preview_percent, disable_metadata,
                            mastering_display, content_light)

    def _encode(self, frames, count, height, width, fps, encoder, quality, nvenc_preset, ffmpeg_path="",
                audio=None, bit_depth="auto", color_space="sRGB", preview=False, preview_percent=50,
                disable_metadata=False, mastering_display="", content_light=""):
        if not math.isfinite(preview_percent) or not 1 <= preview_percent <= 100:
            raise ValueError("preview_percent must be between 1 and 100")
        encoder, bit_depth, color_args = encoding_settings(encoder, bit_depth, color_space)
        metadata_args = hdr10_args(encoder, bit_depth, color_space, mastering_display, content_light)
        if not 1 <= quality <= 51 or nvenc_preset not in {f"p{i}" for i in range(1, 8)}:
            raise ValueError("Invalid quality or NVENC preset")
        if width < 2 or height < 2 or width % 2 or height % 2:
            raise ValueError("Video width and height must be positive even numbers for YUV 4:2:0. Resize images first.")
        ffmpeg = resolve_ffmpeg(ffmpeg_path)
        check_pixel_format(ffmpeg, encoder, color_args[color_args.index("-pix_fmt") + 1])
        rate = Fraction(str(fps)).limit_denominator(100000)
        temp_root = folder_paths.get_temp_directory()
        os.makedirs(temp_root, exist_ok=True)
        fd, output = tempfile.mkstemp(prefix="external-ffmpeg-", suffix=".mp4", dir=temp_root)
        os.close(fd)
        preview_path = None
        try:
            with tempfile.TemporaryDirectory(prefix="ffmpeg-input-", dir=temp_root) as scratch:
                command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                    "-f", "rawvideo", "-pixel_format", "rgb48le" if bit_depth == 10 else "rgb24", "-video_size", f"{width}x{height}",
                    "-framerate", f"{rate.numerator}/{rate.denominator}", "-i", "pipe:0"]
                if audio is not None:
                    waveform = audio["waveform"]
                    sample_rate = int(audio["sample_rate"])
                    if waveform.ndim != 3 or waveform.shape[0] != 1 or waveform.shape[1] not in (1, 2) or waveform.shape[2] < 1 or sample_rate <= 0:
                        raise ValueError("Audio must contain one nonempty mono/stereo waveform [1, channels, samples] and a positive sample_rate.")
                    audio_path = os.path.join(scratch, "audio.f32le")
                    samples = waveform[0].detach().to(device="cpu", dtype=torch.float32).transpose(0, 1).contiguous().numpy()
                    samples.astype("<f4", copy=False).tofile(audio_path)
                    command += ["-f", "f32le", "-ar", str(sample_rate), "-ac", str(waveform.shape[1]), "-i", audio_path]
                command += ["-map", "0:v:0"]
                if audio is not None:
                    command += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "192k", "-af", "apad",
                                "-t", str(float(count / rate))]
                command += ["-c:v", encoder]
                if encoder.endswith("_nvenc"):
                    command += ["-preset", nvenc_preset, "-rc", "vbr", "-cq", str(quality), "-b:v", "0"]
                else:
                    command += ["-preset", "medium", "-crf", str(quality)]
                command += color_args + metadata_args
                if encoder in ("hevc_nvenc", "libx265"):
                    command += ["-tag:v", "hvc1"]
                command += ["-movflags", "+faststart", output]
                # File-backed stderr avoids a full pipe deadlocking the encoder.
                with tempfile.TemporaryFile() as stderr:
                    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=stderr)
                    progress = comfy.utils.ProgressBar(count)
                    try:
                        try:
                            for frame in frames:
                                comfy.model_management.throw_exception_if_processing_interrupted()
                                if bit_depth == 10:
                                    # Convert to float32 before scaling (float16 overflows at 65535).
                                    pixels = frame.detach().to(device="cpu", dtype=torch.float32).clamp(0, 1).mul(65535).round().contiguous().numpy().astype("<u2")
                                else:
                                    pixels = frame.detach().clamp(0, 1).mul(255).round().to(device="cpu", dtype=torch.uint8).contiguous().numpy()
                                process.stdin.write(pixels.tobytes())
                                progress.update(1)
                            process.stdin.close()
                        except BrokenPipeError:
                            pass
                        returncode = process.wait()
                        if returncode:
                            stderr.seek(0)
                            details = stderr.read().decode("utf-8", "replace")[-12000:]
                            raise RuntimeError(f"FFmpeg encoding with {encoder} failed. Check encoder support, GPU and container driver access.\n{details}")
                    finally:
                        if process.poll() is None:
                            process.kill()
                            process.wait()
                        if not process.stdin.closed:
                            try:
                                process.stdin.close()
                            except BrokenPipeError:
                                pass
            previews = []
            preview_video = None
            report = f"Encoder used: {encoder}; bit depth: {bit_depth}; color space: {color_space}"
            if mastering_display.strip() or content_light.strip():
                report += "\nHDR10 static metadata: explicitly supplied"
            timing = f"fps: {float(rate):.6g}; duration: {float(count / rate):.3f} s"
            report += f"\nvideo: size: {width}x{height} px; {timing}"
            if preview:
                preview_width = max(2, int(width * preview_percent / 100) // 2 * 2)
                preview_height = max(2, int(height * preview_percent / 100) // 2 * 2)
                fd, preview_path = tempfile.mkstemp(prefix="external-ffmpeg-preview-", suffix=".mp4", dir=temp_root)
                os.close(fd)
                comfy.model_management.throw_exception_if_processing_interrupted()
                run_ffmpeg([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                            "-i", output, "-map", "0:v:0", "-map", "0:a?",
                            *preview_color_args(preview_width, preview_height, color_space),
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                            "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", preview_path])
                preview_video = ExternalFFmpegVideo(
                    preview_path, ffmpeg, preview_width, preview_height, count, rate, "libx264", 8, "sRGB", disable_metadata)
                previews.append({"filename": os.path.basename(preview_path), "subfolder": "", "type": "temp"})
                report += f"\npreview_video: size: {preview_width}x{preview_height} px ({preview_percent}%); {timing}"
                if color_space != "sRGB":
                    report += "; SDR BT.709 (tone-mapped)"
            else:
                report += "\npreview_video: disabled"
            if disable_metadata:
                report += "\nworkflow metadata: disabled"
            return {"ui": {"ffmpeg_preview": previews}, "result": (
                ExternalFFmpegVideo(output, ffmpeg, width, height, count, rate, encoder, bit_depth, color_space, disable_metadata), report, preview_video)}
        except BaseException:
            if preview_path and os.path.exists(preview_path):
                os.unlink(preview_path)
            if os.path.exists(output):
                os.unlink(output)
            raise


class CreateVideoRTXExternalFFmpeg(CreateVideoExternalFFmpeg):
    DESCRIPTION = "Upscale each RGB frame with RTX VFX, generate intermediate frames and stream directly to NVENC."
    FUNCTION = "create_rtx_video"

    @classmethod
    def INPUT_TYPES(cls):
        inputs = super().INPUT_TYPES()
        required = inputs["required"]
        required["fps"] = ("FLOAT", {"default": 30.0, "min": 1.0, "max": 240.0, "step": 0.01,
                                     "tooltip": "Source frame rate. Output FPS = source FPS × frame multiplier."})
        required["encoder"] = (["h264_nvenc", "hevc_nvenc", "av1_nvenc"],)
        required.update({
            "scale": ("FLOAT", {"default": 1.333, "min": 1.0, "max": 4.0, "step": 0.001}),
            "vsr_quality": (["ULTRA", "HIGH", "MEDIUM", "LOW"],),
            "strength": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 1.0, "step": 0.01}),
            "frame_multiplier": ("INT", {"default": 2, "min": 1, "max": 16}),
            "interpolation_mode": (["MEDIUM", "HIGH", "LOW"],),
            "automatic_shot_change_detection": ("BOOLEAN", {"default": True}),
        })
        # These effects use the SDK's RGB8 path.
        for name in ("bit_depth", "color_space", "mastering_display", "content_light"):
            del inputs["optional"][name]
        return inputs

    def create_rtx_video(self, images, fps, encoder, quality, nvenc_preset, scale, vsr_quality, strength,
                         frame_multiplier, interpolation_mode, automatic_shot_change_detection, **options):
        if images.ndim != 4 or images.shape[0] < 1 or images.shape[-1] != 3:
            raise ValueError("Expected a nonempty RGB IMAGE batch.")
        if not 1 <= fps <= 240 or not 1 <= scale <= 4 or not 1 <= frame_multiplier <= 16:
            raise ValueError("Invalid source FPS, resolution scale or frame multiplier.")
        if encoder not in ("h264_nvenc", "hevc_nvenc", "av1_nvenc"):
            raise ValueError("Select an NVENC video encoder.")
        try:
            import nvvfx
        except ImportError as exc:
            raise RuntimeError("Install nvidia-vfx>=0.2 in the ComfyUI Python environment to use RTX VFX.") from exc

        device = comfy.model_management.get_torch_device()
        if device.type != "cuda":
            raise RuntimeError("RTX VFX requires a CUDA device.")
        count, height, width, _ = images.shape
        width = max(8, round(int(width * scale) / 8) * 8)
        height = max(8, round(int(height * scale) / 8) * 8)
        frames = self._rtx_frames(nvvfx, images, device, width, height, vsr_quality, strength,
                                  frame_multiplier, interpolation_mode, automatic_shot_change_detection)
        with closing(frames):
            return self._encode(frames, (count - 1) * frame_multiplier + 1, height, width,
                                fps * frame_multiplier, encoder, quality, nvenc_preset, **options)

    @staticmethod
    def _rtx_frames(sdk, images, device, width, height, quality, strength, multiplier, mode, detect_cuts):
        index = device.index if device.index is not None else torch.cuda.current_device()
        with torch.cuda.device(device), ExitStack() as stack:
            upscale = stack.enter_context(sdk.VideoSuperRes(quality=sdk.QualityLevel[quality], strength=strength,
                                          device=index, image_encoding=sdk.ImageEncoding.RGB8))
            upscale.output_width = width
            upscale.output_height = height
            upscale.load()
            interpolate = None
            if multiplier > 1 and len(images) > 1:
                interpolate = stack.enter_context(sdk.VideoFrameGeneration(
                    mode=sdk.VideoFrameGeneration.Mode[mode], automatic_shot_change_detection_enabled=detect_cuts,
                    device=index, image_encoding=sdk.ImageEncoding.RGB8))
                interpolate.input_width = width
                interpolate.input_height = height
                interpolate.frame_multiplier = multiplier
                interpolate.load()

            previous = None
            for image in images:
                comfy.model_management.throw_exception_if_processing_interrupted()
                source = image.to(device=device, dtype=torch.float32).movedim(-1, 0).contiguous()
                # The SDK may reuse its output buffer on the next run.
                current = torch.from_dlpack(upscale.run(source).image).clone().contiguous()
                if previous is not None and interpolate is not None:
                    for step in range(1, multiplier):
                        result = interpolate.run(previous, current, frame_index=step, shot_change=False)
                        yield torch.from_dlpack(result.image).movedim(0, -1)
                previous = current
                yield current.movedim(0, -1)


class PreviewVideoExternalFFmpeg:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"video": ("VIDEO", {"tooltip": "Video to display. Connect preview_video for a scaled preview, or video for full resolution."})}}

    RETURN_TYPES = ("VIDEO",)
    RETURN_NAMES = ("video",)
    FUNCTION = "preview_video"
    CATEGORY = "video/External FFmpeg"
    OUTPUT_NODE = True
    DESCRIPTION = "Display a video using a temporary file. Does not save to the output directory or embed workflow metadata. Playback depends on browser codec support."

    def preview_video(self, video):
        if video is None:
            return {"ui": {"ffmpeg_preview": []}, "result": (None,)}
        from comfy_api.latest import Types

        temp_root = folder_paths.get_temp_directory()
        os.makedirs(temp_root, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix="video-preview-only-", suffix=".mp4", dir=temp_root)
        os.close(fd)
        try:
            video.save_to(path, format=Types.VideoContainer("mp4"),
                          codec=Types.VideoCodec("auto"), metadata=None)
        except BaseException:
            if os.path.exists(path):
                os.unlink(path)
            raise
        return {"ui": {"ffmpeg_preview": [{"filename": os.path.basename(path),
                                            "subfolder": "", "type": "temp"}]},
                "result": (video,)}


class SaveVideoPreviewSwitch:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "filename_prefix": ("STRING", {"default": "video/ComfyUI"}),
                "format": (["auto", "mp4", "mkv", "webm"], {"default": "auto"}),
                "codec": (["auto", "h264", "av1"], {"default": "auto",
                    "tooltip": "Use auto for videos already encoded by Create Video (External FFmpeg / NVENC)."}),
                "hide_preview": ("BOOLEAN", {"default": True,
                    "tooltip": "ON: save and show a download button without loading a preview. OFF: save and display the saved video."}),
            },
            "optional": {
                "auto_download": ("BOOLEAN", {"default": False,
                    "tooltip": "Automatically download the saved video in your browser. Works with preview shown or hidden. Your browser may ask permission for multiple downloads."}),
            },
            "hidden": {"prompt": "PROMPT", "extra_pnginfo": "EXTRA_PNGINFO"},
        }

    RETURN_TYPES = ("VIDEO", "STRING")
    RETURN_NAMES = ("video", "saved_path")
    FUNCTION = "save_video"
    CATEGORY = "video/External FFmpeg"
    OUTPUT_NODE = True
    DESCRIPTION = "Save a VIDEO at its original resolution. Enable hide_preview to save without showing the video on screen."

    def save_video(self, video, filename_prefix, format, codec, hide_preview=True,
                   prompt=None, extra_pnginfo=None, auto_download=False):
        from comfy.cli_args import args
        from comfy_api.latest import Types

        if format not in ("auto", "mp4", "mkv", "webm") or codec not in ("auto", "h264", "av1"):
            raise ValueError("Unsupported video format or codec")
        if format == "auto":
            format = "webm" if codec == "av1" else "mp4"
        if format == "webm" and codec == "h264":
            raise ValueError("WebM does not support H.264; select AV1 or another container.")
        width, height = video.get_dimensions()
        directory, filename, counter, subfolder, _ = folder_paths.get_save_image_path(
            filename_prefix, folder_paths.get_output_directory(), width, height)
        metadata = None
        if not args.disable_metadata:
            metadata = dict(extra_pnginfo or {})
            if prompt is not None:
                metadata["prompt"] = prompt
            metadata = metadata or None
        filename = f"{filename}_{counter:05}_.{format}"
        path = os.path.join(directory, filename)
        video.save_to(path, format=Types.VideoContainer(format), codec=Types.VideoCodec(codec), metadata=metadata)
        saved_file = {"filename": filename, "subfolder": subfolder, "type": "output"}
        # Standard media output is indexed by ComfyUI history/Media Assets.
        # Keep the node's display preference separate from file registration.
        return {"ui": {"video": [saved_file], "ffmpeg_hide_preview": [hide_preview],
                       "ffmpeg_auto_download": [auto_download]},
                "result": (video, path)}


NODE_CLASS_MAPPINGS = {
    "CreateVideoRTXExternalFFmpeg": CreateVideoRTXExternalFFmpeg,
    "CreateVideoExternalFFmpegNVENC": CreateVideoExternalFFmpeg,
    "SaveVideoPreviewSwitch": SaveVideoPreviewSwitch,
    "PreviewVideoExternalFFmpeg": PreviewVideoExternalFFmpeg,
}
NODE_DISPLAY_NAME_MAPPINGS = {
    "CreateVideoRTXExternalFFmpeg": "Create Video (RTX Upscale + Interpolation / NVENC)",
    "CreateVideoExternalFFmpegNVENC": "Create Video (External FFmpeg / NVENC)",
    "SaveVideoPreviewSwitch": "Save Video (Preview Switch)",
    "PreviewVideoExternalFFmpeg": "Preview Video (No Save)",
}
