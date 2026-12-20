import contextlib
import http.client
import os
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

import server


class BrokenPipeWriter:
    def write(self, data):
        raise BrokenPipeError("client disconnected")


class RecordingWriter:
    def __init__(self):
        self.data = bytearray()
        self.write_sizes = []

    def write(self, data):
        self.write_sizes.append(len(data))
        self.data.extend(data)


class RangeDownloadTests(unittest.TestCase):
    payload = b"0123456789"

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.share_dir = os.path.join(self.temp_dir.name, "share")
        self.inbox_dir = os.path.join(self.temp_dir.name, "inbox")
        os.makedirs(self.share_dir)
        os.makedirs(self.inbox_dir)
        self.share_patch = mock.patch.object(server, "SHARE", self.share_dir)
        self.inbox_patch = mock.patch.object(server, "INBOX", self.inbox_dir)
        self.config_patch = mock.patch.dict(
            server.CFG, {"共享开关": True, "隐藏": ["*.secret"]}
        )
        self.refresh_patch = mock.patch.object(server, "refresh_config")
        for patcher in (
            self.share_patch,
            self.inbox_patch,
            self.config_patch,
            self.refresh_patch,
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        with open(os.path.join(self.share_dir, "file.txt"), "wb") as stream:
            stream.write(self.payload)
        with open(os.path.join(self.share_dir, "private.secret"), "wb") as stream:
            stream.write(self.payload)
        with open(os.path.join(self.inbox_dir, "file.txt"), "wb") as stream:
            stream.write(self.payload)

        self.httpd = server.http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), server.Handler
        )
        self.thread = threading.Thread(target=self.httpd.serve_forever)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.base_url = self.httpd.server_address

    def stop_server(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join()

    def request(self, path, headers=None):
        connection = http.client.HTTPConnection(*self.base_url)
        try:
            connection.request("GET", path, headers=headers or {})
            response = connection.getresponse()
            body = response.read()
            return response.status, response.getheaders(), body
        finally:
            connection.close()

    def header_map(self, headers):
        return {name.lower(): value for name, value in headers}

    def test_regular_download_without_range_keeps_full_response(self):
        status, headers, body = self.request("/file.txt")
        headers = self.header_map(headers)
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/plain")
        self.assertEqual(headers["content-length"], str(len(self.payload)))
        self.assertEqual(body, self.payload)

    def test_regular_download_supports_full_open_and_suffix_ranges(self):
        cases = (
            ("bytes=0-9", 0, 9),
            ("bytes=3-", 3, 9),
            ("bytes=-4", 6, 9),
            ("bytes=4-99", 4, 9),
        )
        for value, start, end in cases:
            with self.subTest(range=value):
                status, raw_headers, body = self.request(
                    "/file.txt", {"Range": value}
                )
                headers = self.header_map(raw_headers)
                self.assertEqual(status, 206)
                self.assertEqual(headers["content-type"], "text/plain")
                self.assertEqual(headers["accept-ranges"], "bytes")
                self.assertEqual(
                    headers["content-range"],
                    "bytes %d-%d/%d" % (start, end, len(self.payload)),
                )
                self.assertEqual(
                    headers["content-length"], str(end - start + 1)
                )
                self.assertEqual(body, self.payload[start : end + 1])

    def test_invalid_and_multiple_ranges_return_416(self):
        for value in (
            "",
            "bytes=10-",
            "bytes=8-3",
            "bytes=-0",
            "bytes=x-y",
            "items=0-1",
            "bytes=0-1,4-5",
        ):
            with self.subTest(range=value):
                status, raw_headers, body = self.request(
                    "/file.txt", {"Range": value}
                )
                headers = self.header_map(raw_headers)
                self.assertEqual(status, 416)
                self.assertEqual(headers["content-range"], "bytes */10")
                self.assertEqual(headers["content-length"], "0")
                self.assertEqual(body, b"")

    def test_repeated_range_headers_are_rejected(self):
        connection = http.client.HTTPConnection(*self.base_url)
        try:
            connection.putrequest("GET", "/file.txt")
            connection.putheader("Range", "bytes=0-1")
            connection.putheader("Range", "bytes=2-3")
            connection.endheaders()
            response = connection.getresponse()
            body = response.read()
            self.assertEqual(response.status, 416)
            self.assertEqual(response.getheader("Content-Range"), "bytes */10")
            self.assertEqual(body, b"")
        finally:
            connection.close()

    def test_hidden_file_remains_unavailable_with_range(self):
        status, _, _ = self.request("/private.secret", {"Range": "bytes=0-1"})
        self.assertEqual(status, 404)

    def test_shared_download_cannot_escape_its_directory(self):
        outside = os.path.join(self.temp_dir.name, "outside.txt")
        with open(outside, "wb") as stream:
            stream.write(self.payload)
        status, _, _ = self.request(
            "/%2e%2e/outside.txt", {"Range": "bytes=0-1"}
        )
        self.assertEqual(status, 404)

    def test_shared_symlink_cannot_escape_for_full_or_range_downloads(self):
        outside = os.path.join(self.temp_dir.name, "outside.txt")
        link = os.path.join(self.share_dir, "linked.txt")
        with open(outside, "wb") as stream:
            stream.write(self.payload)
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError) as error:
            self.skipTest("symlink creation unavailable: %s" % error)

        for headers in ({}, {"Range": "bytes=0-1"}):
            with self.subTest(headers=headers):
                status, _, _ = self.request("/linked.txt", headers)
                self.assertEqual(status, 404)

    def test_empty_file_range_is_unsatisfiable(self):
        with open(os.path.join(self.share_dir, "empty.bin"), "wb"):
            pass
        status, raw_headers, body = self.request(
            "/empty.bin", {"Range": "bytes=0-"}
        )
        headers = dict(raw_headers)
        self.assertEqual(status, 416)
        self.assertEqual(headers["Content-Range"], "bytes */0")
        self.assertEqual(headers["Content-Length"], "0")
        self.assertEqual(body, b"")

    def test_conditional_304_without_range_is_unchanged(self):
        status, headers, _ = self.request("/file.txt")
        self.assertEqual(status, 200)
        last_modified = self.header_map(headers)["last-modified"]
        status, _, body = self.request(
            "/file.txt", {"If-Modified-Since": last_modified}
        )
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")

    def test_inbox_download_supports_range_and_full_download(self):
        path = "/inbox/download?name=" + urllib.parse.quote("file.txt")
        status, headers, body = self.request(path)
        headers = self.header_map(headers)
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/plain")
        self.assertEqual(headers["content-length"], str(len(self.payload)))
        self.assertEqual(body, self.payload)

        status, raw_headers, body = self.request(path, {"Range": "bytes=2-5"})
        headers = self.header_map(raw_headers)
        self.assertEqual(status, 206)
        self.assertEqual(headers["accept-ranges"], "bytes")
        self.assertEqual(headers["content-range"], "bytes 2-5/10")
        self.assertEqual(headers["content-length"], "4")
        self.assertEqual(body, b"2345")

        status, raw_headers, body = self.request(path, {"Range": "bytes=10-"})
        headers = dict(raw_headers)
        self.assertEqual(status, 416)
        self.assertEqual(headers["Content-Range"], "bytes */10")
        self.assertEqual(headers["Content-Length"], "0")
        self.assertEqual(body, b"")

    def test_inbox_download_remains_local_only(self):
        handler = server.Handler.__new__(server.Handler)
        handler.client_address = ("192.0.2.10", 1234)
        handler.send_error = mock.Mock()
        handler.headers = {"Range": "bytes=0-1"}
        with mock.patch.object(server, "open", create=True) as open_file:
            handler.serve_inbox_download("name=file.txt")
        handler.send_error.assert_called_once_with(403, "Local only")
        open_file.assert_not_called()

    def test_inbox_download_cannot_escape_its_directory(self):
        outside = os.path.join(self.temp_dir.name, "outside.txt")
        with open(outside, "wb") as stream:
            stream.write(self.payload)
        path = "/inbox/download?name=" + urllib.parse.quote("../outside.txt")
        status, _, _ = self.request(path, {"Range": "bytes=0-1"})
        self.assertEqual(status, 404)

    def test_range_body_is_sent_in_64k_chunks(self):
        payload = os.urandom(150000)
        path = os.path.join(self.share_dir, "large.bin")
        with open(path, "wb") as stream:
            stream.write(payload)

        handler = server.Handler.__new__(server.Handler)
        handler.path = "/large.bin"
        handler.wfile = RecordingWriter()
        handler.send_response = mock.Mock()
        handler.send_header = mock.Mock()
        handler.end_headers = mock.Mock()
        handler.serve_range_file(
            path, "bytes=0-%d" % (len(payload) - 1), "application/octet-stream"
        )

        handler.send_response.assert_called_once_with(206)
        self.assertEqual(handler.wfile.data, payload)
        self.assertGreater(len(handler.wfile.write_sizes), 1)
        self.assertLessEqual(max(handler.wfile.write_sizes), 65536)

    def test_inbox_disconnect_closes_file_without_second_response(self):
        handler = server.Handler.__new__(server.Handler)
        handler.client_address = ("127.0.0.1", 1234)
        handler.headers = {"Range": "bytes=0-5"}
        handler.wfile = BrokenPipeWriter()
        handler.send_response = mock.Mock()
        handler.send_header = mock.Mock()
        handler.end_headers = mock.Mock()
        handler.send_error = mock.Mock()
        opened = []
        real_open = open

        def tracking_open(*args, **kwargs):
            stream = real_open(*args, **kwargs)
            opened.append(stream)
            return stream

        with mock.patch.object(server, "open", side_effect=tracking_open, create=True):
            with open(os.devnull, "w") as stderr, contextlib.redirect_stderr(stderr):
                handler.serve_inbox_download("name=file.txt")

        handler.send_response.assert_called_once_with(206)
        handler.send_error.assert_not_called()
        self.assertEqual(len(opened), 1)
        self.assertTrue(opened[0].closed)


if __name__ == "__main__":
    unittest.main()
