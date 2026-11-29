import contextlib
import gzip
import hashlib
import logging
import os
import tempfile
from collections.abc import Iterable, Iterator
from typing import BinaryIO
from wsgiref.util import FileWrapper

from django.conf import settings
from django.core.files.uploadedfile import UploadedFile
from django.http import StreamingHttpResponse
from django.utils import formats, timezone

from bookmarks.models import Bookmark, BookmarkAsset
from bookmarks.services import http_client, singlefile
from bookmarks.services.website_loader import (
    detect_content_type,
    fake_request_headers,
    is_pdf_content_type,
)

logger = logging.getLogger(__name__)


class PdfTooLargeError(Exception):
    pass


def create_snapshot_asset(bookmark: Bookmark) -> BookmarkAsset:
    asset = BookmarkAsset(
        bookmark=bookmark,
        asset_type=BookmarkAsset.TYPE_SNAPSHOT,
        date_created=timezone.now(),
        content_type="",
        display_name="New snapshot",
        status=BookmarkAsset.STATUS_PENDING,
    )
    return asset


def create_snapshot(asset: BookmarkAsset):
    try:
        url = asset.bookmark.url
        # Raises BlockedAddressError if the URL points to a non-public address,
        # which prevents creating a snapshot with single-file as well
        content_type = detect_content_type(url)

        if is_pdf_content_type(content_type):
            _create_pdf_snapshot(asset)
        else:
            _create_html_snapshot(asset)
    except Exception as error:
        asset.status = BookmarkAsset.STATUS_FAILURE
        asset.save()
        raise error


def _create_html_snapshot(asset: BookmarkAsset):
    # Create snapshot into temporary file
    fd, temp_filepath = tempfile.mkstemp(
        prefix=".snapshot-", suffix=".tmp", dir=settings.LD_ASSET_FOLDER
    )
    os.close(fd)

    try:
        singlefile.create_snapshot(asset.bookmark.url, temp_filepath)

        with open(temp_filepath, "rb") as temp_file:
            filename = _store_content(_iter_file_chunks(temp_file), compress=True)
    finally:
        if os.path.exists(temp_filepath):
            os.remove(temp_filepath)

    # Update display name for HTML
    timestamp = formats.date_format(asset.date_created, "SHORT_DATE_FORMAT")

    asset.status = BookmarkAsset.STATUS_COMPLETE
    asset.content_type = BookmarkAsset.CONTENT_TYPE_HTML
    asset.display_name = f"HTML snapshot from {timestamp}"
    asset.file = filename
    asset.gzip = True
    asset.save()

    asset.bookmark.latest_snapshot = asset
    asset.bookmark.date_modified = timezone.now()
    asset.bookmark.save()


def _create_pdf_snapshot(asset: BookmarkAsset):
    url = asset.bookmark.url
    max_size = settings.LD_SNAPSHOT_PDF_MAX_SIZE

    # Download PDF to temporary file
    fd, temp_filepath = tempfile.mkstemp(
        prefix=".snapshot-", suffix=".tmp", dir=settings.LD_ASSET_FOLDER
    )
    os.close(fd)

    headers = fake_request_headers()
    timeout = 60

    try:
        with http_client.get(
            url, headers=headers, stream=True, timeout=timeout
        ) as response:
            response.raise_for_status()

            # Check Content-Length header if available
            content_length = response.headers.get("Content-Length")
            if content_length and int(content_length) > max_size:
                raise PdfTooLargeError(
                    f"PDF size ({content_length} bytes) exceeds limit ({max_size} bytes)"
                )

            # Download in chunks, tracking size
            downloaded_size = 0
            with open(temp_filepath, "wb") as f:
                for chunk in response.iter_content(chunk_size=8192):
                    downloaded_size += len(chunk)
                    if downloaded_size > max_size:
                        raise PdfTooLargeError(
                            f"PDF size exceeds limit ({max_size} bytes)"
                        )
                    f.write(chunk)

        with open(temp_filepath, "rb") as temp_file:
            filename = _store_content(_iter_file_chunks(temp_file), compress=True)
    finally:
        if os.path.exists(temp_filepath):
            os.remove(temp_filepath)

    # Update display name for PDF
    timestamp = formats.date_format(asset.date_created, "SHORT_DATE_FORMAT")

    asset.status = BookmarkAsset.STATUS_COMPLETE
    asset.content_type = BookmarkAsset.CONTENT_TYPE_PDF
    asset.display_name = f"PDF download from {timestamp}"
    asset.file = filename
    asset.gzip = True
    asset.save()

    asset.bookmark.latest_snapshot = asset
    asset.bookmark.date_modified = timezone.now()
    asset.bookmark.save()


