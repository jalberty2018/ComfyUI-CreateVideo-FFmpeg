"""Opt-in encrypted VIDEO chain, independent of ImageRefPack."""
import io
import json
import math
import re
import secrets
import weakref
from contextlib import closing, nullcontext
from fractions import Fraction

import torch
import comfy.model_management
import comfy.utils
from comfy_api.latest import InputImpl

from .nodes import (CreateVideoExternalFFmpeg, CreateVideoRTXExternalFFmpeg, ExternalFFmpegVideo,
                    PreviewVideoExternalFFmpeg, SaveVideoPreviewSwitch,
                    encoding_settings, hdr10_args, preview_color_args,
                    resolve_ffmpeg, check_pixel_format, value_of)
from .encrypted_io import command_base, memory_input, output_args, run_memory
from .encrypted_store import get_store, MAX_BYTES


def interrupt():
    comfy.model_management.throw_exception_if_processing_interrupted()


def release(store, token):
    try:
        store.delete(token)
    except (OSError, ValueError):
        pass


class EncryptedFFmpegVideo(ExternalFFmpegVideo):
    def __init__(self, data, ffmpeg, width, height, count, fps, encoder,
                 bit_depth=8, color_space="sRGB", disable_metadata=False):
        # Initialize native trim bookkeeping without retaining plaintext media.
        super().__init__(io.BytesIO(), ffmpeg, width, height, count, fps, encoder,
                         bit_depth, color_space, disable_metadata)
        self.store = get_store()
        self.token = self.store.put(data)
        self._release = weakref.finalize(self, release, self.store, self.token)

    def get_stream_source(self):
        return self.store.source(self.token)

    def get_components(self):
        return InputImpl.VideoFromFile(self.get_stream_source()).get_components()

    def get_active_trim_window(self):
        return 0.0, 0.0

    def encoded(self, container="mp4", metadata=None):
        data = self.store.read(self.token)[0]
        metadata = {} if self.disable_metadata else metadata or {}
        if container == "mp4" and not metadata:
            return data
        # MP4 metadata can exceed FFmpeg's AVIO buffer. Piped delay_moov
        # then cannot seek back to patch box lengths and can emit a corrupt file
        # despite exit code 0. A seekable RAM buffer allows the muxer to finalize
        # every header, including large embedded workflows, without disk files.
        import av
        buffer = io.BytesIO()
        with av.open(io.BytesIO(data), mode="r") as source:
            with av.open(buffer, mode="w", format="matroska" if container == "mkv" else "mp4",
                         options={"movflags": "frag_keyframe+delay_moov+default_base_moof+negative_cts_offsets+use_metadata_tags"} if container == "mp4" else {}) as target:
                for key, value in metadata.items():
                    target.metadata[str(key)] = value if isinstance(value, str) else json.dumps(value)
                streams = {stream.index: target.add_stream_from_template(stream)
                           for stream in source.streams if stream.type in ("video", "audio")}
                for packet in source.demux():
                    interrupt()
                    if packet.dts is None or packet.stream.index not in streams:
                        continue
                    packet.stream = streams[packet.stream.index]
                    target.mux(packet)
                    if buffer.tell() > MAX_BYTES:
                        raise ValueError("Encoded video exceeds the 1 GiB memory limit")
        if buffer.getbuffer().nbytes > MAX_BYTES:
            raise ValueError("Encoded video exceeds the 1 GiB memory limit")
        return buffer.getvalue()

    def save_to(self, path, format="auto", codec="auto", metadata=None,
                bit_depth=None, crf=None, color_space=None, preset=None):
        if not isinstance(path, io.BytesIO):
            raise ValueError("Encrypted VIDEO cannot write plaintext files. Use Create & Download Video (Encrypt).")
        source_codec = {"h264_nvenc": "h264", "libx264": "h264", "hevc_nvenc": "hevc",
                        "libx265": "hevc", "av1_nvenc": "av1"}[self.encoder]
        if value_of(codec) not in (None, "auto", source_codec):
            raise ValueError("Use codec auto; select the encoder on Create Video (Encrypt)")
        if crf is not None or bit_depth not in (None, self.bit_depth) or color_space not in (None, "auto", self.color_space):
            raise ValueError("Set quality, bit depth and color space on Create Video (Encrypt)")
        container = value_of(format)
        path.write(self.encoded("mp4" if container in (None, "auto") else container, metadata))


