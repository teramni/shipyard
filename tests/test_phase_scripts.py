import ast
import json
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"


class TestPluginIntegrity(unittest.TestCase):
    def test_all_json_files_valid(self) -> None:
        json_files = sorted(SRC_DIR.rglob("*.json"))
        self.assertGreaterEqual(len(json_files), 3)
        for path in json_files:
            with self.subTest(path=str(path.relative_to(REPO_ROOT))):
                json.loads(path.read_text(encoding="utf-8"))

    def test_all_python_files_compile(self) -> None:
        py_files = sorted(SRC_DIR.rglob("*.py"))
        self.assertGreaterEqual(len(py_files), 9)
        for path in py_files:
            with self.subTest(path=str(path.relative_to(REPO_ROOT))):
                source = path.read_text(encoding="utf-8")
                flags = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT if path.name.startswith("phase_") else 0
                compile(source, str(path), "exec", flags=flags)

    def test_config_default_contains_reviewer_standard(self) -> None:
        cfg = json.loads((SRC_DIR / "skills" / "shipyard" / "config.default.json").read_text(encoding="utf-8"))
        self.assertIn("reviewer_standard", cfg["models"])


if __name__ == "__main__":
    unittest.main()
