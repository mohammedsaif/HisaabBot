"""Record the replay console as a 1080p demo video, with the real voice note on its cue.

    uv run --with playwright python console/record.py        # needs ffmpeg on PATH
    # first time: uv run --with playwright playwright install chromium

Writes console/HisaabBot_replay.mp4. Serves console/ itself on a free port.
"""

from __future__ import annotations

import asyncio
import functools
import http.server
import shutil
import socketserver
import subprocess
import tempfile
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent


def serve() -> int:
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(HERE))
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd.server_address[1]


async def record(port: int, out_dir: Path) -> tuple[Path, list, float]:
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        ctx = await browser.new_context(viewport={"width": 1920, "height": 1080},
                                        record_video_dir=str(out_dir), record_video_size={"width": 1920, "height": 1080})
        page = await ctx.new_page()
        t0 = await page.evaluate("performance.now()") if False else None
        await page.goto(f"http://127.0.0.1:{port}/index.html?video=1")
        origin = await page.evaluate("performance.timeOrigin")
        await page.wait_for_function("document.querySelector('#outro') && !document.querySelector('#outro').classList.contains('hide')", timeout=600_000)
        await page.wait_for_timeout(9000)
        marks = await page.evaluate("window.__marks")
        video = await page.video.path()
        await ctx.close()
        await browser.close()
    return Path(video), marks, origin


def main() -> None:
    port = serve()
    tmp = Path(tempfile.mkdtemp())
    video, marks, _ = asyncio.run(record(port, tmp))
    out = HERE / "HisaabBot_replay.mp4"
    voice = next((m for m in marks if "voice" in m["id"]), None)
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video)]
    if voice:
        wav = next(HERE.glob("assets/*voice*.wav"))
        delay = int(voice["t"]) + 400  # ms since page start, a beat after the bubble appears
        cmd += ["-i", str(wav), "-filter_complex", f"[1:a]adelay={delay}|{delay}[a]", "-map", "0:v", "-map", "[a]", "-c:a", "aac", "-b:a", "128k"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)]
    subprocess.run(cmd, check=True)
    shutil.rmtree(tmp, ignore_errors=True)
    print("wrote", out)


if __name__ == "__main__":
    main()
