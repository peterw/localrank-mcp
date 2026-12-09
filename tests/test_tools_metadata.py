import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from localrank_mcp.context import current_scopes
from localrank_mcp.tools import TOOL_ALIASES, WRITE_TOOLS, canonical_tool_name, mcp_tools
import localrank_mcp


class ToolCatalogTests(unittest.TestCase):
    def setUp(self):
        self.tools = {tool.name: tool for tool in mcp_tools()}

    def test_every_tool_has_title_and_explicit_annotations(self):
        self.assertGreaterEqual(len(self.tools), 32)
        for name, tool in self.tools.items():
            self.assertTrue(tool.title, name)
            annotations = tool.annotations
            self.assertIsNotNone(annotations, name)
            self.assertTrue(annotations.title, name)
            self.assertIsInstance(annotations.readOnlyHint, bool, name)
            self.assertIsInstance(annotations.destructiveHint, bool, name)
            self.assertIsInstance(annotations.idempotentHint, bool, name)
            self.assertIsInstance(annotations.openWorldHint, bool, name)
            if annotations.readOnlyHint:
                self.assertFalse(annotations.destructiveHint, name)

    def test_credit_spend_is_named_on_write_tools(self):
        self.assertIn("RankTracker credits", self.tools["create_scan_run"].description)
        self.assertIn("500 credits", self.tools["run_audit"].description)
        self.assertIn("citation credits", self.tools["ensure_citation_business"].description)
        self.assertIn("Does not spend credits", self.tools["list_scans"].description)

    def test_aliases_point_at_existing_api_backed_tools(self):
        for alias, canonical in TOOL_ALIASES.items():
            self.assertIn(canonical, self.tools)
            self.assertIn(alias, self.tools)
            self.assertEqual(canonical_tool_name(alias), canonical)
            self.assertEqual(
                self.tools[alias].annotations.readOnlyHint,
                self.tools[canonical].annotations.readOnlyHint,
            )

    def test_write_tools_are_not_read_only(self):
        for name in WRITE_TOOLS:
            self.assertFalse(self.tools[name].annotations.readOnlyHint, name)
            self.assertFalse(self.tools[canonical_tool_name("run_rank_grid_scan")].annotations.readOnlyHint)

    def test_destructive_only_on_disable_link(self):
        destructive = [name for name, tool in self.tools.items() if tool.annotations.destructiveHint]
        self.assertEqual(set(destructive), {"disable_client_report_link"})

    def test_write_scope_is_required_for_credit_spending_tools(self):
        current_scopes.set(("read",))

        async def call():
            return await localrank_mcp.call_tool(
                "create_scan_run",
                {"business_uuid": "11111111-1111-1111-1111-111111111111", "keywords": ["plumber"]},
            )

        result = __import__("asyncio").run(call())
        self.assertIn("write scope", result[0].text)
        current_scopes.set(())


if __name__ == "__main__":
    unittest.main()
