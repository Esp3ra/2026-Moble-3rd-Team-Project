import contextlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch


module_path = Path(__file__).resolve().parents[1] / "check_repository.py"
spec = importlib.util.spec_from_file_location("tag_policy", module_path)
policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)


class TagInputs(unittest.TestCase):
    def test_manual_names_accept_whitespace_commas_and_deduplicate(self):
        self.assertEqual(policy.parse_tag_names(" 0.0.1V,0.0.17V\n0.0.1V "), ["0.0.1V", "0.0.17V"])
        self.assertEqual(policy.parse_tag_names(" \n"), [])

    def test_invalid_tag_or_event_sha_never_fetches(self):
        with patch.object(policy.subprocess, "run") as fetch:
            for name in ["--upload-pack=bad", "0.0.1V;bad", "refs/tags/0.0.1V"]:
                with self.subTest(name=name), self.assertRaises(ValueError):
                    policy.validate_remote_tag(name)
            for sha in ["", "HEAD", "f" * 39, "g" * 40]:
                with self.subTest(sha=sha), self.assertRaises(ValueError):
                    policy.validate_remote_tag("0.0.1V", sha)
            fetch.assert_not_called()


class RemoteTagVerification(unittest.TestCase):
    """Only temporary filesystem remotes are used; no repository/network tags change."""

    def setUp(self):
        env = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                                     "GIT_CONFIG_COUNT": "0", "GIT_TERMINAL_PROMPT": "0"})
        env.start()
        self.addCleanup(env.stop)
        temporary = tempfile.TemporaryDirectory(prefix="mobot-tag-policy-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.remote = self.base / "remote.git"
        self.source = self.base / "source"
        self.checkout = self.base / "checkout"
        self.git("init", "--bare", "--quiet", str(self.remote), cwd=self.base)
        self.git("init", "--quiet", "--initial-branch=Alpha", str(self.source), cwd=self.base)
        self.git("config", "user.name", "Policy fixture")
        self.git("config", "user.email", "policy@example.invalid")
        self.git("commit", "--allow-empty", "--quiet", "-m", "first")
        self.first = self.git("rev-parse", "HEAD")
        self.git("commit", "--allow-empty", "--quiet", "-m", "second")
        self.second = self.git("rev-parse", "HEAD")
        self.git("branch", "Beta")
        self.git("branch", "Release")
        self.git("tag", "-a", "0.0.1V", self.first, "-m", "annotated milestone")
        self.remote_tag = self.git("rev-parse", "refs/tags/0.0.1V")
        self.git("push", "--quiet", str(self.remote), "Alpha", "Beta", "Release", "refs/tags/0.0.1V")
        self.git("clone", "--quiet", "--no-hardlinks", "--branch", "Alpha", str(self.remote), str(self.checkout), cwd=self.base)
        original = Path.cwd()
        self.addCleanup(os.chdir, original)
        os.chdir(self.checkout)

    def git(self, *args, cwd=None, input=None):
        result = subprocess.run(
            ["git", *args], cwd=cwd or self.source, input=input,
            capture_output=True, text=True, encoding="utf-8",
        )
        if result.returncode:
            self.fail(f"Fixture git {args} failed: {result.stderr}")
        return result.stdout.strip()

    def test_checkout_replaced_local_tag_does_not_change_remote_verdict(self):
        self.git("update-ref", "refs/tags/0.0.1V", self.first, cwd=self.checkout)
        self.assertEqual(self.git("cat-file", "-t", "refs/tags/0.0.1V", cwd=self.checkout), "commit")
        self.assertEqual(policy.validate_remote_tag("0.0.1V", self.first), self.first)
        self.assertEqual(self.git("rev-parse", "refs/tags/0.0.1V", cwd=self.checkout), self.first)
        self.assertEqual(self.git("rev-parse", "refs/tags/0.0.1V", cwd=self.remote), self.remote_tag)

    def test_manual_audit_is_independent_of_checkout_head(self):
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.checkout), self.second)
        self.assertEqual(policy.validate_remote_tag("0.0.1V"), self.first)

    def test_actual_lightweight_tag_is_rejected(self):
        self.git("tag", "0.0.2V", self.second)
        self.git("push", "--quiet", str(self.remote), "refs/tags/0.0.2V")
        with self.assertRaisesRegex(ValueError, "annotated remote"):
            policy.validate_remote_tag("0.0.2V")

    def test_event_target_mismatch_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "differs from the tag push"):
            policy.validate_remote_tag("0.0.1V", self.second)

    def test_tag_outside_its_stage_history_is_rejected_even_with_valid_checkout(self):
        self.git("checkout", "--quiet", "--orphan", "outside")
        self.git("commit", "--allow-empty", "--quiet", "-m", "outside history")
        self.git("tag", "-a", "0.0.2V", "-m", "outside")
        self.git("push", "--quiet", str(self.remote), "refs/tags/0.0.2V")
        with self.assertRaises(subprocess.CalledProcessError):
            policy.validate_remote_tag("0.0.2V")

    def test_non_commit_annotated_tag_is_rejected(self):
        blob = self.git("hash-object", "-w", "--stdin", input="not a commit\n")
        self.git("tag", "-a", "0.0.2V", blob, "-m", "blob tag")
        self.git("push", "--quiet", str(self.remote), "refs/tags/0.0.2V")
        with self.assertRaises(subprocess.CalledProcessError):
            policy.validate_remote_tag("0.0.2V")

    def test_failed_refresh_never_accepts_cached_verification_refs(self):
        policy.validate_remote_tag("0.0.1V")
        self.git("remote", "set-url", "origin", str(self.base / "missing.git"), cwd=self.checkout)
        with self.assertRaises(subprocess.CalledProcessError):
            policy.validate_remote_tag("0.0.1V")


