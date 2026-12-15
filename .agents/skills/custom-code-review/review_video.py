#!/usr/bin/env python3
"""Render a review's narrated walkthrough video from a scene and its steps.

Usage: review_video.py <owner/repo> <number> [--force]

Reads, in <reviews_dir>:
  <repo-name>-<n>.scene.html   the diagram at 1600x900 (leave the bottom 140px clear for subtitles), with
                               `window.show(i)` that shows everything up to step i and highlights step i
  <repo-name>-<n>.steps.json   [{"caption": "...", "pronounce": {"CSV": "C S V"}}, ...], 4 to 8 steps.
                               The caption is shown and spoken word for word; the optional
                               `pronounce` map only respells words for the voice.
Writes <repo-name>-<n>.mp4 (H.264 + AAC), <repo-name>-<n>.vtt (the captions as subtitles, so the player
draws them above its controls instead of under them) and <repo-name>-<n>.video.json ({fingerprint, seconds, steps}).
Skips the render when the scene and steps are unchanged since the last one, unless --force.

Each step is a still of the scene after show(i), held while its caption is spoken. The voice is
Kyutai Pocket TTS (voice alba, REVIEW_VOICE to change), run on this machine from a pinned
release binary cached in ~/.cache/pocket-tts-bin, so PR content never leaves it. REVIEW_TTS
picks the engine: pocket (default), say (macOS), or off (captions only).
Needs Google Chrome and an ffmpeg with libx264 (Homebrew's).
"""

import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import review_config  # noqa: E402

POCKET_RELEASE = {"tag": "v4.0.1", "version": "3.3.0"}
POCKET_SHA256 = {
    "aarch64-apple-darwin": "ee9ca6c7c000ee72c5846e3a8ba01d08f56636d94a614d2259c3f12b8fd69afa",
    "x86_64-apple-darwin": "f04baa94d4fc47a689cc9f11ca2b0ba869dc002f9e78e15d387c6ecaeb1d654b",
    "aarch64-unknown-linux-gnu": "2b9a727bffd86ea6d73370d675cbd91a7db118f11b7f5a60343c2d5da12b187a",
    "x86_64-unknown-linux-gnu": "9abff0aa138a804e44052952d8c3bdaae247fb267ca8f4b83fe178897d1a0559",
}
POCKET_TARGETS = {
    ("Darwin", "arm64"): "aarch64-apple-darwin",
    ("Darwin", "x86_64"): "x86_64-apple-darwin",
    ("Linux", "aarch64"): "aarch64-unknown-linux-gnu",
    ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
}
CHROME_PATHS = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "google-chrome", "chromium"]
WIDTH, HEIGHT = 1600, 900
HOLD_SECONDS = 0.7
WORDS_PER_SECOND = 2.6
POCKET_START_TIMEOUT = 600

FRAME = """<!doctype html><html><head><meta charset="utf-8">
<style>
  html, body { margin: 0; width: %(w)dpx; height: %(h)dpx; overflow: hidden; }
  #scene { position: absolute; inset: 0; }
  #counter { position: absolute; right: 24px; top: 18px; font: 500 18px -apple-system, sans-serif; color: #8a948f; }
</style></head><body>
<div id="scene">%(scene)s</div>
<div id="counter"></div>
<script>
  // In a function of its own: a scene's script may declare any name (STEPS, i) without breaking the counter.
  (function () {
    const steps = %(steps)s;
    const index = Math.max(0, Math.min(steps.length - 1, parseInt(location.hash.slice(1) || "0", 10)));
    document.getElementById("counter").textContent = (index + 1) + " / " + steps.length;
    try { if (typeof window.show === "function") window.show(index); } catch (error) { console.error(error); }
  })();
</script>
</body></html>"""


class VideoError(Exception):
    pass


def run(args, **kwargs):
    result = subprocess.run(args, capture_output=True, text=True, **kwargs)
    if result.returncode != 0:
        raise VideoError(f"{Path(args[0]).name} failed: {(result.stderr or result.stdout).strip()[-400:]}")
    return result.stdout


def chrome():
    for candidate in CHROME_PATHS:
        found = candidate if Path(candidate).exists() else shutil.which(candidate)
        if found:
            return found
    raise VideoError("Google Chrome isn't installed")


def ffmpeg(name="ffmpeg"):
    found = shutil.which(name)
    if not found:
        raise VideoError(f"{name} isn't on PATH: brew install ffmpeg")
    return found


