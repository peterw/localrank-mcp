import asyncio
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

os.environ.setdefault("LOCALRANK_API_KEY", "lr_test")

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import httpx
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from localrank_mcp import server
from localrank_mcp.http import create_http_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class OfficialSdkClientTests(unittest.TestCase):
    def test_tools_list_titles_and_annotations_over_streamable_http(self):
        port = _free_port()
        public = f"http://127.0.0.1:{port}"
        tmp = tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False)
        tmp.close()
        app = create_http_app(
            server,
            public_base=public,
            api_base="https://api.localrank.so",
            oauth_db_path=tmp.name,
            user_agent="localrank-mcp-test",
            json_response=True,
            stateless=True,
            validate_api_key=lambda _key: True,
        )
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
        http_server = uvicorn.Server(config)
        thread = threading.Thread(target=http_server.run, daemon=True)
        thread.start()
        try:
            deadline = time.time() + 10
            while time.time() < deadline and not http_server.started:
                time.sleep(0.05)
            self.assertTrue(http_server.started, "uvicorn did not start")

            async def exercise():
                url = f"{public}/mcp"
                headers = {"Authorization": "Api-Key lr_sdk_test"}
                async with httpx.AsyncClient(headers=headers, follow_redirects=True) as http_client:
                    async with streamable_http_client(url, http_client=http_client) as (
                        read,
                        write,
                        _get_session_id,
                    ):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            listed = await session.list_tools()
                            return listed.tools

            tools = asyncio.run(exercise())
            by_name = {tool.name: tool for tool in tools}
            self.assertIn("list_scans", by_name)
            self.assertIn("run_audit", by_name)
            self.assertTrue(by_name["list_scans"].title)
            self.assertTrue(by_name["list_scans"].annotations.readOnlyHint)
            self.assertFalse(by_name["run_audit"].annotations.readOnlyHint)
            self.assertTrue(by_name["run_audit"].annotations.openWorldHint)
            self.assertIn("500 credits", by_name["run_audit"].description)
            self.assertTrue(by_name["disable_client_report_link"].annotations.destructiveHint)
        finally:
            http_server.should_exit = True
            thread.join(timeout=5)
            os.unlink(tmp.name)


if __name__ == "__main__":
    unittest.main()
