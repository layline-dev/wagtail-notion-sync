"""Layer 5: download Notion images safely and reuse them.

Lookup order: the stable source key, then a download, then Wagtail's file
hash, then a new image. Downloads only reach public addresses: every
resolved address must be global, the connection is pinned to the address that
was checked, every redirect is re-checked, proxies from the environment are
ignored, and size, time and content type are limited.
"""

import hashlib
import http.client
import ipaddress
import logging
import socket
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol
from urllib import request
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse

from django.core.files.base import ContentFile
from django.core.files.images import get_image_dimensions
from django.db import IntegrityError, transaction
from wagtail.images import get_image_model
from wagtail.models import Collection

from wagtail_notion_sync._conf import get_settings
from wagtail_notion_sync.exceptions import ContentError, SourceError
from wagtail_notion_sync.models import ImportedImage

logger = logging.getLogger(__name__)

CHUNK = 64 * 1024
EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/avif": ".avif",
}


class ExpiredURL(SourceError):  # noqa: N818
    """The signed URL was refused; a fresh one may work."""


def check_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ContentError("Image URL is not http or https.")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost"):
        raise ContentError("Image URL has no public host.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return
    if not address.is_global:
        raise ContentError("Image URL points at a non-public address.")


def public_address(host: str, port: int) -> str:
    """Resolve ``host``; every answer must be a global address."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as error:
        raise SourceError(f"Could not resolve image host {host}.") from error
    addresses = []
    for _family, _type, _proto, _name, sockaddr in infos:
        address = ipaddress.ip_address(sockaddr[0])
        if not address.is_global:
            raise ContentError(f"Image host {host} resolves to a non-public address.")
        addresses.append(str(sockaddr[0]))
    if not addresses:
        raise SourceError(f"Could not resolve image host {host}.")
    return addresses[0]


class _HTTPConnection(http.client.HTTPConnection):
    def connect(self) -> None:
        address = public_address(self.host, self.port)
        self.sock = socket.create_connection((address, self.port), self.timeout)


class _HTTPSConnection(http.client.HTTPSConnection):
    def connect(self) -> None:
        address = public_address(self.host, self.port)
        sock = socket.create_connection((address, self.port), self.timeout)
        # The certificate is still checked against the host name.
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)  # type: ignore[attr-defined]


class _HTTPHandler(request.HTTPHandler):
    def http_open(self, req: request.Request) -> Any:
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(request.HTTPSHandler):
    def https_open(self, req: request.Request) -> Any:
        return self.do_open(_HTTPSConnection, req, context=self._context)  # type: ignore[attr-defined]


class _RedirectHandler(request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> request.Request | None:
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@dataclass(frozen=True)
class Download:
    content: bytes
    content_type: str


class Downloader(Protocol):
    def __call__(self, url: str) -> Download: ...


def download(url: str) -> Download:
    """Fetch an image from a public address, within the configured limits."""
    settings = get_settings()
    check_url(url)
    opener = request.build_opener(
        _HTTPHandler, _HTTPSHandler, _RedirectHandler, request.ProxyHandler({})
    )
    # check_url allows only http and https; redirects are re-checked.
    req = request.Request(  # noqa: S310
        url, headers={"User-Agent": settings.image_user_agent}
    )
    try:
        with opener.open(req, timeout=settings.image_timeout_seconds) as response:
            content_type = response.headers.get_content_type()
            if content_type not in EXTENSIONS:
                raise ContentError(f"Image has the content type {content_type}.")
            length = response.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > settings.image_max_bytes:
                raise ContentError("Image is larger than IMAGE_MAX_BYTES.")
            chunks = []
            total = 0
            while chunk := response.read(CHUNK):
                total += len(chunk)
                if total > settings.image_max_bytes:
                    raise ContentError("Image is larger than IMAGE_MAX_BYTES.")
                chunks.append(chunk)
    except HTTPError as error:
        if error.code in (400, 403):
            raise ExpiredURL("Image URL was refused (possibly expired).") from error
        raise SourceError(f"Image download failed with HTTP {error.code}.") from error
    except (URLError, TimeoutError, OSError) as error:
        raise SourceError("Image download failed.") from error
    return Download(b"".join(chunks), content_type)


def key_hash(source_key: str) -> str:
    return hashlib.sha256(source_key.encode()).hexdigest()


def known(source_keys: list[str]) -> dict[str, int]:
    """Image IDs already imported for these source keys."""
    hashes = {key_hash(k): k for k in source_keys}
    rows = ImportedImage.objects.filter(key_hash__in=hashes).values_list(
        "key_hash", "image_id"
    )
    return {hashes[h]: image_id for h, image_id in rows}


def _collection() -> Collection:
    name = get_settings().image_collection
    root = Collection.get_first_root_node()
    if name is None:
        return root
    found = Collection.objects.filter(name=name).first()
    return found or root.add_child(name=name)


Refresh = Callable[[], str | None]


def get_or_import(
    source_key: str,
    url: str,
    *,
    title: str,
    fetch: Downloader = download,
    refresh: Refresh | None = None,
) -> int:
    """The Wagtail image ID for a Notion image, downloading it if needed."""
    existing = known([source_key]).get(source_key)
    if existing is not None:
        return existing
    try:
        result = fetch(url)
    except ExpiredURL:
        fresh = refresh() if refresh else None
        if not fresh:
            raise
        result = fetch(fresh)
    sha1 = hashlib.sha1(result.content, usedforsecurity=False).hexdigest()
    Image = get_image_model()
    image = Image.objects.filter(file_hash=sha1).first()
    created = False
    if image is None:
        extension = EXTENSIONS[result.content_type]
        upload = ContentFile(result.content, name=f"notion-{sha1[:16]}{extension}")
        width, height = get_image_dimensions(upload)
        if not width or not height:
            raise ContentError("Downloaded image could not be read.")
        upload.seek(0)
        image = Image(
            title=title[:255] or "Notion image",
            width=width,
            height=height,
            file_size=len(result.content),
            file_hash=sha1,
            collection=_collection(),
        )
        image.file.save(upload.name, upload, save=True)
        created = True
    try:
        with transaction.atomic():
            ImportedImage.objects.create(
                key_hash=key_hash(source_key),
                source_key=source_key,
                image=image,
                sha1=sha1,
            )
    except IntegrityError:
        # Another run recorded this source first; use its image. An image this
        # call created is left in place: another source may already use it,
        # and a rare unused image is safer than deleting a shared one.
        row = ImportedImage.objects.get(key_hash=key_hash(source_key))
        if created and row.image_id != image.pk:
            logger.warning(
                "Image %s was imported twice at once; it may be unused.", image.pk
            )
        return int(row.image_id)
    return int(image.pk)