def pocket_binary():
    if shutil.which("pocket-tts"):
        return shutil.which("pocket-tts")
    target = POCKET_TARGETS.get((platform.system(), platform.machine()))
    if not target:
        raise VideoError(f"no Pocket TTS build for {platform.system()} {platform.machine()}")
    name = f"pocket-tts-{POCKET_RELEASE['version']}-{target}"
    cache = Path.home() / ".cache" / "pocket-tts-bin"
    binary = cache / name / "pocket-tts"
    if binary.exists():
        return str(binary)
    url = f"https://github.com/kyutai-labs/pocket-tts/releases/download/{POCKET_RELEASE['tag']}/{name}.tar.gz"
    with urllib.request.urlopen(url, timeout=300) as response:
        archive = response.read()
    digest = hashlib.sha256(archive).hexdigest()
    if digest != POCKET_SHA256[target]:
        raise VideoError(f"{name}.tar.gz has SHA-256 {digest}, expected {POCKET_SHA256[target]}")
    cache.mkdir(parents=True, exist_ok=True)
    # Extracted beside the cache and renamed into place, so an interrupted download never leaves a half-written binary.
    staging = Path(tempfile.mkdtemp(dir=cache, prefix=".staging-"))
    try:
        (staging / "archive.tar.gz").write_bytes(archive)
        with tarfile.open(staging / "archive.tar.gz") as tar:
            tar.extractall(staging, filter="data")
        if not binary.exists():
            (staging / name).rename(cache / name)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return str(binary)


