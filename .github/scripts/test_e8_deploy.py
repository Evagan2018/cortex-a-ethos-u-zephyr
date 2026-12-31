"""Offline checks for fork-aware DK-E8 deployments. No network or board access."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import e8_deploy as deploy


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.repo = "example-dept/renamed_demo.v2"
        self.run = dict(id=123, run_attempt=1, head_sha="a" * 40,
                        repository={"full_name": self.repo},
                        head_repository={"full_name": self.repo},
                        path=".github/workflows/alif-e8-zephyr.yml", head_branch="main",
                        event="workflow_dispatch", status="completed", conclusion="success")
        env = patch.dict(os.environ, GITHUB_REPOSITORY=self.repo, GH_TOKEN="test-only")
        env.start()
        self.addCleanup(env.stop)

    def test_api_uses_current_owner_and_name(self):
        with patch.object(deploy.subprocess, "run") as curl:
            deploy.api("runs/123")
        self.assertEqual(curl.call_args.args[0][-1],
                         f"https://api.github.com/repos/{self.repo}/actions/runs/123")
        deploy.check_run(self.run, "123")

    def test_first_download_in_a_fresh_runner_home(self):
        data = b"mock archive"
        artifact = dict(id=456, name=deploy.ARTIFACT, expired=False,
                        digest="sha256:" + deploy.sha(data))
        replies = [json.dumps(self.run), json.dumps(dict(total_count=1, artifacts=[artifact])), data]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "packages" / "789-1"
            with (patch.object(deploy, "api", side_effect=replies * 2),
                  patch.object(deploy, "unpack"), patch.object(deploy, "validate"),
                  patch.object(deploy, "summary") as summary):
                deploy.download(root, "123")
                self.assertEqual(deploy.read(root / "source.json")["artifact_id"], 456)
                self.assertIn(f"https://github.com/{self.repo}/actions/runs/123",
                              summary.call_args.args[0])
                with self.assertRaises(FileExistsError):
                    deploy.download(root, "123")

    def test_invalid_context_stops_before_network(self):
        with patch.object(deploy.subprocess, "run") as curl:
            for value in ("", "owner", "owner/..", "owner/name/path", "owner/name?ref=x"):
                with self.subTest(value=value), patch.dict(os.environ, GITHUB_REPOSITORY=value):
                    with self.assertRaises(SystemExit):
                        deploy.api("runs/123")
            curl.assert_not_called()

    def test_untrusted_runs_are_rejected(self):
        other = {"full_name": "different-owner/renamed_demo.v2"}
        for change in (dict(repository=other), dict(head_repository=other),
                       dict(head_repository=None), dict(event="pull_request"),
                       dict(head_branch="feature"), dict(conclusion="failure"),
                       dict(path=".github/workflows/other.yml")):
            with self.subTest(change=change), self.assertRaises(SystemExit):
                deploy.check_run({**self.run, **change}, "123")

    def test_foreign_build_metadata_rejected_even_with_valid_checksums(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            (dest / "zephyr").mkdir()
            for path in deploy.FILES:
                (dest / path).write_bytes(b"test")
            info = dict(repository="old-owner/other", commit=self.run["head_sha"],
                        run_id="123", run_attempt="1", ref="refs/heads/main",
                        board=deploy.BOARD, cpu="Cortex-A32", variant="dynamic",
                        flash_base="0x80100000")
            (dest / "build-info.json").write_text(json.dumps(info))
            sums = [deploy.sha((dest / f).read_bytes()) + "  " + f for f in deploy.FILES]
            (dest / "SHA256SUMS").write_text("\n".join(sums))
            with self.assertRaisesRegex(SystemExit, "Artifact provenance"):
                deploy.validate(dest, self.run)


if __name__ == "__main__":
    unittest.main()