def upload_snapshot(bookmark: Bookmark, html: bytes):
    asset = create_snapshot_asset(bookmark)
    filename = _store_content([html], compress=True)

    # Only save the asset if the file was written successfully
    timestamp = formats.date_format(asset.date_created, "SHORT_DATE_FORMAT")

    asset.status = BookmarkAsset.STATUS_COMPLETE
    asset.content_type = BookmarkAsset.CONTENT_TYPE_HTML
    asset.display_name = f"HTML snapshot from {timestamp}"
    asset.file = filename
    asset.gzip = True
    asset.save()

    asset.bookmark.latest_snapshot = asset
    asset.bookmark.date_modified = timezone.now()
    asset.bookmark.save()

    return asset


def upload_asset(bookmark: Bookmark, upload_file: UploadedFile):
    try:
        asset = BookmarkAsset(
            bookmark=bookmark,
            asset_type=BookmarkAsset.TYPE_UPLOAD,
            date_created=timezone.now(),
            content_type=upload_file.content_type,
            display_name=upload_file.name,
            status=BookmarkAsset.STATUS_COMPLETE,
            gzip=False,
        )

        # automatically gzip the file if it is not already gzipped
        if upload_file.content_type != "application/gzip":
            filename = _store_content(upload_file.chunks(), compress=True)
            asset.gzip = True
            asset.file = filename
        else:
            filename = _store_content(upload_file.chunks(), compress=False)
            asset.file = filename

        filepath = os.path.join(settings.LD_ASSET_FOLDER, filename)
        asset.file_size = os.path.getsize(filepath)

        asset.save()

        asset.bookmark.date_modified = timezone.now()
        asset.bookmark.save()

        logger.info(
            f"Successfully uploaded asset file. bookmark={bookmark} file={upload_file.name}"
        )
        return asset
    except Exception as e:
        logger.error(
            f"Failed to upload asset file. bookmark={bookmark} file={upload_file.name}",
            exc_info=e,
        )
        raise e


# Chunk size used when streaming asset files to clients
STREAM_CHUNK_SIZE = 64 * 1024


def open_asset_file(asset: BookmarkAsset) -> BinaryIO:
    """
    Opens the asset file for reading, transparently decompressing gzipped
    files. Raises FileNotFoundError if the file does not exist.
    """
    filepath = os.path.join(settings.LD_ASSET_FOLDER, asset.file)

    if not os.path.isfile(filepath):
        raise FileNotFoundError(filepath)

    if asset.gzip:
        return gzip.open(filepath, "rb")
    return open(filepath, "rb")  # noqa: SIM115


def stream_asset_file(asset: BookmarkAsset) -> StreamingHttpResponse:
    """
    Creates a response that streams the (decompressed) asset file content in
    fixed-size chunks. Callers can add headers to the response as needed.
    Raises FileNotFoundError if the file does not exist.

    Notes on why this is implemented this way:
    - Do not use Django's FileResponse for asset files. Under uWSGI it hands the
      file descriptor to sendfile(), which sends the raw compressed bytes for
      gzipped assets while announcing the uncompressed content length.
    - Do not pass the file object to StreamingHttpResponse directly. Iterating
      a file yields lines, which loads files without newlines (e.g. binary
      uploads) into memory as a whole.
    FileWrapper closes the underlying file when the response is closed.
    """
    file = open_asset_file(asset)
    content = FileWrapper(file, STREAM_CHUNK_SIZE)
    return StreamingHttpResponse(content, content_type=asset.content_type)


def remove_asset(asset: BookmarkAsset):
    # If this asset is the latest_snapshot for a bookmark, try to find the next most recent snapshot
    bookmark = asset.bookmark
    if bookmark and bookmark.latest_snapshot == asset:
        latest = (
            BookmarkAsset.objects.filter(
                bookmark=bookmark,
                asset_type=BookmarkAsset.TYPE_SNAPSHOT,
                status=BookmarkAsset.STATUS_COMPLETE,
            )
            .exclude(pk=asset.pk)
            .order_by("-date_created")
            .first()
        )

        bookmark.latest_snapshot = latest

    asset.delete()
    bookmark.date_modified = timezone.now()
    bookmark.save()


def _iter_file_chunks(file: BinaryIO) -> Iterator[bytes]:
    while chunk := file.read(1024 * 1024):
        yield chunk


def _store_content(chunks: Iterable[bytes], compress: bool) -> str:
    fd, temp_filepath = tempfile.mkstemp(
        prefix=".asset-", suffix=".tmp", dir=settings.LD_ASSET_FOLDER
    )
    os.close(fd)

    digest = hashlib.sha256()
    try:
        if compress:
            with gzip.open(temp_filepath, "wb", compresslevel=9) as file:
                for chunk in chunks:
                    digest.update(chunk)
                    file.write(chunk)
        else:
            with open(temp_filepath, "wb") as file:
                for chunk in chunks:
                    digest.update(chunk)
                    file.write(chunk)

        filename = f"{digest.hexdigest()}.gz" if compress else digest.hexdigest()
        filepath = os.path.join(settings.LD_ASSET_FOLDER, filename)
        with contextlib.suppress(FileExistsError):
            # Linking is atomic: concurrent writers can only publish one file
            # for a given content hash, and every published file is complete.
            os.link(temp_filepath, filepath)
        return filename
    finally:
        os.remove(temp_filepath)
