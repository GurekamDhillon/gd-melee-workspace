"""A stand-in for `melee.exe clip` in tests: writes a synthetic test pattern (ffmpeg testsrc + a sine tone), never
game footage. Encoded with h264_nvenc like the real one, so the worker's check runs on a real NVENC file.

    python fake_clip_exe.py clip --iso X --replay R --from F --to T --size WxH --fps N --codec h264 --music off --out O
Env FAKE_CLIP_EXIT=<n> exits n without writing; FAKE_CLIP_QUIET=1 writes silent audio; FAKE_CLIP_SLEEP=<s> waits first.
"""
import os
import subprocess
import sys
import time


def arg(name: str) -> str:
    a = sys.argv
    return a[a.index(name) + 1]


def main() -> int:
    time.sleep(float(os.environ.get("FAKE_CLIP_SLEEP", "0")))
    rc = int(os.environ.get("FAKE_CLIP_EXIT", "0"))
    if rc:
        return rc
    frames = int(arg("--to")) - int(arg("--from")) + 1
    size, fps, out = arg("--size"), arg("--fps"), arg("--out")
    vol = "0" if os.environ.get("FAKE_CLIP_QUIET") else "0.5"
    ff = os.environ.get("MELEE_FFMPEG") or "ffmpeg"
    cmd = [ff, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", f"testsrc=size={size}:rate={fps}",
           "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
           "-frames:v", str(frames), "-af", f"volume={vol}", "-shortest",
           "-c:v", "h264_nvenc", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", out]
    return subprocess.run(cmd).returncode


if __name__ == "__main__":
    sys.exit(main())
