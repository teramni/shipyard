import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src" / "hooks"))

import safety_guard  # noqa: E402


def _init_repo(path: Path, branch: str = "main") -> None:
    subprocess.run(["git", "init", "-b", branch], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "--allow-empty", "-m", "init"], cwd=path, check=True, capture_output=True)


class TestSafetyGuard(unittest.TestCase):
    def test_rm_rf_allows_subpath_inside_repo_under_mnt(self) -> None:
        repo = Path("/mnt/c/example/project")
        reason = safety_guard.check_command(
            "rm -rf /mnt/c/example/project/dist",
            repo,
            repo,
        )
        self.assertIsNone(reason)

    def test_rm_rf_blocks_root_and_system_and_repo_root(self) -> None:
        repo = Path("/mnt/c/example/project")
        for cmd in (
            "rm -rf /",
            "rm -rf /mnt",
            "rm -rf /mnt/c/example",
            "rm -rf /mnt/c/example/project",
            "rm -rf /etc/nginx",
            "rm -rf .git",
            "rm -rf /mnt/c/example/project/.git",
        ):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(safety_guard.check_command(cmd, repo, repo))

    def test_blocks_force_push_and_protected_branch_push(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo, "main")
            self.assertIsNotNone(safety_guard.check_command("git push --force origin feat", repo, repo))
            self.assertIsNotNone(safety_guard.check_command("git push origin main", repo, repo))
            self.assertIsNone(safety_guard.check_command("git push origin shipyard/run1/feature", repo, repo))

    def test_respects_custom_protected_branches_from_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_repo(repo, "develop")
            cfg_dir = repo / ".shipyard"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "config.json").write_text(
                json.dumps({"git": {"protected_branches": ["main", "develop"]}}),
                encoding="utf-8",
            )
            self.assertIsNotNone(safety_guard.check_command("git push origin develop", repo, repo))
            self.assertIsNotNone(safety_guard.check_command("git commit -m 'bad'", repo, repo))

    def test_respects_per_segment_git_c_and_cd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            main_repo = Path(tmp) / "main_repo"
            wt_repo = Path(tmp) / "wt_repo"
            main_repo.mkdir()
            wt_repo.mkdir()
            _init_repo(main_repo, "main")
            _init_repo(wt_repo, "shipyard/123/task")

            # First segment uses -C wt_repo, second commits on main_repo (must be blocked!)
            cmd = f"git -C {wt_repo} status && git commit -m 'oops'"
            self.assertIsNotNone(safety_guard.check_command(cmd, main_repo, main_repo))

            # Explicit -C wt_repo on the commit segment itself is allowed
            cmd_ok = f"git -C {wt_repo} commit -m 'ok'"
            self.assertIsNone(safety_guard.check_command(cmd_ok, main_repo, main_repo))

            # Chained `cd` switches effective cwd for subsequent commit
            cmd_cd = f"cd {wt_repo} && git commit -m 'ok'"
            self.assertIsNone(safety_guard.check_command(cmd_cd, main_repo, main_repo))

    def test_blocks_cloud_mutations_and_credentials(self) -> None:
        repo = Path("/tmp/demo-repo")
        self.assertIsNotNone(safety_guard.check_command("terraform apply -auto-approve", repo, repo))
        self.assertIsNotNone(safety_guard.check_command("kubectl delete pod foo", repo, repo))
        self.assertIsNotNone(safety_guard.check_command("cat ~/.ssh/id_rsa", repo, repo))
        self.assertIsNone(safety_guard.check_command("git commit -m 'mention terraform apply in msg'", repo, repo))


if __name__ == "__main__":
    unittest.main()
