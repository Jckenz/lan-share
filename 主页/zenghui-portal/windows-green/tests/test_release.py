import json
import os
import tempfile
import unittest
import zipfile
from unittest import mock

import build_release


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.expected_digest = "a" * 64

    def make_archive(self, path, digest=None, extra=None):
        metadata = {"source_sha256": digest or self.expected_digest}
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(
                "局域网传文件/" + build_release.BUILD_INFO,
                json.dumps(metadata),
            )
            if extra:
                archive.writestr("局域网传文件/" + extra, b"")
        return path

    def test_archive_must_match_current_source_fingerprint(self):
        archive = self.make_archive(
            os.path.join(self.temp_dir.name, "release.zip")
        )
        with mock.patch.object(
            build_release, "source_sha256", return_value=self.expected_digest
        ):
            self.assertEqual(build_release.verify_archive(archive), self.expected_digest)

        stale = self.make_archive(
            os.path.join(self.temp_dir.name, "stale.zip"), digest="b" * 64
        )
        with mock.patch.object(
            build_release, "source_sha256", return_value=self.expected_digest
        ), self.assertRaisesRegex(ValueError, "重新运行 build_release.py"):
            build_release.verify_archive(stale)

    def test_download_and_site_archives_must_match(self):
        release = self.make_archive(os.path.join(self.temp_dir.name, "release.zip"))
        site = self.make_archive(
            os.path.join(self.temp_dir.name, "site.zip"),
            extra="another-file.txt",
        )
        with mock.patch.object(
            build_release, "source_sha256", return_value=self.expected_digest
        ), self.assertRaisesRegex(ValueError, "ZIP 与 downloads 发布 ZIP 不一致"):
            build_release.verify_release_files(release, site)

    def test_download_and_site_archives_pass_when_identical_and_current(self):
        release = self.make_archive(os.path.join(self.temp_dir.name, "release.zip"))
        site = os.path.join(self.temp_dir.name, "site.zip")
        with open(release, "rb") as source, open(site, "wb") as target:
            target.write(source.read())

        with mock.patch.object(
            build_release, "source_sha256", return_value=self.expected_digest
        ):
            build_release.verify_release_files(release, site)


if __name__ == "__main__":
    unittest.main()
