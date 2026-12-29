"""Real CPU FFmpeg + PyTorch; only ComfyUI's server/API are stubbed."""
import asyncio
import importlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import imageio_ffmpeg
import torch
from cryptography.exceptions import InvalidTag


class EncryptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        comfy = types.ModuleType("comfy")
        comfy.model_management = types.SimpleNamespace(throw_exception_if_processing_interrupted=lambda: None)
        comfy.utils = types.SimpleNamespace(ProgressBar=lambda count: types.SimpleNamespace(update=lambda n: None))
        class VideoFromFile:
            def __init__(self, source):
                self.source = source
            def get_components(self):
                assert isinstance(self.source, io.BytesIO)
                return self.source.getvalue()
        package = types.ModuleType("encrypted_video_test")
        package.__path__ = [str(Path(__file__).parent)]
        cls.modules = patch.dict(sys.modules, {
            "encrypted_video_test": package, "comfy": comfy,
            "comfy.model_management": comfy.model_management, "comfy.utils": comfy.utils,
            "comfy.cli_args": types.SimpleNamespace(args=types.SimpleNamespace(disable_metadata=False)),
            "folder_paths": types.SimpleNamespace(get_temp_directory=lambda: cls.temp.name),
            "comfy_api.latest": types.SimpleNamespace(InputImpl=types.SimpleNamespace(VideoFromFile=VideoFromFile)),
        })
        cls.modules.start()
        cls.nodes = importlib.import_module("encrypted_video_test.encrypted_nodes")
        cls.storage = importlib.import_module("encrypted_video_test.encrypted_store")
        cls.transport = importlib.import_module("encrypted_video_test.encrypted_io")
        cls.routes = importlib.import_module("encrypted_video_test.encrypted_routes")

    @classmethod
    def tearDownClass(cls):
        cls.modules.stop()
        cls.temp.cleanup()

    def setUp(self):
        self.store = self.storage.EncryptedStore(self.temp.name)
        self.storage._store = self.store

    def tearDown(self):
        self.store.close()
        self.storage._store = None

    def create(self, **kwargs):
        settings = dict(images=torch.linspace(0, 1, 6 * 32 * 64 * 3).reshape(6, 32, 64, 3),
                        fps=24, encoder="libx264", quality=20, nvenc_preset="p4", ffmpeg_path=self.ffmpeg)
        settings.update(kwargs)
        return self.nodes.CreateVideoExternalFFmpegEncrypt().create_video(**settings)

    def decode(self, data, *options):
        return subprocess.check_output([self.ffmpeg, "-v", "error", "-i", "pipe:0", *options], input=data)

    def assert_ciphertext_only(self):
        files = list(self.store.root.iterdir())
        self.assertTrue(files)
        for file in files:
            self.assertEqual(file.suffix, ".enc")
            self.assertNotIn(b"ftyp", file.read_bytes()[:64])

    def test_rtx_encrypt_download_pipeline(self):
        node = self.nodes.CreateSaveVideoRTXExternalFFmpegEncrypt()
        inputs = node.INPUT_TYPES()["required"]
        self.assertIn("frame_multiplier", inputs)
        self.assertIn("auto_download", inputs)
        frames = (torch.zeros(32, 64, 3) for _ in range(5))
        cpu_encoding = self.nodes.encoding_settings("libx264", 8, "sRGB")
        with patch.dict(sys.modules, {"nvvfx": types.ModuleType("nvvfx")}), patch.object(
            self.nodes.comfy.model_management, "get_torch_device", return_value=torch.device("cuda"), create=True
        ), patch.object(node, "_rtx_frames", return_value=frames), patch.object(
            self.nodes, "encoding_settings", return_value=cpu_encoding
        ):
            result = getattr(node, node.FUNCTION)(
                images=torch.zeros(3, 16, 32, 3), fps=24, encoder="h264_nvenc", quality=20,
                nvenc_preset="p4", scale=2, vsr_quality="ULTRA", strength=1, frame_multiplier=2,
                interpolation_mode="MEDIUM", automatic_shot_change_detection=True, ffmpeg_path=self.ffmpeg,
                auto_download=False)
        report, token = result["result"]
        self.assertIn("64x32; fps: 48", report)
        pixels = self.decode(self.store.read(token)[0], "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1")
        self.assertEqual(len(pixels), 5 * 64 * 32 * 3)
        self.assert_ciphertext_only()

    def test_create_audio_preview_save_no_plaintext_and_source_survives_ack(self):
        # All Python temp-file APIs must remain unused by the Encrypt chain.
        with patch.object(tempfile, "mkstemp", side_effect=AssertionError("plaintext tempfile")), \
             patch.object(tempfile, "TemporaryFile", side_effect=AssertionError("plaintext stderr")), \
             patch.object(tempfile, "TemporaryDirectory", side_effect=AssertionError("plaintext scratch")):
            result = self.create(audio={"waveform": torch.zeros(1, 2, 4800), "sample_rate": 48000}, preview=True)
            video, _, preview = result["result"]
            data = video.encoded()
            self.assertEqual(len(self.decode(data, "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1")), 6 * 32 * 64 * 3)
            audio = self.decode(data, "-map", "0:a:0", "-f", "f32le", "pipe:1")
            self.assertGreaterEqual(len(audio), 12000 * 2 * 4)
            self.assertEqual(preview.get_dimensions(), (32, 16))
            self.assertEqual(video.get_components(), data)
            self.assertIsInstance(video.get_stream_source(), io.BytesIO)
            for container in ("mp4", "mkv"):
                saved = self.nodes.SaveVideoPreviewSwitchEncrypt().save_video(video, "video/test", container, "auto",
                    prompt={"hello": "world"}, extra_pnginfo={"workflow": {"nodes": []}})
                entry = saved["ui"]["ffmpeg_encrypted"][0]
                saved_data = self.store.read(entry["file"])[0]
                self.assertIn(b"workflow", saved_data.lower())
                self.assertEqual(self.decode(data, "-map", "0:v:0", "-c", "copy", "-f", "hash", "pipe:1"),
                                 self.decode(saved_data, "-map", "0:v:0", "-c", "copy", "-f", "hash", "pipe:1"))
                asyncio.run(self.routes.acknowledge(types.SimpleNamespace(query={"file": entry["file"]})))
                self.assertEqual(video.encoded(), data)
            shown = self.nodes.PreviewVideoExternalFFmpegEncrypt().preview_video(video)
            self.assertTrue(shown["ui"]["ffmpeg_encrypted"])
            self.assert_ciphertext_only()

    def test_combined_download_is_full_resolution_with_optional_preview(self):
        for preview_enabled in (True, False):
            result = self.nodes.CreateSaveVideoExternalFFmpegEncrypt().create_video(
                images=torch.zeros(6, 32, 64, 3), fps=24, encoder="libx264",
                quality=20, nvenc_preset="p4", ffmpeg_path=self.ffmpeg,
                preview=preview_enabled, preview_percent=50, auto_download=False,
                disable_metadata=True)
            report, token = result["result"]
            self.assertIn("Encrypted session storage", report)
            self.assertEqual(self.nodes.CreateSaveVideoExternalFFmpegEncrypt.RETURN_NAMES, ("report", "encrypted_id"))
            entries = result["ui"]["ffmpeg_encrypted"]
            self.assertEqual(len(entries), 2 if preview_enabled else 1)
            self.assertTrue(entries[0]["download_only"])
            self.assertEqual(entries[0]["file"], token)
            data = self.store.read(token)[0]
            self.assertEqual(len(self.decode(data, "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1")), 6 * 32 * 64 * 3)
            if preview_enabled:
                preview_data = self.store.read(entries[1]["file"])[0]
                self.assertEqual(len(self.decode(preview_data, "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1")), 6 * 16 * 32 * 3)
                self.assertFalse(entries[1].get("download_only", False))
            self.assert_ciphertext_only()

    def test_large_workflow_metadata_remux_is_decodable(self):
        import av
        video = self.create()["result"][0]
        metadata = {"workflow": {"large_workflow": "workflow-node-data " * 10000}}
        for container in ("mp4", "mkv"):
            data = video.encoded(container, metadata)
            with av.open(io.BytesIO(data)) as decoded:
                saved = next(v for k, v in decoded.metadata.items() if k.lower() == "workflow")
                self.assertEqual(json.loads(saved), metadata["workflow"])
                self.assertEqual(len(list(decoded.decode(video=0))), 6)
            self.assertEqual(len(self.decode(data, "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1")), 6 * 32 * 64 * 3)
        self.assert_ciphertext_only()

    def test_color_depth_and_hdr_preview(self):
        for color in ("sRGB", "HDR", "HDR PQ"):
            for depth in (8, 10):
                with self.subTest(color=color, depth=depth):
                    result = self.create(color_space=color, bit_depth=depth, preview=True)
                    video, _, preview = result["result"]
                    self.assertEqual(video.get_bit_depth(), depth)
                    info = subprocess.run([self.ffmpeg, "-hide_banner", "-i", "pipe:0", "-f", "null", "-"],
                                          input=video.encoded(), capture_output=True)
                    self.assertEqual(info.returncode, 0, info.stderr.decode())
                    self.assertIn(b"yuv420p10le" if depth == 10 else b"yuv420p", info.stderr)
                    self.assertEqual(len(self.decode(preview.encoded(), "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1")), 6 * 32 * 16 * 3)

    def test_refuses_plaintext_save_and_foreign_video(self):
        video = self.create()["result"][0]
        with self.assertRaisesRegex(ValueError, "cannot write plaintext"):
            video.save_to(str(Path(self.temp.name) / "leak.mp4"))
        for cls, method in ((self.nodes.PreviewVideoExternalFFmpegEncrypt, "preview_video"),):
            with self.assertRaisesRegex(ValueError, "Ordinary VIDEO"):
                getattr(cls(), method)(object())
        with self.assertRaisesRegex(ValueError, "MP4/MKV"):
            self.nodes.SaveVideoPreviewSwitchEncrypt().save_video(video, "a", "webm", "auto")
        buffer = io.BytesIO()
        video.save_to(buffer)
        self.assertEqual(buffer.getvalue(), video.encoded())

    def test_store_tamper_restart_expiry_and_source_protection(self):
        video = self.create()["result"][0]
        path = self.store.root / (video.token.split("/")[1] + ".enc")
        raw = path.read_bytes()
        path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
        with self.assertRaises(InvalidTag):
            video.encoded()
        path.write_bytes(raw)
        with self.assertRaisesRegex(ValueError, "Only generated"):
            self.store.delete(video.token, output_only=True)
        token = self.store.put(video.encoded(), output=True)
        with patch.object(self.storage.time, "monotonic", return_value=float("inf")):
            self.store.expire()
        with self.assertRaises(ValueError):
            self.store.read(token)
        self.assertTrue(video.encoded())
        self.store.entries.clear()
        with self.assertRaisesRegex(ValueError, "session restarted"):
            video.encoded()
        path.unlink()

    def test_cancel_failure_and_size_limit_cleanup(self):
        with patch.object(self.nodes, "interrupt", side_effect=RuntimeError("cancelled")):
            with self.assertRaisesRegex(RuntimeError, "cancelled"):
                self.create()
        with patch.object(self.transport, "MAX_BYTES", 16):
            with self.assertRaisesRegex(ValueError, "memory limit"):
                self.create()
        self.assertEqual(list(self.store.root.iterdir()), [])
        with self.assertRaisesRegex(RuntimeError, "Encrypted FFmpeg failed"):
            self.transport.run_memory([self.ffmpeg, "-invalid-option"])

    def test_http_deliveries_only_and_no_cache(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        video = self.create()["result"][0]
        token = self.nodes.delivery(video.encoded())["file"]
        async def run():
            app = web.Application()
            app.router.add_get("/view", self.routes.view)
            app.router.add_post("/ack", self.routes.acknowledge)
            async with TestClient(TestServer(app)) as client:
                response = await client.get("/view", params={"file": video.token})
                self.assertEqual(response.status, 404)
                response = await client.get("/view", params={"file": token})
                self.assertEqual(response.headers["Cache-Control"], "no-store, private")
                self.assertEqual(await response.read(), video.encoded())
                response = await client.post("/ack", params={"file": token})
                self.assertEqual(response.status, 200)
                response = await client.get("/view", params={"file": token})
                self.assertEqual(response.status, 404)
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
