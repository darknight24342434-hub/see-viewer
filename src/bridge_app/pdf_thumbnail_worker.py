"""Isolated first-page PDF rasterizer. Writes only PNG bytes to stdout."""
from __future__ import annotations

import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) != 3:
        return 2
    try:
        size = int(sys.argv[2])
    except ValueError:
        return 2
    if not 1 <= size <= 8192:
        return 2
    path = Path(sys.argv[1])
    try:
        import fitz

        with fitz.open(str(path)) as doc:
            if doc.page_count < 1:
                return 1
            page = doc.load_page(0)
            width, height = page.rect.width, page.rect.height
            if width <= 0 or height <= 0:
                return 1
            zoom = min(size / width, size / height)
            for _ in range(3):
                pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
                if pix.width <= size and pix.height <= size:
                    sys.stdout.buffer.write(pix.tobytes("png"))
                    sys.stdout.buffer.flush()
                    return 0
                zoom *= min(size / pix.width, size / pix.height) * 0.99
    except Exception:
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())