#!/usr/bin/env python3
"""Draw the Mandelbrot set as a PNG: some seconds of real work for the executor's guide. Standard library only.

It writes `fractal.png` to the job's output folder, and keeps the computed rows in RENDER_CACHE, so a second run is fast.
Outside a job both are in the current folder."""
from __future__ import annotations

import os
import struct
import zlib
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

WIDTH, HEIGHT, STEPS = 900, 600, 1500


def row(y: int) -> bytes:
    """The grey values of one line of the picture."""
    values = bytearray()
    for x in range(WIDTH):
        point = complex(3 * x / WIDTH - 2.2, 2 * y / HEIGHT - 1)
        z, step = 0j, 0
        while step < STEPS and abs(z) <= 2:
            z, step = z * z + point, step + 1
        values.append(0 if step == STEPS else 255 - min(step * 6, 240))
    return bytes(values)


def png(rows: bytes) -> bytes:
    """`rows` as a grey PNG file."""
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    lines = b"".join(b"\0" + rows[at:at + WIDTH] for at in range(0, len(rows), WIDTH))
    head = struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(lines)) + chunk(b"IEND", b"")


def main() -> None:
    output = Path(os.environ.get("FACCI_JOB_OUTPUT", "."))
    cached = Path(os.environ.get("RENDER_CACHE", ".")) / ("rows-%dx%d-%d" % (WIDTH, HEIGHT, STEPS))
    workers = int(os.environ.get("FACCI_JOBS", "2"))  # the cores the job declared
    if cached.exists():
        print("rows from the cache: %s" % cached)
        rows = cached.read_bytes()
    else:
        print("computing %d rows with %d workers" % (HEIGHT, workers), flush=True)
        with ProcessPoolExecutor(workers) as pool:
            rows = b"".join(pool.map(row, range(HEIGHT), chunksize=10))
        cached.write_bytes(rows)
    (output / "fractal.png").write_bytes(png(rows))
    print("wrote %s" % (output / "fractal.png"))


if __name__ == "__main__":
    main()
