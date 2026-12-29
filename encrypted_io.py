"""FFmpeg transport: RAM-only inputs, piped outputs and bounded in-memory stderr."""
import contextlib
import os
import re
import secrets
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .encrypted_store import MAX_BYTES


@contextlib.contextmanager
def memory_input(data):
    """Seekable loopback source for FFmpeg. No files, proxies, or request logs."""
    if data is None:
        yield None
        return
    token = "/" + secrets.token_hex(32)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_HEAD(self):
            self.serve(False)

        def do_GET(self):
            self.serve(True)

        def serve(self, body):
            if self.path != token:
                self.send_error(404)
                return
            start, end = 0, len(data) - 1
            partial = self.headers.get("Range")
            if partial:
                match = re.fullmatch(r"bytes=(\d+)-(\d*)", partial)
                if not match or int(match[1]) >= len(data):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{len(data)}")
                    self.end_headers()
                    return
                start = int(match[1])
                end = min(int(match[2]) if match[2] else end, end)
                if end < start:
                    self.send_error(416)
                    return
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            self.end_headers()
            if body:
                try:
                    for offset in range(start, end + 1, 65536):
                        self.wfile.write(memoryview(data)[offset:min(offset + 65536, end + 1)])
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.05), daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}{token}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def command_base(ffmpeg):
    return [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]


def output_args(container="mp4"):
    if container == "mp4":
        return ["-movflags", "+frag_keyframe+delay_moov+default_base_moof+negative_cts_offsets+use_metadata_tags",
                "-avoid_negative_ts", "disabled", "-f", "mp4", "pipe:1"]
    if container == "mkv":
        return ["-f", "matroska", "pipe:1"]
    raise ValueError("Encrypted video supports MP4 and MKV")


def run_memory(command, chunks=(), interrupt=lambda: None):
    """Drain all pipes concurrently; cancellation also works while a write is blocked."""
    env = os.environ.copy()
    # FFREPORT can silently write a plaintext diagnostic file; proxying localhost
    # would send raw media outside this process's loopback transport.
    for key in list(env):
        if key.upper() == "FFREPORT" or key.lower() in ("http_proxy", "https_proxy", "all_proxy"):
            env.pop(key)
    env["no_proxy"] = "127.0.0.1,localhost"
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env=env)
    output, errors, failures = bytearray(), bytearray(), []

    def fail(error):
        failures.append(error)
        if process.poll() is None:
            process.kill()

    def write():
        try:
            try:
                for chunk in chunks:
                    process.stdin.write(chunk)
            finally:
                if hasattr(chunks, "close"):
                    chunks.close()
        except BrokenPipeError:
            pass
        except BaseException as error:
            fail(error)
        finally:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass

    def read(stream, target, limited):
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                if limited and len(target) + len(chunk) > MAX_BYTES:
                    raise ValueError("Encoded video exceeds the 1 GiB memory limit")
                target.extend(chunk)
                if not limited:
                    del target[:-12000]
        except BaseException as error:
            fail(error)

    threads = [threading.Thread(target=write, daemon=True),
               threading.Thread(target=read, args=(process.stdout, output, True), daemon=True),
               threading.Thread(target=read, args=(process.stderr, errors, False), daemon=True)]
    for thread in threads:
        thread.start()
    try:
        while True:
            interrupt()
            try:
                process.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                pass
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        for thread in threads:
            thread.join()
        process.stdout.close()
        process.stderr.close()
    if failures:
        raise failures[0]
    if process.returncode:
        raise RuntimeError("Encrypted FFmpeg failed:\n" + errors.decode("utf-8", "replace"))
    return bytes(output)
