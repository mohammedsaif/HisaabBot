"""Record the replay console as a 1080p demo video with voiceover and the real voice note.

    python console/narrate.py path/to/kokoro-models     # once: makes the voiceover clips
    uv run --with playwright python console/record.py    # needs ffmpeg on PATH
    # first time: uv run --with playwright playwright install chromium

Writes console/HisaabBot_replay.mp4. Serves console/ itself on a free port. Each narration
clip is placed at the moment its scene starts in the recording (the page logs those moments).
"""

from __future__ import annotations

import asyncio
import functools
import http.server
import json
import shutil
import socketserver
import subprocess
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):  # keep the console clean
        pass


def serve() -> int:
    handler = functools.partial(Quiet, directory=str(HERE))
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd.server_address[1]


async def record(port: int, out_dir: Path, outro_hold_ms: int) -> tuple[Path, list, float]:
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        ctx = await browser.new_context(viewport={"width": 1920, "height": 1080},
                                        record_video_dir=str(out_dir), record_video_size={"width": 1920, "height": 1080})
        page = await ctx.new_page()
        video_start = time.time() * 1000  # the recording starts with the page
        await page.goto(f"http://127.0.0.1:{port}/index.html?video=1")
        origin = await page.evaluate("performance.timeOrigin")
        await page.wait_for_function("document.querySelector('#outro') && !document.querySelector('#outro').classList.contains('hide')", timeout=900_000)
        await page.wait_for_timeout(outro_hold_ms)
        marks = await page.evaluate("window.__marks")
        video = await page.video.path()
        await ctx.close()
        await browser.close()
    return Path(video), marks, origin - video_start


def main() -> None:
    replay = json.loads((HERE / "replay.json").read_text(encoding="utf-8"))
    narration = replay.get("narration", {})
    outro_hold = int((narration.get("outro", {}).get("seconds", 7) + 2.5) * 1000)

    port = serve()
    tmp = Path(tempfile.mkdtemp())
    video, marks, shift_ms = asyncio.run(record(port, tmp, outro_hold))

    # (file, start in ms) for every sound: narration per scene, plus the customer's voice note
    clips: list[tuple[Path, int]] = []
    for m in marks:
        start = int(shift_ms + m["t"])
        if m.get("voice"):
            clips.append((next(HERE.glob("assets/*voice*.wav")), start + 400))
        if m["id"] in narration:
            clips.append((HERE / narration[m["id"]]["file"], start + int(m.get("offset", 0.4) * 1000)))

    out = HERE / "HisaabBot_replay.mp4"
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video)]
    for f, _ in clips:
        cmd += ["-i", str(f)]
    if clips:
        delays = "".join(f"[{i + 1}:a]aresample=48000,adelay={max(0, ms)}:all=1[a{i}];" for i, (_, ms) in enumerate(clips))
        mix = "".join(f"[a{i}]" for i in range(len(clips)))
        graph = delays + f"{mix}amix=inputs={len(clips)}:normalize=0:dropout_transition=0,alimiter=limit=0.95[aout]"
        cmd += ["-filter_complex", graph, "-map", "0:v", "-map", "[aout]", "-c:a", "aac", "-b:a", "160k"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)]
    subprocess.run(cmd, check=True)
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"wrote {out} with {len(clips)} audio clips")


if __name__ == "__main__":
    main()