class TagEventRouting(unittest.TestCase):
    def fake_git(self, *args):
        if args == ("rev-parse", "--show-toplevel"):
            return str(module_path.parents[1])
        if args == ("ls-files", "-z"):
            return "\0".join(policy.REQUIRED_FILES)
        if args == ("rev-parse", "HEAD"):
            return "a" * 40
        self.fail(f"Unexpected git call: {args}")

    def run_main(self, env):
        with patch.dict(os.environ, env, clear=True), patch.object(policy, "git", side_effect=self.fake_git), \
                patch.object(policy.subprocess, "run"), contextlib.redirect_stdout(io.StringIO()):
            return policy.main()

    def test_tag_push_requires_the_event_commit_and_checkout_to_match(self):
        with patch.object(policy, "validate_remote_tag") as verify:
            self.run_main({"GITHUB_EVENT_NAME": "push", "GITHUB_REF_TYPE": "tag", "GITHUB_REF_NAME": "0.0.1V", "GITHUB_SHA": "a" * 40})
            verify.assert_called_once_with("0.0.1V", "a" * 40)
            verify.reset_mock()
            with self.assertRaisesRegex(ValueError, "checkout HEAD"):
                self.run_main({"GITHUB_EVENT_NAME": "push", "GITHUB_REF_TYPE": "tag", "GITHUB_REF_NAME": "0.0.1V", "GITHUB_SHA": "b" * 40})
            verify.assert_not_called()

    def test_missing_event_sha_is_not_a_manual_audit(self):
        with patch.object(policy, "validate_remote_tag") as verify, self.assertRaises(KeyError):
            self.run_main({"GITHUB_EVENT_NAME": "push", "GITHUB_REF_TYPE": "tag", "GITHUB_REF_NAME": "0.0.1V"})
        verify.assert_not_called()

    def test_manual_audit_checks_all_requested_tags_without_head_constraint(self):
        with patch.object(policy, "validate_remote_tag") as verify:
            # The workflow always checks out main, even when dispatch was selected from a tag.
            self.run_main({"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF_TYPE": "tag",
                           "GITHUB_REF_NAME": "0.0.2V", "GITHUB_SHA": "b" * 40,
                           "POLICY_TAG_NAMES": "0.0.1V,0.0.17V\n0.0.1V"})
            self.assertEqual(verify.call_args_list, [call("0.0.1V"), call("0.0.17V")])

    def test_all_manual_names_are_validated_before_any_fetch(self):
        with patch.object(policy, "validate_remote_tag") as verify, self.assertRaises(ValueError):
            self.run_main({"GITHUB_EVENT_NAME": "workflow_dispatch", "POLICY_TAG_NAMES": "0.0.1V invalid"})
        verify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
