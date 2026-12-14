"""Resolve reviewed Dropbox image URLs to bundled, browser-ready copies."""
from dataclasses import dataclass
from html import unescape
import json
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

DIRECTORY = "recovered-media"
DROPBOX_HOSTS = {"dl.dropbox.com", "dl.dropboxusercontent.com"}


def dropbox_image_key(value):
    if not value:
        return None
    try:
        url = urlsplit(unescape(value).strip())
        if url.scheme not in {"", "http", "https"} or url.hostname not in DROPBOX_HOSTS:
            return None
        if url.username or url.password:
            return None
        path = unquote(url.path).casefold()
    except ValueError:
        return None
    if re.fullmatch(r"/u/\d+/[^?#]+\.(?:jpe?g|png)", path):
        return path
    return None


@dataclass(frozen=True)
class RecoveredImage:
    name: str
    label: str
    width: int
    height: int

    @property
    def path(self):
        return f"{DIRECTORY}/{self.name}"


class RecoveredMedia:
    def __init__(self, source):
        self.source = source
        self.used = set()
        index = json.loads((source / "index.json").read_text(encoding="utf-8"))
        if any(not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.webp", name) for name in index["images"]):
            raise ValueError("Invalid recovered image filename")
        self.images = {name: RecoveredImage(name, *metadata) for name, metadata in index["images"].items()}
        self.urls = {key: self.images[name] for key, name in index["urls"].items()}

    def get(self, key):
        image = self.urls.get(key)
        if image:
            self.used.add(image.name)
        return image

    def write_used(self, output):
        if not self.used:
            return []
        (output / DIRECTORY).mkdir()
        paths = []
        for name in sorted(self.used):
            data = (self.source / name).read_bytes()
            if not data.startswith(b"RIFF") or data[8:12] != b"WEBP":
                raise ValueError(f"Invalid recovered WebP image: {name}")
            path = self.images[name].path
            (output / path).write_bytes(data)
            paths.append(path)
        return paths
