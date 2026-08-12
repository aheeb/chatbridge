"""Path identity and Claude project-dir encoding."""
from __future__ import annotations

import unittest
from pathlib import Path

from chatbridge.adapters.claude_code import _encode_project_path
from chatbridge.project import Project, path_matches_project, project_path_keys


class PathKeysTests(unittest.TestCase):
    def test_icloud_documents_infix_is_an_alias(self) -> None:
        current = Path(
            "/Users/me/Documents/Documents - Andri's MacBook Pro/GitHub/jessie"
        )
        keys = project_path_keys(current)
        self.assertIn(str(current), keys)
        self.assertIn("/Users/me/Documents/GitHub/jessie", keys)

    def test_plain_path_has_itself(self) -> None:
        path = Path("/Users/me/Documents/GitHub/jessie")
        keys = project_path_keys(path)
        self.assertIn(str(path), keys)

    def test_path_matches_alias(self) -> None:
        project = Project(
            path=Path(
                "/Users/me/Documents/Documents - Andri's MacBook Pro/GitHub/jessie"
            )
        )
        self.assertTrue(
            path_matches_project("/Users/me/Documents/GitHub/jessie", project)
        )
        self.assertFalse(
            path_matches_project("/Users/me/Documents/GitHub/other", project)
        )


class ClaudeEncodeTests(unittest.TestCase):
    def test_slash_only_path(self) -> None:
        self.assertEqual(
            _encode_project_path(Path("/Users/me/Documents/GitHub/jessie")),
            "-Users-me-Documents-GitHub-jessie",
        )

    def test_spaces_and_apostrophe(self) -> None:
        encoded = _encode_project_path(
            Path("/Users/me/Documents/Documents - Andri's MacBook Pro/GitHub/jessie")
        )
        self.assertEqual(
            encoded,
            "-Users-me-Documents-Documents---Andri-s-MacBook-Pro-GitHub-jessie",
        )


if __name__ == "__main__":
    unittest.main()
