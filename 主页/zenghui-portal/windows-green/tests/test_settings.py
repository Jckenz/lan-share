import io
import json
import os
import tempfile
import unittest
from unittest import mock

import server


class SettingsTests(unittest.TestCase):
    def test_resolve_paths_creates_hidden_staging_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            share_dir = os.path.join(temp_dir, "share")
            os.makedirs(share_dir)
            inbox_dir = os.path.join(temp_dir, "inbox")

            with mock.patch.object(server, "USER_DIR", temp_dir), \
                    mock.patch.object(server, "SHARE", ""), \
                    mock.patch.object(server, "INBOX", ""), \
                    mock.patch.object(server.sys, "argv", ["server.py"]), \
                    mock.patch.dict(server.CFG, {
                        "共享目录": share_dir,
                        "接收目录": inbox_dir,
                    }):
                server.resolve_paths()

            staging_dir = os.path.join(share_dir, server.STAGING_DIR_NAME)
            self.assertTrue(os.path.isdir(staging_dir))
            self.assertTrue(server.is_hidden(server.STAGING_DIR_NAME))
            self.assertTrue(server.path_is_hidden("/" + server.STAGING_DIR_NAME + "/"))

            handler = server.Handler.__new__(server.Handler)
            handler.send_html = mock.Mock()
            with mock.patch.dict(server.CFG, {"隐藏": []}):
                handler.list_directory(share_dir)
            self.assertNotIn(
                server.STAGING_DIR_NAME,
                handler.send_html.call_args[0][0],
            )

    def test_picking_share_directory_creates_staging_directory_immediately(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            share_dir = os.path.join(temp_dir, "new-share")
            os.makedirs(share_dir)
            handler = server.Handler.__new__(server.Handler)
            body = json.dumps({"field": "share"}).encode("utf-8")
            handler.headers = {"Content-Length": str(len(body))}
            handler.rfile = io.BytesIO(body)
            handler.is_local = mock.Mock(return_value=True)
            handler.origin_ok = mock.Mock(return_value=True)
            handler.json_cors = mock.Mock()

            with mock.patch.object(server, "pick_folder", return_value=share_dir), \
                    mock.patch.object(server, "save_config_value"), \
                    mock.patch.object(server, "SHARE", ""), \
                    mock.patch.object(server, "INBOX", os.path.join(temp_dir, "inbox")):
                handler.handle_settings_pick()

            self.assertTrue(
                os.path.isdir(os.path.join(share_dir, server.STAGING_DIR_NAME))
            )
            handler.json_cors.assert_called_once_with(
                True,
                "已选好",
                {
                    "path": share_dir,
                    "share": share_dir,
                    "inbox": os.path.join(temp_dir, "inbox"),
                },
            )

    def test_control_page_applies_settings_immediately(self):
        page = server.CONTROL_PAGE.replace(
            "__STAGING_DIR_NAME__", server.STAGING_DIR_NAME
        )

        self.assertNotIn("savePaths", page)
        self.assertNotIn("保存并生效", page)
        # 路径字段 change（blur/Enter）即生效，开关 change 即生效，出错时回滚到 applied
        self.assertIn("shareEl.addEventListener('change'", page)
        self.assertIn("inboxEl.addEventListener('change'", page)
        self.assertIn("shareOnEl.addEventListener('change'", page)
        self.assertIn("inboxOnEl.addEventListener('change'", page)
        self.assertIn("e.key === 'Enter'", page)
        self.assertIn("apply({ share: shareEl.value }", page)
        self.assertIn("shareEl.value = applied.share", page)
        self.assertIn("已生效", page)
        self.assertIn(server.STAGING_DIR_NAME, page)

    def test_fallback_settings_page_hides_save_until_a_field_changes(self):
        handler = server.Handler.__new__(server.Handler)
        handler.is_local = mock.Mock(return_value=True)
        handler.send_html = mock.Mock()

        with mock.patch.object(server, "SHARE", "share"), \
                mock.patch.object(server, "INBOX", "inbox"), \
                mock.patch.dict(server.CFG, {
                    "共享开关": True,
                    "接收开关": False,
                }):
            handler.settings_page()

        page = handler.send_html.call_args[0][0]
        self.assertIn('<button type="submit" hidden>保存并生效</button>', page)
        self.assertIn("field.addEventListener(\"input\",update)", page)
        self.assertIn(server.STAGING_DIR_NAME, page)


if __name__ == "__main__":
    unittest.main()
