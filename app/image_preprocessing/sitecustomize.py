"""Adapt outgoing Vibe image blocks only in the benchmark's Vibe processes."""
import os
from pathlib import Path
import subprocess
import sys


def resize(uri):
    if not isinstance(uri, str) or not uri.startswith("data:image/") or ";base64," not in uri:
        return uri
    data = uri.split(";base64,", 1)[1]
    if uri.startswith("data:image/png;"):
        import base64
        header = base64.b64decode(data[:32])
        if len(header) >= 24:
            pixels = int.from_bytes(header[16:20]) * int.from_bytes(header[20:24])
            if pixels >= int(os.environ["BENCHMARK_MIN_IMAGE_PIXELS"]):
                return uri
    try:
        result = subprocess.run(
            ["/opt/competition/pi-node/bin/node", str(Path(__file__).with_name("images.mjs"))],
            input=data, capture_output=True, text=True, timeout=10, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        print("Benchmark image could not be decoded. Keeping the original.", file=sys.stderr)
        return uri
    return "data:image/png;base64," + result if result else uri


def install():
    from mistralai_vibe_local_harness.vibe.adapters.generic import _image
    original_uri = _image.to_data_uri
    _image.to_data_uri = lambda attachment: resize(original_uri(attachment))
    from mistralai_vibe_local_harness.vibe.adapters import mistral
    original_content = mistral._content

    def content(blocks):
        parts = original_content(blocks)
        if isinstance(parts, list):
            for part in parts:
                if part.get("type") == "image_url":
                    image = part["image_url"]
                    image["url"] = resize(image["url"])
        return parts

    mistral._content = content


if os.environ.get("BENCHMARK_MIN_IMAGE_PIXELS") and Path(sys.argv[0]).name in {"vibe", "vibe-app-server"}:
    install()
