"""One picture with frames of many videos: a row is an episode, a column is a moment. The agent reads the titles from it.

It runs as a process of its own, `python -m media_agent.frames`: files come from strangers, and a decoder that crashes on
one of them must not take the server along.
"""

import asyncio
import contextlib
import io
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

# Large enough to read a title at the first try: a second try costs more than a larger frame.
WIDTH, HEIGHT, LINE = 384, 216, 4
COLUMNS = 6
# Claude reads a picture of up to 2576 pixels and 4784 patches of 28x28 as it is; a larger one is made smaller with its text.
MAX_SIDE, MAX_PATCHES, PATCH = 2576, 4784, 28
PARALLEL = 3
# A decoder of 4K takes hundreds of megabytes, so such files go one by one.
LARGE = threading.Lock()
MAX_LATE = 2.0
PAGE_TIMEOUT = 300
LENGTHS_TIMEOUT = 120


def clock(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def lines_of(moments: list[float]) -> list[list[float]]:
    """The moments of one episode by lines of the picture: a long list goes on in the next line."""
    return [moments[i : i + COLUMNS] for i in range(0, len(moments), COLUMNS)]


def episodes_on_page(moments: int) -> int:
    across = -(-min(moments, COLUMNS) * WIDTH // PATCH)
    high = min(MAX_SIDE // PATCH, MAX_PATCHES // across) * PATCH
    return max(1, high // (-(-moments // COLUMNS) * HEIGHT + LINE))


async def page(files: list[dict], moments: list[float]) -> tuple[bytes, list[str]]:
    """A JPEG with the frames of these files, and what went wrong with some of them."""
    out = await apart({"files": files, "moments": moments}, PAGE_TIMEOUT)
    problems, _, picture = out.partition(b"\n")
    return picture, json.loads(problems)


async def apart(task: dict, timeout: float) -> bytes:
    """Run this module as a process of its own and return what it has written."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", __name__, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    try:
        async with asyncio.timeout(timeout):
            out, err = await process.communicate(json.dumps(task).encode())
    finally:
        if process.returncode is None:
            process.kill()
    if process.returncode or not out:
        raise RuntimeError(f"code {process.returncode}: {err.decode(errors='replace')[-300:]}")
    return out


async def lengths(paths: list[str]) -> dict[str, float]:
    """Seconds of the videos, only the beginning of a file is opened. What was read before a crash or the end of the time is kept."""
    found: dict[str, float] = {}
    if not paths:
        return found
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", __name__, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )  # fmt: skip
    try:
        async with asyncio.timeout(LENGTHS_TIMEOUT):
            process.stdin.write(json.dumps({"lengths": paths}).encode())
            await process.stdin.drain()
            process.stdin.close()
            while line := await process.stdout.readline():
                place, seconds = json.loads(line)
                found[paths[place]] = seconds
    except (TimeoutError, OSError, ValueError):
        pass
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
    return found


def length_of(path: str) -> float | None:
    import av

    try:
        with av.open(path) as container:
            return container.duration / av.time_base if container.duration else None
    except Exception:  # noqa: BLE001 - one broken file must not spoil the others
        return None


def frame_at(path: str, moments: list[float]) -> list[Any]:
    """Pictures at these moments; None where the file has no frame, past its end for example."""
    import av

    found: list[Any] = []
    with av.open(path) as container:
        # The cover of a film is a stream of video too.
        films = [s for s in container.streams.video if not s.disposition & av.stream.Disposition.attached_pic]
        if not films:
            raise ValueError("there is no video inside")
        stream = max(films, key=lambda s: s.codec_context.width * s.codec_context.height)
        stream.thread_type = "AUTO"
        stream.codec_context.thread_count = 2
        large = stream.codec_context.width * stream.codec_context.height > 1920 * 1200
        with LARGE if large else contextlib.nullcontext():
            read_frames(container, stream, moments, found, av.time_base)
    return found


def read_frames(container: Any, stream: Any, moments: list[float], found: list[Any], time_base: int) -> None:
    first = (container.start_time or 0) / time_base
    for moment in moments:
        container.seek(int((first + moment) * time_base), backward=True)
        shown = None
        for frame in container.decode(stream):
            if frame.time is not None and frame.time - first >= moment - 0.05:
                # After a gap in the video the next frame belongs to another moment.
                shown = frame if frame.time - first - moment <= MAX_LATE else None
                break
        found.append(shown and shown.reformat(*fitted(shown.width, shown.height), format="rgb24").to_image())


def fitted(width: int, height: int) -> tuple[int, int]:
    scale = min(WIDTH / width, HEIGHT / height)
    return max(2, int(width * scale) // 2 * 2), max(2, int(height * scale) // 2 * 2)


def draw(files: list[dict], moments: list[float]) -> tuple[bytes, list[str]]:
    """Nothing is written on the frames: it could cover a title. What is where is told in the text of the answer."""
    from PIL import Image

    lines = lines_of(moments)
    tall = len(lines) * HEIGHT + LINE
    sheet = Image.new("RGB", (len(lines[0]) * WIDTH, tall * len(files) - LINE), "red")
    problems = []

    def read(file: dict) -> list[Any]:
        try:
            return frame_at(file["path"], moments)
        except Exception as error:  # noqa: BLE001 - one broken file must not spoil the others
            problems.append(f"{file['label']}: {error if type(error) is ValueError else type(error).__name__}")
            return [None] * len(moments)

    with ThreadPoolExecutor(PARALLEL) as pool:
        for row, pictures in enumerate(pool.map(read, files)):
            sheet.paste("black", (0, row * tall, sheet.width, row * tall + tall - LINE))
            for number, picture in enumerate(pictures):
                if picture:
                    x, y = number % COLUMNS * WIDTH, row * tall + number // COLUMNS * HEIGHT
                    sheet.paste(picture, (x + (WIDTH - picture.width) // 2, y + (HEIGHT - picture.height) // 2))
    out = io.BytesIO()
    sheet.save(out, "JPEG", quality=85)
    return out.getvalue(), problems


if __name__ == "__main__":
    asked = json.load(sys.stdin)
    if "lengths" in asked:
        with ThreadPoolExecutor(PARALLEL) as pool:
            work = {pool.submit(length_of, path): place for place, path in enumerate(asked["lengths"])}
            for ready in as_completed(work):
                if ready.result():
                    print(json.dumps([work[ready], ready.result()]), flush=True)
        sys.exit()
    picture, problems = draw(asked["files"], asked["moments"])
    sys.stdout.buffer.write(json.dumps(problems).encode() + b"\n" + picture)
