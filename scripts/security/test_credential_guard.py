#!/usr/bin/env python3
"""Security regression tests using disposable repositories and synthetic tokens."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from credential_guard import GuardError, run_guard, safe_public_pem, parse_review_manifest
from install_precommit import install, legacy_hook_contents

TOKEN = "ghp_" + hashlib.sha256(b"credential-guard-INERT-TEST-FIXTURE").hexdigest()[:36]
SCANNER = os.environ.get("CREDENTIAL_GUARD_TEST_GITLEAKS", shutil.which("gitleaks") or "")


class CredentialGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="guard-tests-")
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.env = os.environ.copy()
        for k in list(self.env):
            if k.startswith(("GIT_", "GITLEAKS_")):
                self.env.pop(k)
        self.git("init", "-q")
        self.git("config", "user.name", "Credential Guard Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "core.hooksPath", "/dev/null")

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args, env=None, check=True):
        proc = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True,
                              env=env or self.env)
        if check and proc.returncode:
            self.fail("Fixture Git command failed")
        return proc

    def write(self, path, data):
        p = self.repo / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(data)

    def commit(self):
        self.git("add", "-f", ".")
        self.git("commit", "-qm", "Synthetic fixture")

    def scan(self, mode="staged", scanner=None, **kwargs):
        if scanner is None and not SCANNER:
            self.skipTest("Set CREDENTIAL_GUARD_TEST_GITLEAKS to the verified pinned binary")
        with patch.dict(os.environ, self.env, clear=True):
            return run_guard(self.repo, mode, scanner or SCANNER, **kwargs)

    def reviewed_fixture(self, path="app.txt", *, external=True):
        self.write(path, "TOKEN=" + TOKEN + "\n")
        self.git("add", "-f", path)
        data = self.git("show", ":" + path).stdout
        entry = {"rule": "github-pat", "path": path, "line": 1,
                 "content_sha256": hashlib.sha256(data).hexdigest(),
                 "classification": "synthetic-noncredential-fixture"}
        return self.manifest([entry], external=external)

    def manifest(self, entries, *, external=True):
        data = (json.dumps({"schema": 1, "entries": entries}, sort_keys=True) + "\n").encode()
        pin = hashlib.sha256(data).hexdigest()
        if external:
            path = self.root / "trusted-review.json"
            path.write_bytes(data)
            return {"external_review_manifest": str(path), "trusted_review_sha256": pin}
        path = "scripts/security/credential-review.json"
        self.write(path, data.decode())
        self.git("add", "-f", path)
        return {"review_manifest": path, "trusted_review_sha256": pin}

    def stable_guard(self):
        path = self.root / "stable-tools/credential_guard.py"
        path.parent.mkdir(exist_ok=True)
        shutil.copyfile(Path(__file__).with_name("credential_guard.py"), path)
        return path

    def test_clean_examples_pass_content_scan(self):
        self.write(".env.example", "API_KEY=YOUR_API_KEY_HERE\n")
        self.write("nested/.dev.vars.template", "API_KEY=REPLACE_ME\n")
        self.git("add", "-f", ".")
        result = self.scan()
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["counts"]["files_exported"], 2)

    def test_force_added_ignored_env_is_blocked(self):
        self.write(".gitignore", ".env*\n")
        self.write("nested/.env.local", "UNCONFIGURED=1\n")
        self.git("add", "-f", ".")
        result = self.scan()
        self.assertEqual(result["status"], "failed")
        self.assertTrue(any(x["rule"] == "tracked-sensitive-path" for x in result["findings"]))

    def test_force_added_opaque_local_eval_token_is_blocked(self):
        self.write(".gitignore", ".eval-token\n.credentials\n.api-key\n.token\n")
        for name in ["judge-44/.eval-token", ".credentials", ".api-key", "nested/.token"]:
            self.write(name, "opaque-fixture-only\n")
        self.git("add", "-f", ".")
        result = self.scan()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(sum(x["rule"] == "tracked-sensitive-path" for x in result["findings"]), 4)

    def test_examples_do_not_bypass_content_scan(self):
        self.write(".env.example", "TOKEN=" + TOKEN + "\n")
        self.git("add", "-f", ".")
        result = self.scan()
        self.assertEqual(result["status"], "failed")
        self.assertTrue(any(x["rule"] == "github-pat" for x in result["findings"]))
        self.assertTrue(TOKEN not in json.dumps(result), "Output exposed a synthetic token")

    def test_actual_index_is_scanned_when_worktree_has_been_cleaned(self):
        self.write("app.txt", "TOKEN=" + TOKEN + "\n")
        self.git("add", ".")
        self.write("app.txt", "TOKEN=REPLACE_ME\n")
        self.assertEqual(self.scan("staged")["status"], "failed")
        self.assertEqual(self.scan("worktree")["status"], "passed")

    def test_unstaged_secret_is_not_falsely_in_staged_snapshot(self):
        self.write("app.txt", "TOKEN=REPLACE_ME\n")
        self.git("add", ".")
        self.write("app.txt", "TOKEN=" + TOKEN + "\n")
        self.assertEqual(self.scan("staged")["status"], "passed")
        self.assertEqual(self.scan("worktree")["status"], "failed")

    def test_alternate_index_is_honored(self):
        if not SCANNER:
            self.skipTest("Verified Gitleaks not supplied")
        self.write("app.txt", "TOKEN=REPLACE_ME\n")
        self.commit()
        alternate = self.root / "alternate-index"
        shutil.copy2(self.repo / ".git/index", alternate)
        env = dict(self.env, GIT_INDEX_FILE=str(alternate))
        self.write("app.txt", "TOKEN=" + TOKEN + "\n")
        self.git("add", ".", env=env)
        self.write("app.txt", "TOKEN=REPLACE_ME\n")
        with patch.dict(os.environ, env, clear=True):
            result = run_guard(self.repo, "staged", SCANNER)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["index"], "alternate")
        self.assertEqual(self.scan()["status"], "passed")

    def test_binary_diff_attribute_does_not_hide_staged_token(self):
        self.write(".gitattributes", "app.txt -diff\n")
        self.write("app.txt", "TOKEN=" + TOKEN + "\n")
        self.git("add", ".")
        self.assertEqual(self.scan()["status"], "failed")

    def test_inline_allow_and_repo_config_do_not_bypass(self):
        self.write("app.txt", "TOKEN=" + TOKEN + " # gitleaks:allow\n")
        self.write(".gitleaks.toml", 'title="disable all normal rules"\n[[rules]]\nid="never"\nregex="THIS_PATTERN_NEVER_MATCHES_ANYTHING"\n')
        self.git("add", ".")
        self.assertEqual(self.scan()["status"], "failed")

    def test_ignore_fingerprint_does_not_bypass_export_or_history(self):
        self.write("app.txt", "TOKEN=" + TOKEN + "\n")
        self.commit()
        sha = self.git("rev-parse", "HEAD").stdout.decode().strip()
        self.write(".gitleaksignore", "app.txt:github-pat:1\n" + sha + ":app.txt:github-pat:1\n")
        self.git("add", ".gitleaksignore")
        self.assertEqual(self.scan()["status"], "failed")
        self.assertEqual(self.scan("history")["status"], "failed")

    def test_removed_historical_credential_remains_visible(self):
        self.write("old.env", "TOKEN=" + TOKEN + "\n")
        self.commit()
        self.git("rm", "-q", "old.env")
        self.git("commit", "-qm", "Remove synthetic fixture")
        self.assertEqual(self.scan()["status"], "passed")
        result = self.scan("history")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["counts"]["commits"], 2)
        self.assertTrue(all(x["commit"] for x in result["findings"] if x["rule"] == "github-pat"))

    def test_dummy_private_key_and_signing_filename_block(self):
        self.write("AuthKey_TEST_ONLY.p8", "-----BEGIN PRIVATE KEY-----\n" + "A" * 64 + "\n-----END PRIVATE KEY-----\n")
        self.git("add", ".")
        result = self.scan()
        self.assertEqual(result["status"], "failed")
        self.assertTrue(any(x["rule"] == "tracked-sensitive-path" for x in result["findings"]))

    def test_missing_scanner_is_error(self):
        self.write("readme.txt", "harmless\n")
        self.git("add", ".")
        result = self.scan(scanner=str(self.root / "does-not-exist"))
        self.assertEqual(result["status"], "error")
        self.assertIn("gitleaks-not-installed", result["errors"])

    def test_scanner_errors_never_echo_output(self):
        scanner = self.root / "fake-scanner"
        scanner.write_text("#!/usr/bin/env python3\nimport sys\nif sys.argv[1] == 'version':\n print('8.30.1')\nelse:\n print(" + repr(TOKEN) + ", file=sys.stderr)\n sys.exit(2)\n")
        scanner.chmod(0o700)
        self.write("readme.txt", "harmless\n")
        self.git("add", ".")
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = self.scan(scanner=str(scanner))
        self.assertEqual(result["status"], "error")
        self.assertTrue(TOKEN not in output.getvalue() + json.dumps(result), "Output exposed a synthetic token")

    def test_shallow_history_is_incomplete(self):
        self.write("readme.txt", "harmless\n")
        self.commit()
        self.write("readme.txt", "harmless updated\n")
        self.commit()
        clone = self.root / "shallow"
        proc = subprocess.run(["git", "clone", "-q", "--depth=1", self.repo.as_uri(), str(clone)],
                              capture_output=True, env=self.env)
        self.assertEqual(proc.returncode, 0)
        self.repo = clone
        result = self.scan("history")
        self.assertTrue(result["shallow"])
        self.assertEqual(result["status"], "error")
        self.assertIn("shallow-history-incomplete", result["errors"])

    def test_lfs_pointer_is_incomplete(self):
        self.write("blob.bin", "version https://git-lfs.github.com/spec/v1\noid sha256:" + "0" * 64 + "\nsize 1000\n")
        self.git("add", ".")
        result = self.scan()
        self.assertEqual(result["status"], "error")
        self.assertIn("lfs-object-needs-separate-scan", result["errors"])

    def test_symlink_target_is_not_read(self):
        outside = self.root / "outside.txt"
        outside.write_text("TOKEN=" + TOKEN + "\n")
        (self.repo / "link.txt").symlink_to(outside)
        self.git("add", ".")
        result = self.scan("worktree")
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["counts"]["symlinks_as_text"], 1)

    def test_installer_refuses_existing_hook_and_custom_path(self):
        if not SCANNER:
            self.skipTest("Verified Gitleaks not supplied")
        guard = Path(__file__).with_name("credential_guard.py")
        self.write("scripts/security/credential_guard.py", guard.read_text())
        with self.assertRaises(GuardError):
            install(self.repo, SCANNER)
        self.git("config", "--unset", "core.hooksPath")
        hook = self.repo / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexit 0\n")
        with self.assertRaises(GuardError):
            install(self.repo, SCANNER)
        self.assertEqual(hook.read_text(), "#!/bin/sh\nexit 0\n")

    def test_installed_hook_blocks_real_commit_attempt(self):
        if not SCANNER:
            self.skipTest("Verified Gitleaks not supplied")
        self.git("config", "--unset", "core.hooksPath")
        self.write("scripts/security/credential_guard.py", Path(__file__).with_name("credential_guard.py").read_text())
        install(self.repo, SCANNER)
        self.write("app.txt", "TOKEN=" + TOKEN + "\n")
        self.git("add", ".")
        result = self.git("commit", "-qm", "Must be blocked", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(TOKEN.encode() not in result.stdout + result.stderr, "Hook exposed a synthetic token")
        self.assertNotEqual(self.git("rev-parse", "--verify", "HEAD", check=False).returncode, 0)

    def test_installer_refuses_shared_worktree_hooks(self):
        if not SCANNER:
            self.skipTest("Verified Gitleaks not supplied")
        self.git("config", "--unset", "core.hooksPath")
        self.write("scripts/security/credential_guard.py", Path(__file__).with_name("credential_guard.py").read_text())
        self.commit()
        worktree = self.root / "linked-copy"
        self.git("worktree", "add", "-qb", "fixture-branch", str(worktree))
        with self.assertRaises(GuardError):
            install(worktree, SCANNER)
        self.assertFalse((self.repo / ".git/hooks/pre-commit").exists())

    def test_case_colliding_paths_fail_closed(self):
        self.write("App.txt", "first\n")
        self.write("app.txt", "second\n")
        self.git("add", ".")
        listed = self.git("ls-files", "-z").stdout.split(b"\0")
        if b"App.txt" not in listed or b"app.txt" not in listed:
            self.skipTest("Fixture filesystem folds case before Git index creation")
        result = self.scan()
        self.assertEqual(result["status"], "error")
        self.assertIn("snapshot-path-collision", result["errors"])

    def test_public_certificate_allowed_but_appended_text_blocked(self):
        openssl = shutil.which("openssl")
        if not openssl:
            self.skipTest("OpenSSL not installed")
        key, cert = self.root / "private-fixture.key", self.root / "fixture.crt"
        result = subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                                 "-subj", "/CN=credential-guard-fixture.invalid", "-keyout", str(key), "-out", str(cert)],
                                capture_output=True)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(safe_public_pem(cert.read_bytes()))
        self.assertFalse(safe_public_pem(cert.read_bytes() + b"appended data\n"))
        self.assertFalse(safe_public_pem(key.read_bytes()))
        shutil.copyfile(cert, self.repo / "public.pem")
        self.git("add", ".")
        self.assertEqual(self.scan()["status"], "passed")

    def test_reviewed_findings_remain_visible_with_separate_counts(self):
        options = self.reviewed_fixture()
        result = self.scan(**options)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["counts"]["findings"], 1)
        self.assertEqual(result["counts"]["reviewed"], 1)
        self.assertEqual(result["counts"]["unresolved"], 0)
        self.assertEqual(result["findings"][0]["rule"], "github-pat")
        self.assertTrue(TOKEN not in json.dumps(result), "Review exposed a synthetic value")

    def test_tracked_manifest_never_automatically_creates_trust(self):
        options = self.reviewed_fixture(external=False)
        self.assertEqual(self.scan()["status"], "failed")
        options.pop("trusted_review_sha256")
        result = self.scan(**options)
        self.assertEqual(result["status"], "error")
        self.assertIn("review-trust-pin-required", result["errors"])

    def test_manifest_mutation_with_old_pin_fails_closed(self):
        options = self.reviewed_fixture()
        path = Path(options["external_review_manifest"])
        path.write_bytes(path.read_bytes() + b" ")
        result = self.scan(**options)
        self.assertEqual(result["status"], "error")
        self.assertIn("review-manifest-digest-mismatch", result["errors"])

    def test_changed_file_invalidates_review_even_if_original_match_unchanged(self):
        options = self.reviewed_fixture()
        self.write("app.txt", "TOKEN=" + TOKEN + "\nnew material\n")
        self.git("add", "app.txt")
        result = self.scan(**options)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["counts"]["reviewed"], 0)
        self.assertEqual(result["counts"]["unresolved"], 1)

    def test_review_does_not_exempt_other_file(self):
        options = self.reviewed_fixture()
        self.write("other.txt", "TOKEN=" + TOKEN + "\n")
        self.git("add", "other.txt")
        result = self.scan(**options)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["counts"]["reviewed"], 1)
        self.assertEqual(result["counts"]["unresolved"], 1)

    def test_review_line_must_match_exactly(self):
        options = self.reviewed_fixture()
        document = json.loads(Path(options["external_review_manifest"]).read_text())
        document["entries"][0]["line"] = 2
        options = self.manifest(document["entries"])
        result = self.scan(**options)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["counts"]["reviewed"], 0)

    def test_private_key_and_sensitive_path_rules_cannot_be_reviewed(self):
        for rule in ("private-key", "tracked-sensitive-path", "historical-sensitive-path", "source-sensitive-path"):
            entry = {"rule": rule, "path": "fixture.txt", "line": 1, "content_sha256": "0" * 64,
                     "classification": "synthetic-noncredential-fixture"}
            data = json.dumps({"schema": 1, "entries": [entry]}).encode()
            with self.assertRaises(GuardError):
                parse_review_manifest(data, hashlib.sha256(data).hexdigest())

    def test_review_manifest_rejects_globs_and_duplicate_json_keys(self):
        data = b'{"schema":1,"schema":1,"entries":[]}'
        with self.assertRaises(GuardError):
            parse_review_manifest(data, hashlib.sha256(data).hexdigest())
        entry = {"rule": "github-pat", "path": "*.txt", "line": 1, "content_sha256": "0" * 64,
                 "classification": "synthetic-noncredential-fixture"}
        data = json.dumps({"schema": 1, "entries": [entry]}).encode()
        with self.assertRaises(GuardError):
            parse_review_manifest(data, hashlib.sha256(data).hexdigest())

    def test_staged_manifest_uses_index_despite_different_worktree_bytes(self):
        options = self.reviewed_fixture(external=False)
        self.write(options["review_manifest"], '{"schema":1,"entries":[]}\n')
        self.assertEqual(self.scan(**options)["status"], "passed")
        result = self.scan("worktree", **options)
        self.assertEqual(result["status"], "error")
        self.assertIn("review-manifest-digest-mismatch", result["errors"])

    def test_review_hash_is_never_taken_from_cleaned_worktree(self):
        options = self.reviewed_fixture()
        self.write("app.txt", "harmless worktree\n")
        document = json.loads(Path(options["external_review_manifest"]).read_text())
        document["entries"][0]["content_sha256"] = hashlib.sha256((self.repo / "app.txt").read_bytes()).hexdigest()
        options = self.manifest(document["entries"])
        result = self.scan(**options)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["counts"]["reviewed"], 0)

    def test_alternate_index_content_does_not_inherit_default_index_review(self):
        if not SCANNER:
            self.skipTest("Verified Gitleaks not supplied")
        options = self.reviewed_fixture()
        alternate = self.root / "review-alternate-index"
        shutil.copyfile(self.repo / ".git/index", alternate)
        env = dict(self.env, GIT_INDEX_FILE=str(alternate))
        self.write("app.txt", "TOKEN=" + TOKEN + "\nchanged in alternate index\n")
        self.git("add", "app.txt", env=env)
        with patch.dict(os.environ, env, clear=True):
            result = run_guard(self.repo, "staged", SCANNER, **options)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["counts"]["reviewed"], 0)
        self.assertEqual(self.scan(**options)["status"], "passed")

    def test_history_review_hash_uses_exact_historical_blob(self):
        options = self.reviewed_fixture()
        self.commit()
        self.git("rm", "-q", "app.txt")
        self.git("commit", "-qm", "Remove synthetic fixture")
        result = self.scan("history", **options)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["counts"]["reviewed"], 1)
        self.assertTrue(result["reviewed_findings"][0]["commit"])

    def test_external_guard_review_hook_preserves_index_and_accepts_only_reviewed_bytes(self):
        if not SCANNER:
            self.skipTest("Verified Gitleaks not supplied")
        options = self.reviewed_fixture()
        self.git("config", "--unset", "core.hooksPath")
        before = (self.repo / ".git/index").read_bytes()
        installed = install(self.repo, SCANNER, guard_path=str(self.stable_guard()), **options)
        self.assertEqual(installed["status"], "installed")
        self.assertEqual((self.repo / ".git/index").read_bytes(), before)
        accepted = self.git("commit", "-qm", "Reviewed synthetic fixture", check=False)
        self.assertEqual(accepted.returncode, 0)
        self.assertTrue(TOKEN.encode() not in accepted.stdout + accepted.stderr, "Hook exposed a synthetic value")
        self.write("app.txt", "TOKEN=" + TOKEN + "\nchanged\n")
        self.git("add", "app.txt")
        blocked = self.git("commit", "-qm", "Must remain blocked", check=False)
        self.assertNotEqual(blocked.returncode, 0)

    def test_hook_rejects_changed_guard_even_with_unchanged_manifest(self):
        if not SCANNER:
            self.skipTest("Verified Gitleaks not supplied")
        options = self.reviewed_fixture()
        self.git("config", "--unset", "core.hooksPath")
        guard = self.stable_guard()
        install(self.repo, SCANNER, guard_path=str(guard), **options)
        guard.write_text(guard.read_text() + "\n# Changed bytes require explicit reviewed reinstall.\n")
        result = self.git("commit", "-qm", "Must be blocked", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"hook-guard-digest-mismatch", result.stdout + result.stderr)

    def test_hook_rejects_changed_external_manifest(self):
        if not SCANNER:
            self.skipTest("Verified Gitleaks not supplied")
        options = self.reviewed_fixture()
        self.git("config", "--unset", "core.hooksPath")
        install(self.repo, SCANNER, guard_path=str(self.stable_guard()), **options)
        path = Path(options["external_review_manifest"])
        path.write_text(path.read_text() + " ")
        result = self.git("commit", "-qm", "Must be blocked", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"review-manifest-digest-mismatch", result.stdout + result.stderr)

    def test_recognized_legacy_hook_upgrade_requires_exact_recorded_digest(self):
        if not SCANNER:
            self.skipTest("Verified Gitleaks not supplied")
        self.git("config", "--unset", "core.hooksPath")
        guard = self.stable_guard()
        hook = self.repo / ".git/hooks/pre-commit"
        previous = legacy_hook_contents(str(Path(SCANNER).resolve())).encode()
        hook.write_bytes(previous)
        with self.assertRaises(GuardError):
            install(self.repo, SCANNER, guard_path=str(guard))
        with self.assertRaises(GuardError):
            install(self.repo, SCANNER, guard_path=str(guard), upgrade_from_hook_sha256="0" * 64)
        digest = hashlib.sha256(previous).hexdigest()
        result = install(self.repo, SCANNER, guard_path=str(guard), upgrade_from_hook_sha256=digest)
        self.assertEqual(result["status"], "upgraded")
        self.assertEqual((hook.parent / ("pre-commit.credential-guard-" + digest + ".bak")).read_bytes(), previous)
        self.assertEqual(install(self.repo, SCANNER, guard_path=str(guard))["status"], "already-installed")

    def test_hook_prefix_spoof_cannot_authorize_overwrite(self):
        if not SCANNER:
            self.skipTest("Verified Gitleaks not supplied")
        self.git("config", "--unset", "core.hooksPath")
        hook = self.repo / ".git/hooks/pre-commit"
        previous = b"#!/bin/sh\n# credential-guard-hook-v2\nexit 0\n"
        hook.write_bytes(previous)
        with self.assertRaises(GuardError):
            install(self.repo, SCANNER, guard_path=str(self.stable_guard()),
                    upgrade_from_hook_sha256=hashlib.sha256(previous).hexdigest())
        self.assertEqual(hook.read_bytes(), previous)

    def test_v2_hook_upgrade_requires_prior_pin_and_preserves_backup(self):
        if not SCANNER:
            self.skipTest("Verified Gitleaks not supplied")
        self.git("config", "--unset", "core.hooksPath")
        guard = self.stable_guard()
        old = install(self.repo, SCANNER, guard_path=str(guard))
        guard.write_text(guard.read_text() + "\n# Synthetic reviewed tool update.\n")
        with self.assertRaises(GuardError):
            install(self.repo, SCANNER, guard_path=str(guard))
        new = install(self.repo, SCANNER, guard_path=str(guard), upgrade_from_hook_sha256=old["hook_sha256"])
        self.assertEqual(new["status"], "upgraded")
        self.assertNotEqual(new["guard_sha256"], old["guard_sha256"])

    def test_stable_shared_hook_scans_linked_worktree_root(self):
        if not SCANNER:
            self.skipTest("Verified Gitleaks not supplied")
        self.write("readme.txt", "harmless\n")
        self.commit()
        self.git("config", "--unset", "core.hooksPath")
        linked = self.root / "linked"
        self.git("worktree", "add", "-qb", "linked-fixture", str(linked))
        install(self.repo, SCANNER, guard_path=str(self.stable_guard()))
        (linked / "app.txt").write_text("TOKEN=" + TOKEN + "\n")
        subprocess.run(["git", "-C", str(linked), "add", "app.txt"], capture_output=True, check=True, env=self.env)
        blocked = subprocess.run(["git", "-C", str(linked), "commit", "-qm", "Must be blocked"], capture_output=True, env=self.env)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn(b"github-pat", blocked.stdout + blocked.stderr)
        self.assertFalse((self.repo / "app.txt").exists())

    def test_manual_source_scan_includes_dist_without_creating_git(self):
        shutil.rmtree(self.repo / ".git")
        self.write("dist/app.js", "TOKEN=" + TOKEN + "\n")
        result = self.scan("source")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["counts"]["files_exported"], 1)
        self.assertEqual(result["index"], "not-applicable")
        self.assertIsNone(result["shallow"])
        self.assertEqual(result["head"], "")
        self.assertFalse(result["source_scope"]["git_commit_enforcement"])
        self.assertFalse(result["source_scope"]["history_verified"])
        self.assertFalse((self.repo / ".git").exists())

    def test_source_sensitive_local_files_are_reported_without_reading_but_examples_are_scanned(self):
        shutil.rmtree(self.repo / ".git")
        self.write(".env.local", "TOKEN=" + TOKEN + "\n")
        self.write(".env.example", "TOKEN=" + TOKEN + "\n")
        original = Path.read_bytes
        read_secret = []
        def checked_read(path):
            if path == self.repo / ".env.local":
                read_secret.append(True)
                raise PermissionError("Fixture content must not be read")
            return original(path)
        with patch.object(Path, "read_bytes", checked_read):
            result = self.scan("source")
        self.assertFalse(read_secret)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["source_scope"]["omitted_files"], 1)
        self.assertEqual(result["source_scope"]["omissions"][0]["path"], ".env.local")
        self.assertTrue(any(f["path"] == ".env.example" for f in result["findings"]))
        self.assertTrue(TOKEN not in json.dumps(result), "Source report exposed a synthetic value")

    def test_source_scope_records_dependency_archive_and_nested_project_omissions(self):
        shutil.rmtree(self.repo / ".git")
        for path in ("node_modules/example/file.txt", "Server/app.txt", "archive.zip"):
            self.write(path, "TOKEN=" + TOKEN + "\n")
        self.write("dist/app.js", "harmless source\n")
        result = self.scan("source", exclude_dirs=["Server"])
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["counts"]["files_exported"], 1)
        self.assertEqual(result["source_scope"]["omitted_files"], 1)
        self.assertEqual(result["source_scope"]["omitted_directories"], 2)
        self.assertEqual({x["path"] for x in result["source_scope"]["omissions"]},
                         {"node_modules", "Server", "archive.zip"})

    def test_source_never_follows_directory_or_file_symlinks(self):
        shutil.rmtree(self.repo / ".git")
        outside = self.root / "outside-source"
        outside.mkdir()
        (outside / "app.txt").write_text("TOKEN=" + TOKEN + "\n")
        (self.repo / "linked-dir").symlink_to(outside, target_is_directory=True)
        (self.repo / "linked-file.txt").symlink_to(outside / "app.txt")
        result = self.scan("source")
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["counts"]["symlinks_as_text"], 2)

    def test_source_unreadable_file_is_explicit_incomplete_error(self):
        shutil.rmtree(self.repo / ".git")
        self.write("wrangler.jsonc", "fixture\n")
        original = Path.read_bytes
        def unreadable(path):
            if path == self.repo / "wrangler.jsonc":
                raise PermissionError("Synthetic unreadable file")
            return original(path)
        with patch.object(Path, "read_bytes", unreadable):
            result = self.scan("source")
        self.assertEqual(result["status"], "error")
        self.assertIn("source-file-unreadable", result["errors"])
        self.assertEqual(result["source_scope"]["unreadable_paths"], ["wrangler.jsonc"])

    def test_source_limit_and_empty_scope_fail_closed(self):
        shutil.rmtree(self.repo / ".git")
        self.assertEqual(self.scan("source")["status"], "error")
        self.write("a.txt", "harmless\n")
        self.write("b.txt", "harmless\n")
        with patch("credential_guard.MAX_SOURCE_FILES", 1):
            result = self.scan("source")
        self.assertEqual(result["status"], "error")
        self.assertIn("source-scope-limit-exceeded", result["errors"])

    def test_source_supports_external_content_bound_review_only(self):
        options = self.reviewed_fixture()
        shutil.rmtree(self.repo / ".git")
        result = self.scan("source", **options)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["counts"]["reviewed"], 1)
        self.write("app.txt", "TOKEN=" + TOKEN + "\nchanged source\n")
        self.assertEqual(self.scan("source", **options)["status"], "failed")

    def test_source_private_pem_remains_blocked(self):
        shutil.rmtree(self.repo / ".git")
        self.write("test.pem", "-----BEGIN PRIVATE KEY-----\n" + "A" * 64 + "\n-----END PRIVATE KEY-----\n")
        result = self.scan("source")
        self.assertEqual(result["status"], "failed")
        self.assertTrue(any(x["rule"] == "source-sensitive-path" for x in result["findings"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
