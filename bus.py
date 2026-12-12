# bus.py
"""School bus timetable fetching and atomic local caching."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from astrbot.api import logger

SOURCE_URL = "https://mp.weixin.qq.com/s/0qbaR6xQXe4emfJ2CCMtfw"
BUS_ROUTES = ("AD", "DA", "DL", "DE")
DEFAULT_BUS_ROUTES = ("AD", "DA")


class BusUpdateError(Exception):
    """Raised when the timetable article or its images cannot be used."""


class _ArticleImageParser(HTMLParser):
    """Collect image attributes only from the article's js_content element."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._content_depth: int | None = None
        self.images: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key: value or "" for key, value in attrs}
        if self._content_depth is None:
            if tag == "div" and attributes.get("id") == "js_content":
                self._content_depth = 1
            return
        if tag == "div":
            self._content_depth += 1
        elif tag == "img" and attributes.get("data-src"):
            self.images.append(attributes)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "img":
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag == "div" and self._content_depth is not None:
            self._content_depth -= 1
            if self._content_depth == 0:
                self._content_depth = None


def _parse_article(document: str) -> tuple[str, list[str]]:
    """Extract the modification timestamp and four timetable image URLs.

    Decorative GIFs are excluded by the image dimensions. The current article
    contains four large content images in AD, DA, DL, DE order. Any unexpected
    image count aborts the update rather than risking an incorrect route mapping.

    Args:
        document: Raw WeChat article HTML.

    Returns:
        The modification timestamp and original-resolution image URLs in page order.

    Raises:
        BusUpdateError: The timestamp is missing or the page structure is unexpected.
    """
    match = re.search(r'\bmodify_time\s*[:=]\s*["\'](\d+)["\']', document)
    if match is None:
        raise BusUpdateError("The article modification timestamp is missing")

    parser = _ArticleImageParser()
    parser.feed(document)
    parser.close()

    urls: list[str] = []
    for attributes in parser.images:
        parsed = urlsplit(attributes["data-src"])
        if parsed.scheme != "https" or parsed.hostname != "mmbiz.qpic.cn":
            continue
        try:
            width = int(float(attributes.get("data-w", "0")))
            ratio = float(attributes.get("data-ratio", "0"))
        except ValueError:
            continue
        if width < 1000 or ratio < 0.5:
            continue

        path = parsed.path
        directory, separator, size = path.rpartition("/")
        if separator and size == "640":
            path = f"{directory}/0"
        urls.append(urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, "")))

    if len(urls) != len(BUS_ROUTES):
        raise BusUpdateError(
            f"Expected {len(BUS_ROUTES)} timetable images, found {len(urls)}"
        )
    return match.group(1), urls