def require_encrypted(video):
    if not isinstance(video, EncryptedFFmpegVideo):
        raise ValueError("Connect a VIDEO from Create & Download Video (External FFmpeg / NVENC, Encrypt). Ordinary VIDEO inputs may already have plaintext files.")
    video.store.check(video.token)


def delivery(data, filename="preview.mp4", container="mp4"):
    token = get_store().put(data, "video/mp4" if container == "mp4" else "video/x-matroska", output=True)
    return {"file": token, "filename": filename}


class CreateVideoExternalFFmpegEncrypt(CreateVideoExternalFFmpeg):
    DESCRIPTION = "Encode with FFmpeg using RAM-only media transport and encrypted session storage. Connect Encrypt Preview/Save nodes."

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        # UI delivery IDs are disposable; upstream generation can still be cached.
        return float("nan")

    def _encode(self, source, count, height, width, fps, encoder, quality, nvenc_preset, ffmpeg_path="", audio=None,
                     bit_depth="auto", color_space="sRGB", preview=False, preview_percent=50,
                     disable_metadata=False, mastering_display="", content_light=""):
        if not math.isfinite(preview_percent) or not 1 <= preview_percent <= 100:
            raise ValueError("preview_percent must be between 1 and 100")
        encoder, depth, color_args = encoding_settings(encoder, bit_depth, color_space)
        metadata_args = hdr10_args(encoder, depth, color_space, mastering_display, content_light)
        if not 1 <= quality <= 51 or nvenc_preset not in {f"p{i}" for i in range(1, 8)}:
            raise ValueError("Invalid quality or NVENC preset")
        if width < 2 or height < 2 or width % 2 or height % 2:
            raise ValueError("Video dimensions must be positive even numbers")
        ffmpeg = resolve_ffmpeg(ffmpeg_path)
        check_pixel_format(ffmpeg, encoder, color_args[color_args.index("-pix_fmt") + 1])
        rate = Fraction(str(fps)).limit_denominator(100000)
        audio_data = None
        if audio is not None:
            waveform, sample_rate = audio["waveform"], int(audio["sample_rate"])
            if waveform.ndim != 3 or waveform.shape[0] != 1 or waveform.shape[1] not in (1, 2) or waveform.shape[2] < 1 or sample_rate <= 0:
                raise ValueError("Expected one nonempty mono/stereo AUDIO waveform and positive sample rate")
            if waveform.numel() * 4 > MAX_BYTES:
                raise ValueError("Raw audio exceeds the 1 GiB memory limit")
            audio_data = waveform[0].detach().to(device="cpu", dtype=torch.float32).transpose(0, 1).contiguous().numpy().astype("<f4", copy=False).tobytes()
        progress = comfy.utils.ProgressBar(count)
        def frames():
            # CUDA contexts are thread-local. Release a suspended RTX producer on the pipe writer.
            with torch.inference_mode(), closing(source) if hasattr(source, "close") else nullcontext():
                for frame in source:
                    interrupt()
                    if depth == 10:
                        pixels = frame.detach().to(device="cpu", dtype=torch.float32).clamp(0, 1).mul(65535).round().contiguous().numpy().astype("<u2")
                    else:
                        pixels = frame.detach().clamp(0, 1).mul(255).round().to(device="cpu", dtype=torch.uint8).contiguous().numpy()
                    yield pixels.tobytes()
                    progress.update(1)
        with memory_input(audio_data) as audio_url:
            command = command_base(ffmpeg) + ["-f", "rawvideo", "-pixel_format", "rgb48le" if depth == 10 else "rgb24",
                "-video_size", f"{width}x{height}", "-framerate", f"{rate.numerator}/{rate.denominator}", "-i", "pipe:0"]
            if audio_url:
                command += ["-f", "f32le", "-ar", str(sample_rate), "-ac", str(waveform.shape[1]), "-i", audio_url]
            command += ["-map", "0:v:0"]
            if audio_url:
                command += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "192k", "-af", "apad", "-t", str(float(count / rate))]
            # Fragmented MP4 with reordered frames can shift the video relative
            # to AAC at the first fragment. No B-frames keeps both timelines aligned.
            command += ["-c:v", encoder, "-bf", "0"]
            command += (["-preset", nvenc_preset, "-rc", "vbr", "-cq", str(quality), "-b:v", "0"]
                        if encoder.endswith("_nvenc") else ["-preset", "medium", "-crf", str(quality)])
            command += color_args + metadata_args
            if encoder in ("hevc_nvenc", "libx265"):
                command += ["-tag:v", "hvc1"]
            data = run_memory(command + output_args(), frames(), interrupt)
        video = EncryptedFFmpegVideo(data, ffmpeg, width, height, count, rate, encoder, depth, color_space, disable_metadata)
        preview_video, entries = None, []
        try:
            report = f"Encrypted session storage; encoder: {encoder}; {depth}-bit {color_space}; {width}x{height}; fps: {float(rate):.6g}; duration: {float(count / rate):.3f}s"
            if preview:
                pw, ph = max(2, int(width * preview_percent / 100) // 2 * 2), max(2, int(height * preview_percent / 100) // 2 * 2)
                with memory_input(data) as url:
                    command = command_base(ffmpeg) + ["-i", url, "-map", "0:v:0", "-map", "0:a?",
                        *preview_color_args(pw, ph, color_space), "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                        "-pix_fmt", "yuv420p", "-bf", "0", "-c:a", "copy"]
                    preview_data = run_memory(command + output_args(), interrupt=interrupt)
                preview_video = EncryptedFFmpegVideo(preview_data, ffmpeg, pw, ph, count, rate, "libx264", 8, "sRGB", disable_metadata)
                entries.append(delivery(preview_data))
                report += f"; preview: {pw}x{ph}" + (" SDR BT.709 (tone-mapped)" if color_space != "sRGB" else "")
            return {"ui": {"ffmpeg_encrypted": entries, "ffmpeg_hide_preview": [False]}, "result": (video, report, preview_video)}
        except BaseException:
            video._release()
            if preview_video is not None:
                preview_video._release()
            for entry in entries:
                release(get_store(), entry["file"])
            raise


class PreviewVideoExternalFFmpegEncrypt(PreviewVideoExternalFFmpeg):
    DESCRIPTION = "Preview an Encrypt VIDEO using only RAM and disposable ciphertext. No plaintext temporary video."

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        return float("nan")

    def preview_video(self, video):
        if video is None:
            return {"ui": {"ffmpeg_encrypted": []}, "result": (None,)}
        require_encrypted(video)
        return {"ui": {"ffmpeg_encrypted": [delivery(video.encoded())], "ffmpeg_hide_preview": [False]}, "result": (video,)}


class SaveVideoPreviewSwitchEncrypt(SaveVideoPreviewSwitch):
    DESCRIPTION = "Download an Encrypt VIDEO. Only encrypted session files reach the server disk."
    RETURN_NAMES = ("video", "encrypted_id")

    @classmethod
    def INPUT_TYPES(cls):
        inputs = super().INPUT_TYPES()
        inputs["required"]["format"] = (["auto", "mp4", "mkv"], {"default": "auto"})
        inputs["required"]["codec"] = (["auto"], {"default": "auto"})
        inputs["optional"]["auto_download"] = ("BOOLEAN", {"default": True})
        return inputs

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        return float("nan")

    def save_video(self, video, filename_prefix, format, codec, hide_preview=True,
                   prompt=None, extra_pnginfo=None, auto_download=True):
        from comfy.cli_args import args
        require_encrypted(video)
        if format not in ("auto", "mp4", "mkv") or codec != "auto":
            raise ValueError("Encrypt Save supports MP4/MKV with codec auto; configure encoding on Create Video")
        container = "mp4" if format == "auto" else format
        metadata = None
        if not args.disable_metadata and not video.disable_metadata:
            metadata = dict(extra_pnginfo or {})
            if prompt is not None:
                metadata["prompt"] = prompt
        prefix = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", filename_prefix).strip(". ")[:120] or "video"
        entry = delivery(video.encoded(container, metadata), f"{prefix}_{secrets.token_hex(4)}.{container}", container)
        return {"ui": {"ffmpeg_encrypted": [entry], "ffmpeg_hide_preview": [hide_preview],
                       "ffmpeg_auto_download": [auto_download]}, "result": (video, entry["file"])}


class CreateSaveVideoExternalFFmpegEncrypt(CreateVideoExternalFFmpegEncrypt):
    DESCRIPTION = "Create encrypted video with a separate scaled preview and full-resolution manual/automatic download."
    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("report", "encrypted_id")

    @classmethod
    def INPUT_TYPES(cls):
        inputs = super().INPUT_TYPES()
        inputs["required"].update({
            "filename_prefix": ("STRING", {"default": "video/ComfyUI"}),
            "format": (["mp4", "mkv"], {"default": "mp4"}),
            "auto_download": ("BOOLEAN", {"default": True}),
        })
        inputs.setdefault("hidden", {}).update(prompt="PROMPT", extra_pnginfo="EXTRA_PNGINFO")
        return inputs

    _create_source = CreateVideoExternalFFmpeg.create_video

    def create_video(self, filename_prefix="video/ComfyUI", format="mp4", auto_download=True,
                     prompt=None, extra_pnginfo=None, **kwargs):
        if format not in ("mp4", "mkv"):
            raise ValueError("Encrypt download supports MP4/MKV")
        created = self._create_source(**kwargs)
        video, report, preview = created["result"]
        try:
            saved = SaveVideoPreviewSwitchEncrypt().save_video(
                video, filename_prefix, format, "auto", hide_preview=True,
                prompt=prompt, extra_pnginfo=extra_pnginfo, auto_download=auto_download)
        except BaseException:
            for entry in created["ui"]["ffmpeg_encrypted"]:
                release(get_store(), entry["file"])
            video._release()
            if preview is not None:
                preview._release()
            raise
        # UI deliveries own independent ciphertext; source VIDEO objects are no
        # longer exposed as outputs and can be released immediately.
        video._release()
        if preview is not None:
            preview._release()
        download = {**saved["ui"]["ffmpeg_encrypted"][0], "download_only": True}
        return {"ui": {"ffmpeg_encrypted": [download, *created["ui"]["ffmpeg_encrypted"]],
                       "ffmpeg_hide_preview": [preview is None],
                       "ffmpeg_auto_download": [auto_download]},
                "result": (report, download["file"])}


class CreateSaveVideoRTXExternalFFmpegEncrypt(CreateSaveVideoExternalFFmpegEncrypt, CreateVideoRTXExternalFFmpeg):
    DESCRIPTION = "Stream RTX upscaled and interpolated frames to the selected FFmpeg encoder for encrypted preview and download."
    FUNCTION = "create_video"
    _create_source = CreateVideoRTXExternalFFmpeg.create_rtx_video


NODE_CLASS_MAPPINGS = {
    "CreateSaveVideoRTXExternalFFmpegEncrypt": CreateSaveVideoRTXExternalFFmpegEncrypt,
    "CreateSaveVideoExternalFFmpegEncrypt": CreateSaveVideoExternalFFmpegEncrypt,
    "PreviewVideoExternalFFmpegEncrypt": PreviewVideoExternalFFmpegEncrypt,
}
NODE_DISPLAY_NAME_MAPPINGS = {
    "CreateSaveVideoRTXExternalFFmpegEncrypt": "Create & Download Video (RTX Upscale + Interpolation / NVENC, Encrypt)",
    "CreateSaveVideoExternalFFmpegEncrypt": "Create & Download Video (External FFmpeg / NVENC, Encrypt)",
    "PreviewVideoExternalFFmpegEncrypt": "Preview Video (No Save, Encrypt)",
}
