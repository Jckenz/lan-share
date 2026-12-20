import contextlib
import io
import os
import tempfile
import unittest
import zipfile
from unittest import mock

import server


class RecordingWriter:
    def __init__(self):
        self.data = bytearray()
        self.write_sizes = []

    def write(self, data):
        self.write_sizes.append(len(data))
        self.data.extend(data)


class BrokenPipeWriter:
    def write(self, data):
        raise BrokenPipeError("client disconnected")


class ServeZipTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.share_dir = self.temp_dir.name
        self.handler = server.Handler.__new__(server.Handler)
        self.handler.wfile = RecordingWriter()
        self.handler.send_response = mock.Mock()
        self.handler.send_header = mock.Mock()
        self.handler.end_headers = mock.Mock()
        self.handler.send_error = mock.Mock()
        self.created_archives = []

        self.original_tempfile = tempfile.TemporaryFile

        def tracked_tempfile(*args, **kwargs):
            archive = self.original_tempfile(*args, **kwargs)
            self.created_archives.append(archive)
            return archive

        self.tempfile_patch = mock.patch.object(
            server.tempfile, "TemporaryFile", side_effect=tracked_tempfile
        )
        self.tempfile_patch.start()
        self.addCleanup(self.tempfile_patch.stop)

        self.share_patch = mock.patch.object(server, "SHARE", self.share_dir)
        self.share_patch.start()
        self.addCleanup(self.share_patch.stop)
        self.config_patch = mock.patch.dict(
            server.CFG, {"共享开关": True, "隐藏": ["*.hidden"]}
        )
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)

    def write_file(self, name, data):
        path = os.path.join(self.share_dir, name)
        with open(path, "wb") as file:
            file.write(data)

    def test_zip_content_hidden_rules_and_chunked_response(self):
        payload = os.urandom(180000)
        self.write_file("visible.bin", payload)
        self.write_file("_private.txt", b"private")
        self.write_file("rule.hidden", b"hidden by config")

        self.handler.serve_zip("name=visible.bin&name=_private.txt&name=rule.hidden")

        self.handler.send_response.assert_called_once_with(200)
        headers = dict(call.args for call in self.handler.send_header.call_args_list)
        self.assertEqual(headers["Content-Type"], "application/zip")
        self.assertEqual(headers["Content-Length"], str(len(self.handler.wfile.data)))
        self.assertGreater(len(self.handler.wfile.write_sizes), 1)
        self.assertLessEqual(max(self.handler.wfile.write_sizes), 65536)
        with zipfile.ZipFile(io.BytesIO(self.handler.wfile.data)) as archive:
            self.assertEqual(archive.namelist(), ["visible.bin"])
            self.assertEqual(archive.read("visible.bin"), payload)
        self.assertTrue(self.created_archives[0].closed)

    def test_zip_creation_error_returns_500_and_closes_temp_file(self):
        self.write_file("visible.txt", b"data")
        with mock.patch.object(
            server.zipfile.ZipFile, "write", side_effect=OSError("read failed")
        ), contextlib.redirect_stderr(io.StringIO()):
            self.handler.serve_zip("name=visible.txt")

        self.handler.send_error.assert_called_once_with(
            500, "Unable to create ZIP archive"
        )
        self.assertTrue(self.created_archives[0].closed)

    def test_client_disconnect_closes_temp_file_without_second_response(self):
        self.write_file("visible.txt", b"data")
        self.handler.wfile = BrokenPipeWriter()
        with contextlib.redirect_stderr(io.StringIO()):
            self.handler.serve_zip("name=visible.txt")

        self.handler.send_response.assert_called_once_with(200)
        self.handler.send_error.assert_not_called()
        self.assertTrue(self.created_archives[0].closed)

    def test_no_visible_files_keeps_404_response(self):
        self.write_file("_private.txt", b"private")
        self.handler.serve_zip("name=_private.txt")

        self.handler.send_error.assert_called_once_with(404, "Not found")
        self.assertTrue(self.created_archives[0].closed)

    def test_zip_skips_symlink_resolving_outside_share(self):
        outside = os.path.join(os.path.dirname(self.share_dir), "outside.txt")
        with open(outside, "wb") as file:
            file.write(b"outside")
        try:
            os.symlink(outside, os.path.join(self.share_dir, "linked.txt"))
        except (OSError, NotImplementedError) as error:
            self.skipTest("symlink creation unavailable: %s" % error)

        self.handler.serve_zip("name=linked.txt")

        self.handler.send_error.assert_called_once_with(404, "Not found")
        self.assertTrue(self.created_archives[0].closed)


if __name__ == "__main__":
    unittest.main()