class BusService:
    """Fetch and cache school bus timetables as complete generations.

    Args:
        cache_dir: Dedicated plugin data directory for timetable files.
        timeout: HTTP request timeout in seconds.
    """

    def __init__(self, cache_dir: Path, timeout: float = 10.0) -> None:
        self._cache_dir = cache_dir
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._metadata_path = self._cache_dir / "metadata.json"
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None
        self._lock = asyncio.Lock()
        self._metadata: dict[str, Any] = {}

        if self._metadata_path.is_file():
            try:
                metadata = json.loads(self._metadata_path.read_text(encoding="utf-8"))
                if isinstance(metadata, dict) and isinstance(
                    metadata.get("images"), dict
                ):
                    self._metadata = metadata
            except (OSError, json.JSONDecodeError) as e:
                logger.warning(f"[cqu-astrcat] Failed to read bus cache metadata: {e}")

    async def start(self) -> None:
        """Create the reusable HTTP client if it does not already exist."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                follow_redirects=True,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"
                    ),
                    "Accept-Language": "zh-CN,zh;q=0.9",
                },
            )

    async def close(self) -> None:
        """Close the HTTP client and release its connection pool."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _cached_paths(self, routes: tuple[str, ...]) -> list[Path] | None:
        """Return existing cache paths only when every requested route is usable.

        Args:
            routes: Route codes to read from the current metadata generation.

        Returns:
            Ordered local paths, or None when metadata or any image is missing.
        """
        images = self._metadata.get("images", {})
        paths: list[Path] = []
        for route in routes:
            entry = images.get(route)
            if not isinstance(entry, dict):
                return None
            filename = entry.get("file")
            if not isinstance(filename, str) or Path(filename).name != filename:
                return None
            path = self._cache_dir / filename
            if not path.is_file():
                return None
            paths.append(path)
        return paths

    async def get_paths(self, routes: tuple[str, ...]) -> list[Path]:
        """Return cached images, attempting an initial refresh when necessary.

        Args:
            routes: One or more route codes from BUS_ROUTES.

        Returns:
            Local image paths in the same order as routes.

        Raises:
            BusUpdateError: No complete cache is available after the refresh.
            ValueError: A route code is unsupported.
        """
        if not routes or any(route not in BUS_ROUTES for route in routes):
            raise ValueError(f"Unsupported bus routes: {routes}")
        paths = self._cached_paths(routes)
        if paths is not None:
            return paths

        await self.refresh()
        paths = self._cached_paths(routes)
        if paths is None:
            raise BusUpdateError("No complete bus timetable cache is available")
        return paths

    async def refresh(self) -> bool:
        """Check the article and atomically activate a new cache when changed.

        Returns:
            True when the cache is current or updated successfully, False on failure.
        """
        async with self._lock:
            try:
                if self._client is None:
                    await self.start()
                assert self._client is not None

                response = await self._client.get(SOURCE_URL)
                response.raise_for_status()
                modify_time, urls = _parse_article(response.text)

                images = self._metadata.get("images", {})
                current_urls = []
                for route in BUS_ROUTES:
                    entry = images.get(route)
                    current_urls.append(
                        entry.get("url") if isinstance(entry, dict) else None
                    )
                if (
                    self._metadata.get("modify_time") == modify_time
                    and current_urls == urls
                    and self._cached_paths(BUS_ROUTES) is not None
                ):
                    logger.info("[cqu-astrcat] Bus timetable cache is up to date")
                    return True

                # A generation name lets metadata switch all four images at once.
                signature = "\n".join([modify_time, *urls]).encode()
                generation = hashlib.sha256(signature).hexdigest()[:16]
                new_images: dict[str, dict[str, str]] = {}
                temporary_paths: list[Path] = []
                committed_paths: list[Path] = []
                old_images = self._metadata.get("images", {})
                old_filenames = {
                    entry.get("file")
                    for entry in old_images.values()
                    if isinstance(entry, dict) and isinstance(entry.get("file"), str)
                }

                try:
                    for route, url in zip(BUS_ROUTES, urls, strict=True):
                        image_response = await self._client.get(
                            url, headers={"Referer": SOURCE_URL}
                        )
                        image_response.raise_for_status()
                        content = image_response.content
                        if len(content) > 20 * 1024 * 1024:
                            raise BusUpdateError(
                                f"Bus image {route} exceeds the 20 MiB size limit"
                            )
                        if content.startswith(b"\xff\xd8\xff"):
                            extension = ".jpg"
                        elif content.startswith(b"\x89PNG\r\n\x1a\n"):
                            extension = ".png"
                        else:
                            raise BusUpdateError(
                                f"Bus image {route} is not a valid JPEG or PNG"
                            )

                        filename = f"{generation}-{route.lower()}{extension}"
                        final_path = self._cache_dir / filename
                        temporary_path = self._cache_dir / f".{filename}.tmp"
                        temporary_path.write_bytes(content)
                        temporary_paths.append(temporary_path)
                        new_images[route] = {"url": url, "file": filename}

                    for route in BUS_ROUTES:
                        filename = new_images[route]["file"]
                        final_path = self._cache_dir / filename
                        (self._cache_dir / f".{filename}.tmp").replace(final_path)
                        committed_paths.append(final_path)

                    metadata = {
                        "source_url": SOURCE_URL,
                        "modify_time": modify_time,
                        "updated_at": datetime.now().isoformat(timespec="seconds"),
                        "images": new_images,
                    }
                    metadata_temp = self._cache_dir / ".metadata.json.tmp"
                    metadata_temp.write_text(
                        json.dumps(metadata, ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                    temporary_paths.append(metadata_temp)
                    metadata_temp.replace(self._metadata_path)
                except Exception:
                    for path in temporary_paths:
                        try:
                            path.unlink(missing_ok=True)
                        except OSError:
                            pass
                    for path in committed_paths:
                        if path.name in old_filenames:
                            continue
                        try:
                            path.unlink(missing_ok=True)
                        except OSError:
                            pass
                    raise

                self._metadata = metadata
                new_filenames = {entry["file"] for entry in new_images.values()}
                for filename in old_filenames - new_filenames:
                    if Path(filename).name != filename:
                        continue
                    try:
                        (self._cache_dir / filename).unlink(missing_ok=True)
                    except OSError as e:
                        logger.warning(
                            f"[cqu-astrcat] Failed to remove old bus image {filename}: {e}"
                        )
                logger.info("[cqu-astrcat] Bus timetable cache updated")
                return True
            except Exception as e:
                logger.error(
                    f"[cqu-astrcat] Failed to refresh bus timetables: {e}",
                    exc_info=True,
                )
                return False
