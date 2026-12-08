# Codename: Michelle
import asyncio
import os
import re
from collections.abc import Callable
from io import BytesIO
from threading import Event, RLock

import requests
from bs4 import BeautifulSoup, Tag
from PIL import Image, UnidentifiedImageError

from .app_state import (
    USER_AGENT,
    build_image_path,
    global_state,
    normalize_image_url,
)


_SRCSET_CANDIDATE = re.compile(
    r"(\S+?)(?:\s+(\d+(?:\.\d+)?)[wx])?\s*(?:,(?=\s|$)|$)"
)


def _image_sources(tag: Tag) -> list[str]:
    sources = [str(tag.get(name, "")).strip() for name in ("data-src", "data-lazy-src")]
    responsive_tags = [tag]
    if tag.parent is not None and tag.parent.name == "picture":
        responsive_tags.extend(tag.find_previous_siblings("source"))

    for name in ("data-srcset", "src", "srcset"):
        if name == "src":
            sources.append(str(tag.get(name, "")).strip())
            continue
        for source_tag in responsive_tags:
            candidates = _SRCSET_CANDIDATE.findall(str(source_tag.get(name, "")))
            candidates.sort(key=lambda item: float(item[1] or 1), reverse=True)
            sources.extend(url for url, _ in candidates)
    return sources


class ImageProbe:
    def __init__(
        self,
        state_lock: RLock,
        stop_event: Event,
        set_kill_event: Callable[[asyncio.Event | None], None],
        append_output: Callable[[str], None],
    ) -> None:
        self._state_lock = state_lock
        self._stop_event = stop_event
        self._set_kill_event = set_kill_event
        self._append_output = append_output

    async def download_image(
        self,
        session: requests.Session,
        url: str,
        semaphore: asyncio.Semaphore,
        kill_event: asyncio.Event,
    ) -> None:
        async with semaphore:
            redirects = 0
            while not self._should_stop(kill_event):
                self._append_output(f"Probing page: {url}")
                try:
                    response = await asyncio.to_thread(
                        session.get,
                        url,
                        headers={"User-Agent": USER_AGENT},
                        timeout=60,
                        allow_redirects=False,
                    )
                    response.raise_for_status()
                except requests.RequestException as exc:
                    self._append_output(f"Skipped page: {url} ({exc})")
                    return

                if self._should_stop(kill_event):
                    return

                await self._download_page_images(
                    session, response, response.url or url, kill_event
                )
                next_request = response.next
                if next_request is None or not next_request.url:
                    return
                if redirects >= session.max_redirects:
                    self._append_output(f"Stopped following redirects: {url}")
                    return

                self._append_output(f"Following redirect to: {next_request.url}")
                url = next_request.url
                redirects += 1

    async def _download_page_images(
        self,
        session: requests.Session,
        response: requests.Response,
        page_url: str,
        kill_event: asyncio.Event,
    ) -> None:
        soup = BeautifulSoup(response.text, "html.parser")
        discovered_urls = self._discover_image_urls(soup, page_url, kill_event)
        self._append_output(
            f"Found {len(discovered_urls)} image link(s): {page_url}"
        )

        for image_url in discovered_urls:
            if self._should_stop(kill_event):
                return
            try:
                img_response = await asyncio.to_thread(
                    session.get,
                    image_url,
                    headers={"User-Agent": USER_AGENT},
                    timeout=60,
                )
                img_response.raise_for_status()
                img_data = img_response.content
            except requests.RequestException as exc:
                self._append_output(f"Skipped image: {image_url} ({exc})")
                continue

            if self._should_stop(kill_event):
                return

            try:
                with Image.open(BytesIO(img_data)) as image:
                    image.verify()
                with Image.open(BytesIO(img_data)) as image:
                    extension = f".{image.format.lower()}" if image.format else ".png"
                    output_path = build_image_path(
                        image_url, len(global_state.images), extension
                    )
                    image.save(output_path)
            except (UnidentifiedImageError, OSError, ValueError):
                self._append_output(f"Skipped invalid image: {image_url}")
                continue

            with self._state_lock:
                global_state.images.append((output_path, image_url))
            self._append_output(
                f"Saved {os.path.basename(output_path)} from {image_url}"
            )

    async def find_images_async(self, urls: list[str]) -> None:
        if not urls:
            return

        semaphore = asyncio.Semaphore(10)
        urls = list(dict.fromkeys(urls))
        kill_event = asyncio.Event()
        self._set_kill_event(kill_event)
        try:
            with requests.Session() as session:
                tasks = [
                    asyncio.create_task(
                        self.download_image(session, url, semaphore, kill_event)
                    )
                    for url in urls
                ]
                probe_task = asyncio.ensure_future(
                    asyncio.gather(*tasks, return_exceptions=True)
                )
                kill_task = asyncio.create_task(kill_event.wait())
                done, _ = await asyncio.wait(
                    [probe_task, kill_task],
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if kill_task in done:
                    for task in tasks:
                        task.cancel()
                    probe_task.cancel()
                    await asyncio.gather(probe_task, return_exceptions=True)
                    return

                kill_task.cancel()
                await asyncio.gather(kill_task, return_exceptions=True)
        finally:
            self._set_kill_event(None)

    def _discover_image_urls(
        self,
        soup: BeautifulSoup,
        page_url: str,
        kill_event: asyncio.Event,
    ) -> list[str]:
        discovered_urls: list[str] = []
        for tag in soup.find_all("img"):
            if self._should_stop(kill_event):
                return discovered_urls
            image_url = next(
                (
                    candidate
                    for source in _image_sources(tag)
                    if (candidate := normalize_image_url(source, page_url))
                ),
                None,
            )
            if not image_url:
                continue
            with self._state_lock:
                if image_url in global_state.image_urls:
                    continue
                global_state.image_urls.append(image_url)
            discovered_urls.append(image_url)
        return discovered_urls

    def _should_stop(self, kill_event: asyncio.Event) -> bool:
        return kill_event.is_set() or self._stop_event.is_set()
