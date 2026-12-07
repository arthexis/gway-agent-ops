import json
from tempfile import TemporaryDirectory
import unittest
from pathlib import Path
from unittest.mock import patch

from gway_agent_ops import background, mcp_stdio


class TaskListPaginationTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / "state"
        override = patch.object(background, "STATE", self.state)
        override.start()
        self.addCleanup(override.stop)

    def receipt(self, task, created):
        task_id = f"{task:032x}"
        self.state.mkdir(mode=0o700, exist_ok=True)
        directory = self.state / task_id
        directory.mkdir(mode=0o700)
        background._atomic(directory / "record.json", {
            "task_id": task_id, "created_at": created, "state": "queued",
            "source": "private", "digest": "private",
        })
        return task_id

    def call(self, **args):
        return mcp_stdio.call_tool("task_list", args)

    def test_missing_state_is_read_only(self):
        self.assertEqual(self.call(), {"tasks": [], "truncated": False})
        self.assertEqual(self.call(limit=1), {
            "tasks": [], "truncated": False, "next_cursor": None,
        })
        self.assertFalse(self.state.exists())

    def test_stable_order_with_ties_and_newer_insertion(self):
        oldest = self.receipt(1, 1)
        second = self.receipt(3, 2)
        first = self.receipt(2, 2)
        before = {p.relative_to(self.state) for p in self.state.rglob("*")}
        legacy = self.call()
        self.assertEqual(set(legacy), {"tasks", "truncated"})
        self.assertEqual([item["task_id"] for item in legacy["tasks"]], [first, second, oldest])
        self.assertTrue(all(not {"source", "digest"} & row.keys() for row in legacy["tasks"]))
        page = self.call(limit=1)
        self.assertEqual(page["tasks"], legacy["tasks"][:1])
        self.assertTrue(page["truncated"])
        self.assertEqual(before, {p.relative_to(self.state) for p in self.state.rglob("*")})
        self.receipt(4, 3)
        tail = self.call(limit=2, cursor=page["next_cursor"])
        self.assertEqual(tail, {"tasks": legacy["tasks"][1:], "truncated": False, "next_cursor": None})

    def test_legacy_cap_and_cursor_only(self):
        for i in range(102):
            self.receipt(i, 100 + i)
        self.assertEqual(len(self.call()["tasks"]), 100)
        self.assertTrue(self.call()["truncated"])
        page = self.call(limit=100)
        self.assertEqual(self.call(cursor=page["next_cursor"])["tasks"], [
            row for row in reversed([background.status(f"{i:032x}") for i in range(2)])
        ])

    def test_rejects_invalid_mcp_arguments_before_read(self):
        with patch.object(background, "_read_task_rows") as scan:
            for args in [{"limit": x} for x in (True, 0, 101, 1.5, None)] + [
                {"cursor": None}, {"cursor": "x" * 1000},
                {"cursor": "v1.7ff0000000000000." + "0" * 32},
                {"cursor": "v1.bff0000000000000." + "0" * 32},
                {"other": "value"},
            ]:
                with self.subTest(args=args):
                    reply = mcp_stdio.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                             "params": {"name": "task_list", "arguments": args}})
                    self.assertTrue(reply["result"]["isError"])
                    self.assertIn(json.loads(reply["result"]["content"][0]["text"])["error"],
                                  {"invalid_arguments", "invalid_task_cursor", "invalid_task_list_limit"})
            scan.assert_not_called()
