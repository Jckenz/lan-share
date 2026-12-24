import io
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime
from unittest import mock

import server


class TrackingReader(io.BytesIO):
    def __init__(self, value):
        super().__init__(value)
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)


class RecordingWriter:
    def __init__(self, target):
        self.target = target
        self.write_sizes = []

    def write(self, data):
        self.write_sizes.append(len(data))
        return self.target.write(data)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.target.close()


class BrokenWriter(RecordingWriter):
    def write(self, data):
        self.target.write(data[:5])
        raise OSError("disk full")


class UploadTests(unittest.TestCase):
    boundary = "upload-test-boundary"

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.inbox_patch = mock.patch.object(server, "INBOX", self.temp_dir.name)
        self.inbox_patch.start()
        self.addCleanup(self.inbox_patch.stop)
        self.config_patch = mock.patch.dict(
            server.CFG,
            {
                "接收开关": True,
                "上传前缀": "",
                "上传带日期": False,
                "日期格式": "%Y%m%d_%H%M%S",
            },
        )
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)

    def make_request(self, body, content_type=None, content_length=None):
        handler = server.Handler.__new__(server.Handler)
        handler.headers = {
            "Content-Length": str(
                len(body) if content_length is None else content_length
            ),
            "Content-Type": content_type
            or "multipart/form-data; boundary=%s" % self.boundary,
        }
        handler.rfile = TrackingReader(body)
        handler.wfile = io.BytesIO()
        handler.send_response = mock.Mock()
        handler.send_header = mock.Mock()
        handler.end_headers = mock.Mock()
        handler.close_connection = False
        return handler

    def multipart(self, parts):
        chunks = []
        for headers, payload in parts:
            chunks.extend(
                [
                    ("--" + self.boundary + "\r\n").encode("ascii"),
                    headers,
                    b"\r\n",
                    payload,
                    b"\r\n",
                ]
            )
        chunks.append(("--" + self.boundary + "--\r\n").encode("ascii"))
        return b"".join(chunks)

    def file_part(self, filename, payload):
        header = (
            'Content-Disposition: form-data; name="file"; filename="%s"\r\n'
            % filename
        ).encode("utf-8")
        return header, payload

    def response(self, handler):
        return json.loads(handler.wfile.getvalue().decode("utf-8"))

    def test_rejects_request_over_limit_without_reading_body(self):
        handler = self.make_request(
            b"",
            content_length=server.MAX_UPLOAD + 1,
        )

        handler.handle_upload()

        self.assertEqual(
            self.response(handler)["msg"],
            "文件太大（单次上限 500 MB），请分批传",
        )
        self.assertEqual(handler.rfile.read_sizes, [])

    def test_non_multipart_request_keeps_existing_error(self):
        handler = self.make_request(b"data", "application/octet-stream")

        handler.handle_upload()

        self.assertEqual(self.response(handler)["msg"], "上传格式错误")
        self.assertEqual(handler.rfile.read_sizes, [])

    def test_multipart_without_file_keeps_existing_error(self):
        body = self.multipart(
            [
                (
                    b'Content-Disposition: form-data; name="note"\r\n',
                    b"not a file",
                )
            ]
        )
        handler = self.make_request(body)

        handler.handle_upload()

        self.assertFalse(self.response(handler)["ok"])
        self.assertEqual(self.response(handler)["msg"], "没有识别到文件")
        self.assertEqual(os.listdir(self.temp_dir.name), [])

    def test_duplicate_names_get_a_numeric_suffix(self):
        body = self.multipart([self.file_part("report.txt", b"report")])
        with mock.patch.dict(server.CFG, {"上传前缀": "in_"}):
            for expected in ("in_report.txt", "in_report_1.txt"):
                handler = self.make_request(body)
                handler.handle_upload()
                self.assertTrue(self.response(handler)["ok"])
                self.assertTrue(
                    os.path.isfile(os.path.join(self.temp_dir.name, expected))
                )

    def test_date_and_prefix_are_preserved(self):
        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 4, 5, 6, 7, 8)

        with mock.patch.dict(
            server.CFG,
            {
                "接收开关": True,
                "上传前缀": "PRE_",
                "上传带日期": True,
                "日期格式": "%Y-%m-%d",
            },
        ), mock.patch.object(server, "datetime", FixedDateTime):
            body = self.multipart([self.file_part("scan.png", b"image")])
            handler = self.make_request(body)
            handler.handle_upload()

        self.assertTrue(self.response(handler)["ok"])
        self.assertTrue(
            os.path.isfile(
                os.path.join(self.temp_dir.name, "PRE_scan_2026-04-05.png")
            )
        )

    def test_cancelled_upload_removes_incomplete_file(self):
        complete_body = self.multipart(
            [self.file_part("partial.bin", b"unfinished data")]
        )
        closing = ("--" + self.boundary + "--\r\n").encode("ascii")
        body = complete_body[:-len(closing)]
        handler = self.make_request(body, content_length=len(complete_body))

        handler.handle_upload()

        self.assertTrue(handler.close_connection)
        self.assertEqual(os.listdir(self.temp_dir.name), [])
        self.assertEqual(handler.wfile.getvalue(), b"")

    def test_upload_page_reports_progress_speed_and_cancellation(self):
        self.assertIn('id="uploadProgress"', server.UPLOAD_CARD)
        self.assertIn('id="cancelUpload"', server.UPLOAD_CARD)
        self.assertIn("request.upload.onprogress", server.SHARE_PAGE)
        self.assertIn("formatBytes(Math.round(event.loaded/elapsed))+'/秒'", server.SHARE_PAGE)
        self.assertIn("request.abort()", server.SHARE_PAGE)

    def test_upload_page_uploads_chosen_files_sequentially(self):
        self.assertIn("选择文件上传", server.UPLOAD_CARD)
        self.assertIn('type="file" id="file" multiple hidden', server.UPLOAD_CARD)
        self.assertIn("input.click()", server.SHARE_PAGE)
        self.assertIn("fd.append('file',f)", server.SHARE_PAGE)
        self.assertIn("next()", server.SHARE_PAGE)
        self.assertIn("current+'/'+queue.length+' · '+f.name", server.SHARE_PAGE)
        self.assertIn("超过 500 MB，传不了", server.SHARE_PAGE)
        self.assertIn("已上传 '+doneCount+' 个文件", server.SHARE_PAGE)

    def test_zip_button_label_and_all_files_download(self):
        self.assertIn("__ZIPBTN__", server.DOWNLOAD_CARD)
        self.assertIn("打包下载（", server.SHARE_PAGE)
        self.assertIn("全部打包下载", server.SHARE_PAGE)
        self.assertIn("zipLabel()", server.SHARE_PAGE)

    def test_failed_write_removes_partial_file(self):
        body = self.multipart([self.file_part("partial.bin", b"unfinished data")])
        handler = self.make_request(body)
        real_open = open
        opened_paths = []

        def failing_open(path, mode="r", *args, **kwargs):
            if mode == "xb":
                opened_paths.append(path)
                return BrokenWriter(real_open(path, mode, *args, **kwargs))
            return real_open(path, mode, *args, **kwargs)

        with mock.patch.object(server, "open", side_effect=failing_open, create=True):
            handler.handle_upload()

        self.assertFalse(self.response(handler)["ok"])
        self.assertIn("上传失败：disk full", self.response(handler)["msg"])
        self.assertEqual(len(opened_paths), 1)
        self.assertFalse(os.path.exists(opened_paths[0]))
        self.assertEqual(os.listdir(self.temp_dir.name), [])

    def test_large_file_is_read_and_written_in_bounded_chunks(self):
        payload = (
            b"A" * server.UPLOAD_CHUNK_SIZE
            + b"\r\n--" + self.boundary.encode("ascii") + b"not-a-boundary"
            + b"B" * server.UPLOAD_CHUNK_SIZE
            + b"C" * 123
        )
        body = self.multipart([self.file_part("large.bin", payload)])
        handler = self.make_request(body)
        real_open = open
        writers = []

        def tracking_open(path, mode="r", *args, **kwargs):
            if mode == "xb":
                writer = RecordingWriter(real_open(path, mode, *args, **kwargs))
                writers.append(writer)
                return writer
            return real_open(path, mode, *args, **kwargs)

        with mock.patch.object(server, "open", side_effect=tracking_open, create=True):
            handler.handle_upload()

        self.assertTrue(self.response(handler)["ok"])
        saved_path = os.path.join(self.temp_dir.name, "large.bin")
        with open(saved_path, "rb") as saved:
            self.assertEqual(saved.read(), payload)
        self.assertTrue(writers[0].write_sizes)
        self.assertLessEqual(max(writers[0].write_sizes), server.UPLOAD_CHUNK_SIZE)
        self.assertTrue(handler.rfile.read_sizes)
        self.assertLessEqual(max(handler.rfile.read_sizes), server.UPLOAD_CHUNK_SIZE)
        self.assertTrue(os.path.isfile(saved_path))

    def test_rejects_a_concurrent_upload_only_after_timeout(self):
        body = self.multipart([self.file_part("queued.bin", b"data")])
        handler = self.make_request(body)
        with mock.patch.object(
            server.UPLOAD_SEMAPHORE, "acquire", return_value=False
        ) as acquire:
            handler.handle_upload()

        acquire.assert_called_once_with(timeout=120)
        self.assertFalse(self.response(handler)["ok"])
        self.assertIn("稍后重试", self.response(handler)["msg"])
        self.assertTrue(handler.close_connection)
        self.assertEqual(handler.rfile.read_sizes, [])

    def test_more_than_eight_parallel_uploads_all_succeed(self):
        body = self.multipart([self.file_part("par.bin", b"data")])
        total = server.UPLOAD_SEMAPHORE._value + 2  # 名额 8 个：发 10 个并发
        hold = threading.Event()
        entered = []
        lock = threading.Lock()
        real_save = server._save_multipart_upload

        def slow_save(rfile, length, ctype, inbox):
            with lock:
                entered.append(1)
            hold.wait(5)
            return real_save(rfile, length, ctype, inbox)

        results = [None] * total

        def run(i):
            handler = self.make_request(body)
            handler.handle_upload()
            results[i] = self.response(handler)

        with mock.patch.object(
            server, "_save_multipart_upload", side_effect=slow_save
        ):
            threads = [
                threading.Thread(target=run, args=(i,)) for i in range(total)
            ]
            for t in threads:
                t.start()
            # 前 8 个占满名额、第 9/10 个在 acquire 里等着时再放行
            deadline = time.time() + 5
            while len(entered) < 8 and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(entered), 8)
            hold.set()
            for t in threads:
                t.join(10)

        self.assertTrue(all(r and r["ok"] for r in results))
        self.assertEqual(
            len([f for f in os.listdir(self.temp_dir.name) if f.endswith(".bin")]),
            total,
        )


if __name__ == "__main__":
    unittest.main()
