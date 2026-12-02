import unittest
from gway_agent_ops.executor import build_issue_prompt, build_self_select_prompt, ExecutionError


class PromptPolicyTests(unittest.TestCase):
    def issue(self, labels, body="Please change all files"):
        return {"repository": "arthexis/gway-agent-ops", "number": 58,
                "title": "Read-only smoke", "body": body, "labels": labels}

    def test_default_allows_scoped_work_without_implementation_label(self):
        for labels in ([], ["gway-001"]):
            prompt = build_issue_prompt(self.issue(labels))
            self.assertIn("IMPLEMENTATION:", prompt)
            self.assertIn("within the approved scope", prompt)
            self.assertIn("Honor narrower task restrictions", prompt)
            self.assertIn("Do not push, merge", prompt)

    def test_trusted_read_only_label(self):
        prompt = build_issue_prompt(self.issue(["gway-001", "agentops:read-only"]))
        self.assertIn("READ-ONLY INVESTIGATION", prompt)
        self.assertIn("Do not modify files", prompt)

    def test_trusted_implementation_label(self):
        prompt = build_issue_prompt(self.issue(["gway-001", "agentops:implementation"]))
        self.assertIn("IMPLEMENTATION", prompt)
        self.assertIn("code changes, file writes", prompt)

    def test_read_only_wins_over_implementation(self):
        prompt = build_issue_prompt(self.issue(["agentops:implementation", "agentops:read-only"]))
        self.assertIn("READ-ONLY INVESTIGATION", prompt)
        self.assertNotIn("IMPLEMENTATION:", prompt)

    def test_self_select_uses_same_policy(self):
        item = {**self.issue([]), "kind": "issue", "url": "https://github.com/arthexis/gway-agent-ops/issues/58"}
        self.assertIn("IMPLEMENTATION:", build_self_select_prompt(item))
        item["labels"] = ["agentops:read-only"]
        self.assertIn("READ-ONLY INVESTIGATION", build_self_select_prompt(item))
        item["labels"] = "invalid"
        with self.assertRaises(ExecutionError):
            build_self_select_prompt(item)

    def test_invalid_labels_fail_closed(self):
        with self.assertRaises(ExecutionError):
            build_issue_prompt(self.issue("agentops:implementation"))


if __name__ == "__main__":
    unittest.main()
