import datetime
import gzip
import hashlib
import ipaddress
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone

from bookmarks.models import BookmarkAsset
from bookmarks.services import assets
from bookmarks.services.http_client import BlockedAddressError
from bookmarks.tests.helpers import BookmarkFactoryMixin, disable_logging


class AssetServiceTestCase(TestCase, BookmarkFactoryMixin):
    def setUp(self) -> None:
        self.setup_temp_assets_dir()
        self.get_or_create_test_user()

        self.html_content = "<html><body><h1>Hello, World!</h1></body></html>"
        self.pdf_content = b"%PDF-1.4 test pdf content"

        self.mock_singlefile_create_snapshot_patcher = mock.patch(
            "bookmarks.services.singlefile.create_snapshot",
        )
        self.mock_singlefile_create_snapshot = (
            self.mock_singlefile_create_snapshot_patcher.start()
        )
        self.mock_singlefile_create_snapshot.side_effect = lambda url, filepath: (
            Path(filepath).write_text(self.html_content)
        )

        # Mock detect_content_type to return text/html by default
        self.mock_detect_content_type_patcher = mock.patch(
            "bookmarks.services.assets.detect_content_type",
        )
        self.mock_detect_content_type = self.mock_detect_content_type_patcher.start()
        self.mock_detect_content_type.return_value = "text/html"

        # Mock is_pdf_content_type to return False by default
        self.mock_is_pdf_content_type_patcher = mock.patch(
            "bookmarks.services.assets.is_pdf_content_type",
        )
        self.mock_is_pdf_content_type = self.mock_is_pdf_content_type_patcher.start()
        self.mock_is_pdf_content_type.return_value = False

    def tearDown(self) -> None:
        self.mock_singlefile_create_snapshot_patcher.stop()
        self.mock_detect_content_type_patcher.stop()
        self.mock_is_pdf_content_type_patcher.stop()

    def get_saved_snapshot_file(self):
        # look up first file in the asset folder
        files = os.listdir(self.assets_dir)
        if files:
            return files[0]

    def get_content_filename(self, content: bytes | str, compress: bool = True):
        if isinstance(content, str):
            content = content.encode()
        digest = hashlib.sha256(content).hexdigest()
        return f"{digest}.gz" if compress else digest

    def create_mock_pdf_response(self, content=None, content_length=None):
        if content is None:
            content = self.pdf_content
        mock_response = mock.Mock()
        mock_response.status_code = 200
        mock_response.headers = {"Content-Type": "application/pdf"}
        if content_length is not None:
            mock_response.headers["Content-Length"] = str(content_length)
        mock_response.iter_content = mock.Mock(return_value=[content])
        mock_response.raise_for_status = mock.Mock()
        mock_response.__enter__ = mock.Mock(return_value=mock_response)
        mock_response.__exit__ = mock.Mock(return_value=False)
        return mock_response

    def test_create_snapshot_asset(self):
        bookmark = self.setup_bookmark()

        asset = assets.create_snapshot_asset(bookmark)

        self.assertIsNotNone(asset)
        self.assertEqual(asset.bookmark, bookmark)
        self.assertEqual(asset.asset_type, BookmarkAsset.TYPE_SNAPSHOT)
        self.assertEqual(asset.content_type, "")
        self.assertEqual(asset.display_name, "New snapshot")
        self.assertEqual(asset.status, BookmarkAsset.STATUS_PENDING)

        # asset is not saved to the database
        self.assertIsNone(asset.id)

    def test_create_snapshot(self):
        initial_modified = timezone.datetime(2025, 1, 1, 0, 0, 0, tzinfo=datetime.UTC)
        bookmark = self.setup_bookmark(
            url="https://example.com", modified=initial_modified
        )
        asset = assets.create_snapshot_asset(bookmark)
        asset.save()
        asset.date_created = timezone.datetime(
            2023, 8, 11, 21, 45, 11, tzinfo=datetime.UTC
        )

        assets.create_snapshot(asset)

        expected_filename = self.get_content_filename(self.html_content)
        expected_filepath = os.path.join(self.assets_dir, expected_filename)

        # should call singlefile.create_snapshot with a temporary file
        self.mock_singlefile_create_snapshot.assert_called_once()
        snapshot_url, temp_filepath = (
            self.mock_singlefile_create_snapshot.call_args.args
        )
        self.assertEqual(snapshot_url, "https://example.com")
        self.assertEqual(os.path.dirname(temp_filepath), self.assets_dir)

        # should create gzip file in asset folder
        self.assertTrue(os.path.exists(expected_filepath))

        # gzip file should contain the correct content
        with gzip.open(expected_filepath, "rb") as gz_file:
            self.assertEqual(gz_file.read().decode(), self.html_content)

        # should remove temporary file
        self.assertFalse(os.path.exists(temp_filepath))

        # should update asset status and file
        asset.refresh_from_db()
        self.assertEqual(asset.status, BookmarkAsset.STATUS_COMPLETE)
        self.assertEqual(asset.content_type, BookmarkAsset.CONTENT_TYPE_HTML)
        self.assertIn("HTML snapshot from", asset.display_name)
        self.assertEqual(asset.file, expected_filename)
        self.assertTrue(asset.gzip)

        # should update bookmark modified date
        bookmark.refresh_from_db()

    def test_create_snapshot_failure(self):
        bookmark = self.setup_bookmark(url="https://example.com")
        asset = assets.create_snapshot_asset(bookmark)
        asset.save()

        self.mock_singlefile_create_snapshot.side_effect = RuntimeError(
            "Snapshot failed"
        )

        with self.assertRaises(RuntimeError):
            assets.create_snapshot(asset)

        asset.refresh_from_db()
        self.assertEqual(asset.status, BookmarkAsset.STATUS_FAILURE)

    def test_create_snapshot_uses_content_addressed_file_name(self):
        long_url = "http://" + "a" * 300 + ".com"
        bookmark = self.setup_bookmark(url=long_url)

        asset = assets.create_snapshot_asset(bookmark)
        asset.save()
        assets.create_snapshot(asset)

        saved_file = self.get_saved_snapshot_file()

        self.assertEqual(saved_file, self.get_content_filename(self.html_content))

    def test_create_pdf_snapshot(self):
        bookmark = self.setup_bookmark(url="https://example.com/doc.pdf")
        asset = assets.create_snapshot_asset(bookmark)
        asset.save()
        asset.date_created = timezone.datetime(
            2023, 8, 11, 21, 45, 11, tzinfo=datetime.UTC
        )

        self.mock_detect_content_type.return_value = "application/pdf"
        self.mock_is_pdf_content_type.return_value = True

        with mock.patch("bookmarks.services.http_client.get") as mock_get:
            mock_get.return_value = self.create_mock_pdf_response()
            assets.create_snapshot(asset)

        expected_filename = self.get_content_filename(self.pdf_content)
        expected_filepath = os.path.join(self.assets_dir, expected_filename)

        # should create gzip file in asset folder
        self.assertTrue(os.path.exists(expected_filepath))

        # gzip file should contain the correct content
        with gzip.open(expected_filepath, "rb") as gz_file:
            self.assertEqual(gz_file.read(), self.pdf_content)

        # should update asset status and file
        asset.refresh_from_db()
        self.assertEqual(asset.status, BookmarkAsset.STATUS_COMPLETE)
        self.assertEqual(asset.file, expected_filename)
        self.assertEqual(asset.content_type, BookmarkAsset.CONTENT_TYPE_PDF)
        self.assertIn("PDF download from", asset.display_name)
        self.assertTrue(asset.gzip)

        # should update bookmark
        bookmark.refresh_from_db()
        self.assertEqual(bookmark.latest_snapshot, asset)

    def test_create_snapshot_falls_back_to_singlefile_when_detection_fails(self):
        bookmark = self.setup_bookmark(url="https://example.com")
        asset = assets.create_snapshot_asset(bookmark)
        asset.save()

        self.mock_detect_content_type.return_value = None  # Detection failed

        assets.create_snapshot(asset)

        asset.refresh_from_db()
        self.assertEqual(asset.status, BookmarkAsset.STATUS_COMPLETE)
        self.assertEqual(asset.content_type, BookmarkAsset.CONTENT_TYPE_HTML)
        self.mock_singlefile_create_snapshot.assert_called()

    @override_settings(LD_SNAPSHOT_PDF_MAX_SIZE=100)
    def test_create_pdf_snapshot_fails_when_content_length_exceeds_limit(self):
        bookmark = self.setup_bookmark(url="https://example.com/doc.pdf")
        asset = assets.create_snapshot_asset(bookmark)
        asset.save()

        self.mock_detect_content_type.return_value = "application/pdf"
        self.mock_is_pdf_content_type.return_value = True

        with mock.patch("bookmarks.services.http_client.get") as mock_get:
            mock_get.return_value = self.create_mock_pdf_response(
                content_length=1000  # Exceeds 100 byte limit
            )

            with self.assertRaises(assets.PdfTooLargeError):
                assets.create_snapshot(asset)

        asset.refresh_from_db()
        self.assertEqual(asset.status, BookmarkAsset.STATUS_FAILURE)

    @override_settings(LD_SNAPSHOT_PDF_MAX_SIZE=100)
    def test_create_pdf_snapshot_fails_when_download_exceeds_limit(self):
        bookmark = self.setup_bookmark(url="https://example.com/doc.pdf")
        asset = assets.create_snapshot_asset(bookmark)
        asset.save()

        large_content = b"x" * 150  # Exceeds 100 byte limit

        self.mock_detect_content_type.return_value = "application/pdf"
        self.mock_is_pdf_content_type.return_value = True

        with mock.patch("bookmarks.services.http_client.get") as mock_get:
            # Response without Content-Length header, will fail during streaming
            mock_get.return_value = self.create_mock_pdf_response(content=large_content)

            with self.assertRaises(assets.PdfTooLargeError):
                assets.create_snapshot(asset)

        asset.refresh_from_db()
        self.assertEqual(asset.status, BookmarkAsset.STATUS_FAILURE)

    def test_create_pdf_snapshot_failure(self):
        bookmark = self.setup_bookmark(url="https://example.com/doc.pdf")
        asset = assets.create_snapshot_asset(bookmark)
        asset.save()

        self.mock_detect_content_type.return_value = "application/pdf"
        self.mock_is_pdf_content_type.return_value = True

        with mock.patch("bookmarks.services.http_client.get") as mock_get:
            import requests

            mock_get.side_effect = requests.RequestException("Download failed")

            with self.assertRaises(requests.RequestException):
                assets.create_snapshot(asset)

        asset.refresh_from_db()
        self.assertEqual(asset.status, BookmarkAsset.STATUS_FAILURE)

    def test_create_snapshot_fails_for_blocked_address(self):
        bookmark = self.setup_bookmark(url="http://nas.local")
        asset = assets.create_snapshot_asset(bookmark)
        asset.save()

        self.mock_detect_content_type.side_effect = BlockedAddressError(
            "nas.local", ipaddress.ip_address("192.168.1.20")
        )

        with (
            mock.patch("bookmarks.services.http_client.get") as mock_get,
            self.assertRaises(BlockedAddressError),
        ):
            assets.create_snapshot(asset)

        # should neither download a PDF nor create an HTML snapshot
        mock_get.assert_not_called()
        self.mock_singlefile_create_snapshot.assert_not_called()

        asset.refresh_from_db()
        self.assertEqual(asset.status, BookmarkAsset.STATUS_FAILURE)

    def test_open_asset_file(self):
        bookmark = self.setup_bookmark()
        asset = self.setup_asset(bookmark=bookmark, file="plain.html")
        self.setup_asset_file(asset, "<p>plain content</p>")

        with assets.open_asset_file(asset) as file:
            self.assertEqual(file.read(), b"<p>plain content</p>")

    def test_open_asset_file_gzip(self):
        bookmark = self.setup_bookmark()
        asset = self.setup_asset(bookmark=bookmark, file="gzipped.html.gz", gzip=True)
        self.setup_asset_file(asset, "<p>gzipped content</p>")

        with assets.open_asset_file(asset) as file:
            self.assertEqual(file.read(), b"<p>gzipped content</p>")

    def test_open_asset_file_missing_file(self):
        bookmark = self.setup_bookmark()
        asset = self.setup_asset(bookmark=bookmark, file="missing.html")

        with self.assertRaises(FileNotFoundError):
            assets.open_asset_file(asset)

    def test_stream_asset_file(self):
        bookmark = self.setup_bookmark()
        asset = self.setup_asset(
            bookmark=bookmark, file="plain.html", content_type="text/html"
        )
        self.setup_asset_file(asset, "<p>plain content</p>")

        response = assets.stream_asset_file(asset)

        self.assertTrue(response.streaming)
        self.assertEqual(response["Content-Type"], "text/html")
        self.assertEqual(b"".join(response.streaming_content), b"<p>plain content</p>")

    def test_stream_asset_file_in_chunks(self):
        # Iterating a file object yields lines, which would load a file without
        # newlines into memory as a whole. Verify content is streamed in chunks.
        bookmark = self.setup_bookmark()
        asset = self.setup_asset(bookmark=bookmark, file="plain.bin")
        content = "\0" * (assets.STREAM_CHUNK_SIZE * 5)
        self.setup_asset_file(asset, content)

        response = assets.stream_asset_file(asset)

        chunks = list(response.streaming_content)
        self.assertGreater(len(chunks), 1)
        self.assertLessEqual(
            max(len(chunk) for chunk in chunks), assets.STREAM_CHUNK_SIZE
        )
        self.assertEqual(b"".join(chunks), content.encode())

    def test_stream_asset_file_gzip_in_chunks(self):
        bookmark = self.setup_bookmark()
        asset = self.setup_asset(bookmark=bookmark, file="gzipped.bin.gz", gzip=True)
        content = "\0" * (assets.STREAM_CHUNK_SIZE * 5)
        self.setup_asset_file(asset, content)

        response = assets.stream_asset_file(asset)

        chunks = list(response.streaming_content)
        self.assertGreater(len(chunks), 1)
        self.assertLessEqual(
            max(len(chunk) for chunk in chunks), assets.STREAM_CHUNK_SIZE
        )
        self.assertEqual(b"".join(chunks), content.encode())

    def test_stream_asset_file_closes_file_with_response(self):
        bookmark = self.setup_bookmark()
        asset = self.setup_asset(bookmark=bookmark, file="plain.html")
        self.setup_asset_file(asset, "<p>plain content</p>")
        file = assets.open_asset_file(asset)

        with mock.patch.object(assets, "open_asset_file", return_value=file):
            response = assets.stream_asset_file(asset)
        list(response.streaming_content)
        self.assertFalse(file.closed)

        response.close()
        self.assertTrue(file.closed)

    def test_stream_asset_file_missing_file(self):
        bookmark = self.setup_bookmark()
        asset = self.setup_asset(bookmark=bookmark, file="missing.html")

        with self.assertRaises(FileNotFoundError):
            assets.stream_asset_file(asset)

    def test_upload_snapshot(self):
        initial_modified = timezone.datetime(2025, 1, 1, 0, 0, 0, tzinfo=datetime.UTC)
        bookmark = self.setup_bookmark(
            url="https://example.com", modified=initial_modified
        )
        asset = assets.upload_snapshot(bookmark, self.html_content.encode())

        # should create gzip file in asset folder
        saved_file_name = self.get_saved_snapshot_file()
        self.assertIsNotNone(saved_file_name)

        # file is named after its content
        self.assertEqual(saved_file_name, self.get_content_filename(self.html_content))

        # gzip file should contain the correct content
        with gzip.open(os.path.join(self.assets_dir, saved_file_name), "rb") as gz_file:
            self.assertEqual(gz_file.read().decode(), self.html_content)

        # should create asset
        self.assertIsNotNone(asset.id)
        self.assertEqual(asset.bookmark, bookmark)
        self.assertEqual(asset.asset_type, BookmarkAsset.TYPE_SNAPSHOT)
        self.assertEqual(asset.content_type, BookmarkAsset.CONTENT_TYPE_HTML)
        self.assertIn("HTML snapshot from", asset.display_name)
        self.assertEqual(asset.status, BookmarkAsset.STATUS_COMPLETE)
        self.assertEqual(asset.file, saved_file_name)
        self.assertTrue(asset.gzip)

        # should update bookmark modified date
        bookmark.refresh_from_db()
        self.assertGreater(bookmark.date_modified, initial_modified)

    def test_upload_snapshot_failure(self):
        bookmark = self.setup_bookmark(url="https://example.com")

        # make gzip.open raise an exception
        with mock.patch("gzip.open") as mock_gzip_open:
            mock_gzip_open.side_effect = OSError("File operation failed")

            with self.assertRaises(OSError):
                assets.upload_snapshot(bookmark, b"invalid content")

        # asset is not saved to the database
        self.assertIsNone(BookmarkAsset.objects.first())

    def test_upload_snapshot_uses_content_addressed_file_name(self):
        long_url = "http://" + "a" * 300 + ".com"
        bookmark = self.setup_bookmark(url=long_url)

        assets.upload_snapshot(bookmark, self.html_content.encode())

        saved_file = self.get_saved_snapshot_file()

        self.assertEqual(saved_file, self.get_content_filename(self.html_content))

    @disable_logging
    def test_upload_asset(self):
        initial_modified = timezone.datetime(2025, 1, 1, 0, 0, 0, tzinfo=datetime.UTC)
        bookmark = self.setup_bookmark(modified=initial_modified)
        file_content = b"test content"
        upload_file = SimpleUploadedFile(
            "test_file.txt", file_content, content_type="text/plain"
        )

        asset = assets.upload_asset(bookmark, upload_file)

        # should create file in asset folder
        saved_file_name = self.get_saved_snapshot_file()
        self.assertIsNotNone(upload_file)

        # file is named after its content
        self.assertEqual(saved_file_name, self.get_content_filename(file_content))

        # file should contain the correct content
        self.assertEqual(self.read_asset_file(asset), file_content)

        # should create asset
        self.assertIsNotNone(asset.id)
        self.assertEqual(asset.bookmark, bookmark)
        self.assertEqual(asset.asset_type, BookmarkAsset.TYPE_UPLOAD)
        self.assertEqual(asset.content_type, upload_file.content_type)
        self.assertEqual(asset.display_name, upload_file.name)
        self.assertEqual(asset.status, BookmarkAsset.STATUS_COMPLETE)
        self.assertEqual(asset.file, saved_file_name)
        self.assertEqual(asset.file_size, self.get_asset_filesize(asset))
        self.assertTrue(asset.gzip)

        # should update bookmark modified date
        bookmark.refresh_from_db()
        self.assertGreater(bookmark.date_modified, initial_modified)

    @disable_logging
    def test_upload_gzip_asset(self):
        initial_modified = timezone.datetime(2025, 1, 1, 0, 0, 0, tzinfo=datetime.UTC)
        bookmark = self.setup_bookmark(modified=initial_modified)
        file_content = gzip.compress(b"<html>test content</html>")
        upload_file = SimpleUploadedFile(
            "test_file.html.gz", file_content, content_type="application/gzip"
        )

        asset = assets.upload_asset(bookmark, upload_file)

        # should create file in asset folder
        saved_file_name = self.get_saved_snapshot_file()
        self.assertIsNotNone(upload_file)

        # already-gzipped uploads are stored as-is and named after those bytes
        self.assertEqual(
            saved_file_name,
            self.get_content_filename(file_content, compress=False),
        )

        # file should contain the correct content
        self.assertEqual(self.read_asset_file(asset), file_content)

        # should create asset
        self.assertIsNotNone(asset.id)
        self.assertEqual(asset.bookmark, bookmark)
        self.assertEqual(asset.asset_type, BookmarkAsset.TYPE_UPLOAD)
        self.assertEqual(asset.content_type, "application/gzip")
        self.assertEqual(asset.display_name, upload_file.name)
        self.assertEqual(asset.status, BookmarkAsset.STATUS_COMPLETE)
        self.assertEqual(asset.file, saved_file_name)
        self.assertEqual(asset.file_size, len(file_content))
        self.assertFalse(asset.gzip)

        # should update bookmark modified date
        bookmark.refresh_from_db()
        self.assertGreater(bookmark.date_modified, initial_modified)

    @disable_logging
    def test_upload_asset_uses_content_addressed_file_name(self):
        long_file_name = "a" * 300 + ".txt"
        bookmark = self.setup_bookmark()

        file_content = b"test content"
        upload_file = SimpleUploadedFile(
            long_file_name, file_content, content_type="text/plain"
        )

        assets.upload_asset(bookmark, upload_file)

        saved_file = self.get_saved_snapshot_file()

        self.assertEqual(saved_file, self.get_content_filename(file_content))

    @disable_logging
    def test_upload_asset_with_non_ascii_file_name(self):
        bookmark = self.setup_bookmark()
        file_content = b"test content"
        upload_file = SimpleUploadedFile(
            "explodér.html", file_content, content_type="text/html"
        )

        asset = assets.upload_asset(bookmark, upload_file)

        # on-disk file name must be ASCII-safe so it can be written regardless
        # of the filesystem encoding / locale
        saved_file_name = self.get_saved_snapshot_file()
        self.assertEqual(saved_file_name, self.get_content_filename(file_content))

        # display name keeps the original file name with non-ASCII characters
        self.assertEqual(asset.display_name, "explodér.html")
        self.assertEqual(asset.file, saved_file_name)

    def test_upload_snapshot_deduplicates_identical_content(self):
        bookmark1 = self.setup_bookmark(url="https://example.com/one")
        bookmark2 = self.setup_bookmark(url="https://example.com/two")
        content = self.html_content.encode()

        asset1 = assets.upload_snapshot(bookmark1, content)
        asset2 = assets.upload_snapshot(bookmark2, content)

        self.assertEqual(asset1.file, asset2.file)
        self.assertEqual(os.listdir(self.assets_dir), [asset1.file])
        self.assertEqual(self.read_asset_file(asset1), content)
        self.assertEqual(self.read_asset_file(asset2), content)

    def test_create_snapshot_deduplicates_identical_content(self):
        bookmark = self.setup_bookmark(url="https://example.com")
        asset1 = assets.create_snapshot_asset(bookmark)
        asset1.save()
        asset2 = assets.create_snapshot_asset(bookmark)
        asset2.save()

        assets.create_snapshot(asset1)
        assets.create_snapshot(asset2)

        asset1.refresh_from_db()
        asset2.refresh_from_db()
        self.assertEqual(asset1.file, asset2.file)
        self.assertEqual(os.listdir(self.assets_dir), [asset1.file])

    @disable_logging
    def test_upload_asset_deduplicates_identical_content(self):
        bookmark1 = self.setup_bookmark()
        bookmark2 = self.setup_bookmark()
        content = b"identical upload content"

        asset1 = assets.upload_asset(
            bookmark1,
            SimpleUploadedFile("first.txt", content, content_type="text/plain"),
        )
        asset2 = assets.upload_asset(
            bookmark2,
            SimpleUploadedFile("second.txt", content, content_type="text/plain"),
        )

        self.assertEqual(asset1.file, asset2.file)
        self.assertEqual(os.listdir(self.assets_dir), [asset1.file])
        self.assertEqual(self.read_asset_file(asset1), content)
        self.assertEqual(self.read_asset_file(asset2), content)

    @disable_logging
    def test_remove_asset_keeps_shared_file_until_last_reference(self):
        bookmark1 = self.setup_bookmark()
        bookmark2 = self.setup_bookmark()
        content = b"shared content"
        asset1 = assets.upload_asset(
            bookmark1,
            SimpleUploadedFile("first.txt", content, content_type="text/plain"),
        )
        asset2 = assets.upload_asset(
            bookmark2,
            SimpleUploadedFile("second.txt", content, content_type="text/plain"),
        )
        filepath = os.path.join(self.assets_dir, asset1.file)

        assets.remove_asset(asset1)
        self.assertTrue(os.path.exists(filepath))

        assets.remove_asset(asset2)
        self.assertFalse(os.path.exists(filepath))

    def test_store_content_concurrently_publishes_single_file(self):
        content = b"<html>concurrent content</html>"

        with ThreadPoolExecutor(max_workers=8) as executor:
            filenames = list(
                executor.map(
                    lambda _: assets._store_content([content], compress=True),
                    range(16),
                )
            )

        self.assertEqual(len(set(filenames)), 1)
        self.assertEqual(os.listdir(self.assets_dir), [filenames[0]])
        with gzip.open(os.path.join(self.assets_dir, filenames[0]), "rb") as file:
            self.assertEqual(file.read(), content)

    @disable_logging
    def test_upload_asset_failure(self):
        bookmark = self.setup_bookmark()
        upload_file = SimpleUploadedFile("test_file.txt", b"test content")

        # make open raise an exception
        with mock.patch("builtins.open") as mock_open:
            mock_open.side_effect = OSError("File operation failed")

            with self.assertRaises(OSError):
                assets.upload_asset(bookmark, upload_file)

        # asset is not saved to the database
        self.assertIsNone(BookmarkAsset.objects.first())

    def test_create_snapshot_updates_bookmark_latest_snapshot(self):
        bookmark = self.setup_bookmark(url="https://example.com")
        first_asset = assets.create_snapshot_asset(bookmark)
        first_asset.save()

        assets.create_snapshot(first_asset)
        bookmark.refresh_from_db()

        self.assertEqual(bookmark.latest_snapshot, first_asset)

        second_asset = assets.create_snapshot_asset(bookmark)
        second_asset.save()

        assets.create_snapshot(second_asset)
        bookmark.refresh_from_db()

        self.assertEqual(bookmark.latest_snapshot, second_asset)

    def test_upload_snapshot_updates_bookmark_latest_snapshot(self):
        bookmark = self.setup_bookmark(url="https://example.com")

        first_asset = assets.upload_snapshot(bookmark, self.html_content.encode())

        bookmark.refresh_from_db()
        self.assertEqual(bookmark.latest_snapshot, first_asset)

        second_asset = assets.upload_snapshot(bookmark, self.html_content.encode())

        bookmark.refresh_from_db()
        self.assertEqual(bookmark.latest_snapshot, second_asset)
        self.assertNotEqual(bookmark.latest_snapshot, first_asset)

    def test_create_snapshot_failure_does_not_update_latest_snapshot(self):
        # Create a bookmark with an existing latest_snapshot
        bookmark = self.setup_bookmark(url="https://example.com")
        initial_snapshot = assets.upload_snapshot(bookmark, self.html_content.encode())
        bookmark.refresh_from_db()
        self.assertEqual(bookmark.latest_snapshot, initial_snapshot)

        # Create a new snapshot asset that will fail
        failing_asset = assets.create_snapshot_asset(bookmark)
        failing_asset.save()

        # Make the snapshot creation fail
        self.mock_singlefile_create_snapshot.side_effect = RuntimeError(
            "Snapshot creation failed"
        )

        # Attempt to create a snapshot (which will fail)
        with self.assertRaises(RuntimeError):
            assets.create_snapshot(failing_asset)

        # Verify that the bookmark's latest_snapshot is still the initial snapshot
        bookmark.refresh_from_db()
        self.assertEqual(bookmark.latest_snapshot, initial_snapshot)

    def test_upload_snapshot_failure_does_not_update_latest_snapshot(self):
        # Create a bookmark with an existing latest_snapshot
        bookmark = self.setup_bookmark(url="https://example.com")
        initial_snapshot = assets.upload_snapshot(bookmark, self.html_content.encode())
        bookmark.refresh_from_db()
        self.assertEqual(bookmark.latest_snapshot, initial_snapshot)

        # Make the gzip.open function fail
        with mock.patch("gzip.open") as mock_gzip_open:
            mock_gzip_open.side_effect = OSError("Upload failed")

            # Attempt to upload a snapshot (which will fail)
            with self.assertRaises(OSError):
                assets.upload_snapshot(bookmark, b"New content")

        # Verify that the bookmark's latest_snapshot is still the initial snapshot
        bookmark.refresh_from_db()
        self.assertEqual(bookmark.latest_snapshot, initial_snapshot)

    def test_remove_latest_snapshot_updates_bookmark(self):
        # Create a bookmark with multiple snapshots
        bookmark = self.setup_bookmark()

        # Create base time (1 hour ago)
        base_time = timezone.now() - timedelta(hours=1)

        # Create three snapshots with explicitly different dates
        old_asset = self.setup_asset(
            bookmark=bookmark,
            asset_type=BookmarkAsset.TYPE_SNAPSHOT,
            status=BookmarkAsset.STATUS_COMPLETE,
            file="old_snapshot.html.gz",
            date_created=base_time,
        )
        self.setup_asset_file(old_asset)

        middle_asset = self.setup_asset(
            bookmark=bookmark,
            asset_type=BookmarkAsset.TYPE_SNAPSHOT,
            status=BookmarkAsset.STATUS_COMPLETE,
            file="middle_snapshot.html.gz",
            date_created=base_time + timedelta(minutes=30),
        )
        self.setup_asset_file(middle_asset)

        latest_asset = self.setup_asset(
            bookmark=bookmark,
            asset_type=BookmarkAsset.TYPE_SNAPSHOT,
            status=BookmarkAsset.STATUS_COMPLETE,
            file="latest_snapshot.html.gz",
            date_created=base_time + timedelta(minutes=60),
        )
        self.setup_asset_file(latest_asset)

        # Set the latest asset as the bookmark's latest_snapshot
        bookmark.latest_snapshot = latest_asset
        bookmark.save()

        # Delete the latest snapshot
        assets.remove_asset(latest_asset)
        bookmark.refresh_from_db()

        # Verify that middle_asset is now the latest_snapshot
        self.assertEqual(bookmark.latest_snapshot, middle_asset)

        # Delete the middle snapshot
        assets.remove_asset(middle_asset)
        bookmark.refresh_from_db()

        # Verify that old_asset is now the latest_snapshot
        self.assertEqual(bookmark.latest_snapshot, old_asset)

        # Delete the last snapshot
        assets.remove_asset(old_asset)
        bookmark.refresh_from_db()

        # Verify that latest_snapshot is now None
        self.assertIsNone(bookmark.latest_snapshot)

    def test_remove_non_latest_snapshot_does_not_affect_bookmark(self):
        # Create a bookmark with multiple snapshots
        bookmark = self.setup_bookmark()

        # Create base time (1 hour ago)
        base_time = timezone.now() - timedelta(hours=1)

        # Create two snapshots with explicitly different dates
        old_asset = self.setup_asset(
            bookmark=bookmark,
            asset_type=BookmarkAsset.TYPE_SNAPSHOT,
            status=BookmarkAsset.STATUS_COMPLETE,
            file="old_snapshot.html.gz",
            date_created=base_time,
        )
        self.setup_asset_file(old_asset)

        latest_asset = self.setup_asset(
            bookmark=bookmark,
            asset_type=BookmarkAsset.TYPE_SNAPSHOT,
            status=BookmarkAsset.STATUS_COMPLETE,
            file="latest_snapshot.html.gz",
            date_created=base_time + timedelta(minutes=30),
        )
        self.setup_asset_file(latest_asset)

        # Set the latest asset as the bookmark's latest_snapshot
        bookmark.latest_snapshot = latest_asset
        bookmark.save()

        # Delete the old snapshot (not the latest)
        assets.remove_asset(old_asset)
        bookmark.refresh_from_db()

        # Verify that latest_snapshot hasn't changed
        self.assertEqual(bookmark.latest_snapshot, latest_asset)

    @disable_logging
    def test_remove_asset(self):
        initial_modified = timezone.datetime(2025, 1, 1, 0, 0, 0, tzinfo=datetime.UTC)
        bookmark = self.setup_bookmark(modified=initial_modified)
        file_content = b"test content for removal"
        upload_file = SimpleUploadedFile(
            "test_remove_file.txt", file_content, content_type="text/plain"
        )

        asset = assets.upload_asset(bookmark, upload_file)
        asset_filepath = os.path.join(self.assets_dir, asset.file)

        # Verify asset and file exist
        self.assertTrue(BookmarkAsset.objects.filter(id=asset.id).exists())
        self.assertTrue(os.path.exists(asset_filepath))

        bookmark.date_modified = initial_modified
        bookmark.save()

        # Remove the asset
        assets.remove_asset(asset)

        # Verify asset is removed from DB
        self.assertFalse(BookmarkAsset.objects.filter(id=asset.id).exists())
        # Verify file is removed from disk
        self.assertFalse(os.path.exists(asset_filepath))

        # Verify bookmark modified date is updated
        bookmark.refresh_from_db()
        self.assertGreater(bookmark.date_modified, initial_modified)
