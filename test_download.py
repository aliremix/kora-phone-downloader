"""Test the bot's download ladder on a short public video (no token needed)."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import bot  # noqa: E402


async def main(url: str):
    print(f"Testing: {url}")

    class DummyStatus:
        async def edit_text(self, text):
            print("  progress:", text)

    path, title, label = await bot.download_video(
        url, premium=False, status_msg=DummyStatus(), context=None
    )
    print(f"OK: {path} | title={title!r} | quality={label} | "
          f"size={path.stat().st_size / 1024 / 1024:.2f} MB")
    import subprocess
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width,height",
         "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1", str(path)],
        capture_output=True, text=True)
    print(r.stdout)
    assert path.stat().st_size <= bot.MAX_BYTES, "over 50MB!"
    print("PASS: valid file under 50 MB")
    path.unlink(missing_ok=True)
    path.parent.rmdir()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