class Voice:
    """Speaks lines into WAV files with the chosen engine; one Pocket TTS server for the whole video."""

    def __init__(self):
        self.engine = os.environ.get("REVIEW_TTS", "pocket")
        if self.engine not in ("pocket", "say", "off"):
            raise VideoError(f"REVIEW_TTS must be pocket, say or off, got {self.engine}")
        self.voice = os.environ.get("REVIEW_VOICE", "alba")
        self.server = None
        self.url = None

    def __enter__(self):
        if self.engine == "pocket":
            self.start_pocket()
        return self

    def __exit__(self, *exc):
        if self.server:
            self.server.terminate()

    def start_pocket(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        self.server = subprocess.Popen([pocket_binary(), "serve", "--host", "127.0.0.1", "--port", str(port)],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + POCKET_START_TIMEOUT
        while time.monotonic() < deadline:
            if self.server.poll() is not None:
                raise VideoError(f"pocket-tts serve exited with code {self.server.returncode}")
            try:
                with urllib.request.urlopen(f"{self.url}/health", timeout=2):
                    return
            except (urllib.error.URLError, OSError):
                time.sleep(0.5)
        raise VideoError("pocket-tts serve did not answer within 10 minutes")

    def speak(self, text, out):
        """Writes the line as a clean WAV at `out` and returns its length in seconds, or None when silent."""
        if self.engine == "off":
            return None
        raw = out.with_suffix(".raw.wav")
        if self.engine == "say":
            run(["say", "-v", os.environ.get("REVIEW_SAY_VOICE", "Samantha"), "--file-format=WAVE",
                 "--data-format=LEI16@24000", "-o", str(raw), text])
        else:
            boundary = uuid.uuid4().hex
            body = "".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'
                           for key, value in (("text", text), ("voice_url", self.voice))) + f"--{boundary}--\r\n"
            request = urllib.request.Request(f"{self.url}/tts", data=body.encode(), method="POST",
                                             headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
            with urllib.request.urlopen(request, timeout=120) as response:
                raw.write_bytes(response.read())
        # Pocket TTS streams its WAV, so the header's sizes can be wrong; ffmpeg rewrites a clean file.
        run([ffmpeg(), "-y", "-loglevel", "error", "-i", str(raw), "-ar", "48000", "-ac", "1", str(out)])
        raw.unlink()
        return float(run([ffmpeg("ffprobe"), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(out)]))


def screenshot(frame, index, out, profile):
    run([chrome(), "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
         f"--user-data-dir={profile}", f"--window-size={WIDTH},{HEIGHT}", "--virtual-time-budget=2500",
         f"--screenshot={out}", f"{frame.as_uri()}#{index}"], timeout=120)
    if not out.exists():
        raise VideoError(f"Chrome wrote no screenshot for step {index + 1}")


def segment(still, audio, seconds, out):
    inputs = ["-loop", "1", "-i", str(still)]
    inputs += ["-i", str(audio)] if audio else ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono"]
    video = (f"[0:v]scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
             f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2,format=yuv420p[v]")
    run([ffmpeg(), "-y", "-loglevel", "error", *inputs, "-filter_complex", f"{video};[1:a]apad[a]",
         "-map", "[v]", "-map", "[a]", "-t", f"{seconds:.3f}", "-r", "30", "-c:v", "libx264", "-tune", "stillimage",
         "-c:a", "aac", "-ar", "48000", "-ac", "1", str(out)])


def timestamp(seconds):
    whole, millis = divmod(round(seconds * 1000), 1000)
    return f"{whole // 3600:02d}:{whole % 3600 // 60:02d}:{whole % 60:02d}.{millis:03d}"


def load_steps(path):
    steps = json.loads(path.read_text())
    if not isinstance(steps, list) or not steps or not all(isinstance(s, dict) and s.get("caption") for s in steps):
        raise VideoError(f"{path.name} must be a non-empty list of {{caption}} objects")
    return steps


def spoken_text(step):
    """The caption as the voice reads it: the same words, respelled where `pronounce` says so."""
    text = step["caption"]
    pronounce = step.get("pronounce")
    for written, sounded in (pronounce.items() if isinstance(pronounce, dict) else ()):
        text = re.sub(rf"(?<!\w){re.escape(str(written))}(?!\w)", lambda _match: str(sounded), text)
    return text


def render(repo, number, force=False):
    reviews = review_config.REVIEWS_DIR
    name = f"{repo.split('/')[1]}-{number}"
    scene_path, steps_path = reviews / f"{name}.scene.html", reviews / f"{name}.steps.json"
    out, meta_path, subtitles = reviews / f"{name}.mp4", reviews / f"{name}.video.json", reviews / f"{name}.vtt"
    if not scene_path.exists() or not steps_path.exists():
        raise VideoError(f"write {scene_path.name} and {steps_path.name} first")
    steps = load_steps(steps_path)
    fingerprint = hashlib.sha256(scene_path.read_bytes() + steps_path.read_bytes()).hexdigest()
    previous = json.loads(meta_path.read_text()) if meta_path.exists() else {}
    if not force and out.exists() and subtitles.exists() and previous.get("fingerprint") == fingerprint:
        return {**previous, "skipped": True}
    with tempfile.TemporaryDirectory() as tmp, Voice() as voice:
        work = Path(tmp)
        frame = work / "frame.html"
        frame.write_text(FRAME % {"w": WIDTH, "h": HEIGHT, "scene": scene_path.read_text(),
                                  "steps": json.dumps(steps).replace("</", "<\\/")})
        segments, cues, start = [], [], 0.0
        for index, step in enumerate(steps):
            still, audio, clip = work / f"{index}.png", work / f"{index}.wav", work / f"{index}.mp4"
            screenshot(frame, index, still, work / "chrome")
            spoken = voice.speak(spoken_text(step), audio)
            seconds = (spoken if spoken is not None else len(step["caption"].split()) / WORDS_PER_SECOND) + HOLD_SECONDS
            segment(still, audio if spoken is not None else None, seconds, clip)
            segments.append(clip)
            cues.append(f"{index + 1}\n{timestamp(start)} --> {timestamp(start + seconds)}\n{step['caption']}\n")
            start += seconds
        listing = work / "list.txt"
        listing.write_text("".join(f"file '{clip}'\n" for clip in segments))
        run([ffmpeg(), "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(listing),
             "-c", "copy", "-movflags", "+faststart", str(out)])
    subtitles.write_text("WEBVTT\n\n" + "\n".join(cues))
    streams = run([ffmpeg("ffprobe"), "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(out)])
    seconds = float(run([ffmpeg("ffprobe"), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(out)]))
    meta = {"fingerprint": fingerprint, "seconds": round(seconds, 1), "steps": len(steps),
            "voice": voice.engine if voice.engine == "off" else f"{voice.engine}:{voice.voice}",
            "has_audio": "audio" in streams}
    meta_path.write_text(json.dumps(meta, indent=1))
    return meta


def main():
    args = [a for a in sys.argv[1:] if a != "--force"]
    if len(args) != 2 or not args[1].isdigit():
        sys.exit(__doc__.strip().splitlines()[2])
    try:
        meta = render(args[0], int(args[1]), force="--force" in sys.argv)
    except (VideoError, OSError, urllib.error.URLError, subprocess.TimeoutExpired) as error:
        sys.exit(f"No video: {error}")
    json.dump(meta, sys.stdout)
    print()


if __name__ == "__main__":
    main()
