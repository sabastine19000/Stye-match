#!/usr/bin/env python3
"""Offline, fail-closed credential checks. Output contains metadata, never matches."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata

EXPECTED_VERSION = "8.30.1"
MAX_BLOB_BYTES = 256 * 1024 * 1024
MAX_REVIEW_BYTES = 1024 * 1024
MAX_SOURCE_FILES = 20000
MAX_SOURCE_BYTES = 512 * 1024 * 1024
MAX_SOURCE_DEPTH = 64
SOURCE_EXCLUDED_DIRS = {
    ".git", "node_modules", ".next", ".nuxt", ".venv", "venv", "__pycache__",
    "pods", "carthage", "deriveddata", ".build", "build", "target", ".swiftpm",
    ".wrangler", ".cache", ".npm", ".pnpm-store", ".sites-runtime", "vendor",
    "archive", "archives", "backup", "backups",
}
SOURCE_ARCHIVE_SUFFIXES = (".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".dmg", ".iso")
REVIEW_CLASSIFICATIONS = {
    "public-client-identifier", "browser-storage-namespace", "source-content-hash",
    "synthetic-noncredential-fixture", "noncredential-code-expression",
}
NON_REVIEWABLE_RULES = {"tracked-sensitive-path", "historical-sensitive-path", "source-sensitive-path", "private-key"}


class GuardError(Exception):
    """Only fixed, non-sensitive error codes are permitted here."""


def clean_env():
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GIT_", "GITLEAKS_"))}
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1",
                "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "protocol.allow", "GIT_CONFIG_VALUE_0": "never",
                "GIT_CONFIG_KEY_1": "core.fsmonitor", "GIT_CONFIG_VALUE_1": "false"})
    # Git supplies a temporary index to hooks for partial/--only commits. Preserve
    # that exact index, resolving relative paths before commands change directory.
    if os.environ.get("GIT_INDEX_FILE"):
        env["GIT_INDEX_FILE"] = str(Path(os.environ["GIT_INDEX_FILE"]).resolve())
    return env


def command(args, *, cwd=None, timeout=300, input=None):
    try:
        return subprocess.run(args, cwd=cwd, input=input, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=clean_env(), timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise GuardError("command-unavailable-or-timeout") from None


def git(repo, *args, check=True):
    result = command(["git", "-C", str(repo), *args])
    if check and result.returncode:
        raise GuardError("git-read-failed")
    return result


def safe_path(value):
    # File names may themselves contain tokens; do not echo credential-like names.
    value = str(value).replace("\\", "/")
    pieces = []
    for part in value.split("/"):
        if (len(part) > 180 or re.search(r"(?:gh[pousr]_|github_pat_|sk-(?:proj-)?|sk_(?:live|test)_|[AR]KIA|ASIA)[A-Za-z0-9_-]{16,}", part)
                or any(ord(c) < 32 for c in part)):
            pieces.append("[redacted-filename]")
        else:
            pieces.append(part)
    return "/".join(pieces)


def sensitive_path(path):
    name = PurePosixPath(path).name.lower()
    example = name.endswith((".example", ".sample", ".template"))
    env_file = name == ".env" or name.startswith(".env.")
    dev_file = name == ".dev.vars" or name.startswith(".dev.vars.")
    config_file = name.startswith("secrets") and (name.endswith(".xcconfig") or ".xcconfig." in name)
    if env_file or dev_file or config_file:
        return not example
    return (name.endswith((".p8", ".p12", ".pfx", ".pem", ".key", ".jks", ".keystore"))
            or name in {".eval-token", ".credentials", ".api-key", ".token"}
            or name in {"credentials.json", "service-account.json", "service_account.json"}
            or bool(re.match(r"service[-_]account[._-].*\.json$", name)))


def safe_public_pem(data):
    """Accept only complete, parseable public objects; never appended text or keys."""
    if len(data) > 1024 * 1024:
        return False
    openssl = shutil.which("openssl")
    if not openssl:
        return False
    pattern = re.compile(rb"\s*-----BEGIN (CERTIFICATE|PUBLIC KEY|RSA PUBLIC KEY)-----\r?\n"
                         rb"[A-Za-z0-9+/=\r\n]+-----END \1-----\s*")
    offset = 0
    found = False
    for match in pattern.finditer(data):
        if match.start() != offset:
            return False
        kind = match.group(1)
        args = ([openssl, "x509", "-noout"] if kind == b"CERTIFICATE" else
                [openssl, "rsa", "-RSAPublicKey_in", "-noout"] if kind == b"RSA PUBLIC KEY" else
                [openssl, "pkey", "-pubin", "-noout"])
        if command(args, input=match.group(0), timeout=15).returncode:
            return False
        offset = match.end()
        found = True
    return found and offset == len(data)


def finding(rule, path, line=0, commit=""):
    rule = rule if re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", str(rule)) else "scanner-rule"
    commit = commit if re.fullmatch(r"[0-9a-fA-F]{7,64}", str(commit)) else ""
    return {"rule": rule, "path": safe_path(path), "line": max(0, int(line or 0)), "commit": commit}


def review_path(value):
    """Review entries are exact, printable paths, never globs or traversal."""
    if not isinstance(value, str) or not value or "\\" in value:
        raise GuardError("review-path-invalid")
    path = PurePosixPath(value)
    if (path.is_absolute() or str(path) != value or any(p in {".", "..", ".git"} for p in path.parts)
            or any(c in value for c in "*?[]") or safe_path(value) != value):
        raise GuardError("review-path-invalid")
    return value


def no_duplicate_json_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise GuardError("review-manifest-duplicate-key")
        result[key] = value
    return result


def parse_review_manifest(data, pin):
    """A trust pin is supplied outside source control, never read from the manifest."""
    if not isinstance(pin, str) or not re.fullmatch(r"[0-9a-f]{64}", pin):
        raise GuardError("review-trust-pin-invalid")
    if len(data) > MAX_REVIEW_BYTES:
        raise GuardError("review-manifest-too-large")
    if hashlib.sha256(data).hexdigest() != pin:
        raise GuardError("review-manifest-digest-mismatch")
    try:
        document = json.loads(data, object_pairs_hook=no_duplicate_json_keys)
    except (ValueError, UnicodeError):
        raise GuardError("review-manifest-invalid") from None
    if (not isinstance(document, dict) or set(document) != {"schema", "entries"}
            or type(document["schema"]) is not int or document["schema"] != 1
            or not isinstance(document["entries"], list) or len(document["entries"]) > 10000):
        raise GuardError("review-manifest-invalid")
    seen, entries = set(), []
    required = {"rule", "path", "line", "content_sha256", "classification"}
    for entry in document["entries"]:
        if not isinstance(entry, dict) or not required <= set(entry) or set(entry) - required - {"commit"}:
            raise GuardError("review-entry-invalid")
        if (not isinstance(entry["rule"], str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", entry["rule"])
                or entry["rule"] in NON_REVIEWABLE_RULES):
            raise GuardError("review-rule-not-permitted")
        review_path(entry["path"])
        if (type(entry["line"]) is not int or entry["line"] < 1
                or not isinstance(entry["content_sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", entry["content_sha256"])
                or not isinstance(entry["classification"], str)
                or entry["classification"] not in REVIEW_CLASSIFICATIONS
                or ("commit" in entry and (not isinstance(entry["commit"], str)
                    or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", entry["commit"])))):
            raise GuardError("review-entry-invalid")
        identity = (entry["rule"], entry["path"], entry["line"], entry["content_sha256"], entry.get("commit", ""))
        if identity in seen:
            raise GuardError("review-entry-duplicate")
        seen.add(identity)
        entries.append(entry)
    return entries


def read_blob(repo, object_name, limit=MAX_BLOB_BYTES):
    size = git(repo, "cat-file", "-s", object_name)
    if int(size.stdout.strip()) > limit:
        raise GuardError("review-content-too-large")
    return git(repo, "cat-file", "blob", object_name).stdout


def load_reviews(repo, mode, review_manifest=None, trusted_review_sha256=None, external_review_manifest=None):
    if not review_manifest and not external_review_manifest:
        if trusted_review_sha256:
            raise GuardError("review-manifest-required")
        return []
    if review_manifest and external_review_manifest:
        raise GuardError("review-manifest-source-ambiguous")
    if not trusted_review_sha256:
        raise GuardError("review-trust-pin-required")
    if mode == "source" and review_manifest:
        raise GuardError("source-mode-requires-external-review-manifest")
    if external_review_manifest:
        path = Path(external_review_manifest)
        if not path.is_absolute() or path.is_symlink() or not path.is_file():
            raise GuardError("external-review-manifest-unavailable")
        if path.stat().st_size > MAX_REVIEW_BYTES:
            raise GuardError("review-manifest-too-large")
        data = path.read_bytes()
    else:
        name = review_path(review_manifest)
        matches = [(file_mode, oid) for file_mode, oid, path in index_entries(repo) if path == name]
        if len(matches) != 1 or matches[0][0] not in {"100644", "100755"}:
            raise GuardError("review-manifest-not-tracked-regular-file")
        if mode == "worktree":
            path = repo / name
            if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(repo):
                raise GuardError("review-manifest-worktree-unavailable")
            if path.stat().st_size > MAX_REVIEW_BYTES:
                raise GuardError("review-manifest-too-large")
            data = path.read_bytes()
        else:
            data = read_blob(repo, matches[0][1], MAX_REVIEW_BYTES)
    return parse_review_manifest(data, trusted_review_sha256)


def apply_reviews(result, reviews, repo, digests):
    """Keep raw finding metadata; only exact trusted matches alter the gate result."""
    reviewed = []
    for item in result["findings"]:
        if item["rule"] in NON_REVIEWABLE_RULES:
            continue
        candidates = [entry for entry in reviews
                      if entry["rule"] == item["rule"] and entry["path"] == item["path"]
                      and entry["line"] == item["line"]
                      and (not entry.get("commit") or entry["commit"] == item["commit"])]
        if not candidates:
            continue
        if result["mode"] == "history":
            if not item["commit"]:
                continue
            # The scanner's commit identifies the exact historical file, never HEAD.
            identity = (item["commit"], item["path"])
            if identity not in digests:
                data = read_blob(repo, item["commit"] + ":" + item["path"])
                digests[identity] = hashlib.sha256(data).hexdigest()
            digest = digests[identity]
        else:
            digest = digests.get(item["path"])
        entry = next((entry for entry in candidates if entry["content_sha256"] == digest), None)
        if entry:
            reviewed.append({**item, "classification": entry["classification"], "content_sha256": digest})
    result["reviewed_findings"] = reviewed
    result["counts"]["reviewed"] = len(reviewed)
    result["counts"]["unresolved"] = len(result["findings"]) - len(reviewed)


def index_entries(repo):
    entries = []
    for record in git(repo, "ls-files", "--stage", "-z").stdout.split(b"\0"):
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        mode, oid, stage = meta.decode("ascii").split()
        if stage != "0":
            raise GuardError("unmerged-index")
        name = os.fsdecode(path)
        p = PurePosixPath(name)
        if p.is_absolute() or ".." in p.parts or ".git" in p.parts:
            raise GuardError("unsafe-index-path")
        if mode == "160000":
            raise GuardError("submodule-needs-separate-scan")
        entries.append((mode, oid, name))
    return entries


def source_entries(repo, result, exclude_dirs):
    """An explicit manual source scope; never initializes Git or reads local secrets."""
    configured = {review_path(path) for path in exclude_dirs}
    scope = {"kind": "bounded-manual-source", "git_commit_enforcement": False, "history_verified": False,
             "configured_excluded_directories": sorted(configured),
             "default_excluded_directory_names": sorted(SOURCE_EXCLUDED_DIRS),
             "archive_suffixes_omitted": list(SOURCE_ARCHIVE_SUFFIXES),
             "credential_files_omitted_by_name_without_reading": True,
             "pem_policy": "PEM bytes are inspected to distinguish public objects from private keys.",
             "limits": {"files": MAX_SOURCE_FILES, "bytes": MAX_SOURCE_BYTES, "depth": MAX_SOURCE_DEPTH},
             "omitted_files": 0, "omitted_directories": 0, "omissions": [], "unreadable_paths": []}
    result["source_scope"] = scope
    entries, total_bytes = [], 0

    def omit(path, reason, directory=False):
        scope["omitted_directories" if directory else "omitted_files"] += 1
        scope["omissions"].append({"path": safe_path(path), "reason": reason,
                                   "kind": "directory" if directory else "file"})

    def add(path, relative):
        nonlocal total_bytes
        if sensitive_path(relative) and not relative.lower().endswith(".pem"):
            omit(relative, "local-credential-filename-not-read")
            return
        if relative.lower().endswith(SOURCE_ARCHIVE_SUFFIXES):
            omit(relative, "archive-not-expanded-or-read")
            return
        try:
            info = path.lstat()
            is_link = path.is_symlink()
            if not is_link and not path.is_file():
                raise GuardError("source-file-type-unsupported")
        except OSError:
            scope["unreadable_paths"].append(safe_path(relative))
            raise GuardError("source-file-unreadable") from None
        if info.st_size > MAX_BLOB_BYTES:
            raise GuardError("source-file-too-large")
        total_bytes += info.st_size
        if len(entries) >= MAX_SOURCE_FILES or total_bytes > MAX_SOURCE_BYTES:
            raise GuardError("source-scope-limit-exceeded")
        entries.append(("120000" if is_link else "100644", "", relative))

    def walk_error(error):
        try:
            relative = Path(error.filename).relative_to(repo).as_posix()
        except (ValueError, TypeError):
            relative = "[unavailable-directory]"
        scope["unreadable_paths"].append(safe_path(relative))
        raise GuardError("source-directory-unreadable")

    for current, directories, files in os.walk(repo, topdown=True, followlinks=False, onerror=walk_error):
        parent = Path(current)
        depth = len(parent.relative_to(repo).parts)
        if depth > MAX_SOURCE_DEPTH:
            raise GuardError("source-scope-limit-exceeded")
        retained = []
        for name in sorted(directories):
            path = parent / name
            relative = path.relative_to(repo).as_posix()
            if relative in configured:
                omit(relative, "configured-nested-project-exclusion", True)
            elif name.casefold() in SOURCE_EXCLUDED_DIRS:
                omit(relative, "dependency-runtime-cache-or-archive-directory", True)
            elif path.is_symlink():
                add(path, relative)  # Link text only; never traversed.
            else:
                retained.append(name)
        directories[:] = retained
        for name in sorted(files):
            path = parent / name
            add(path, path.relative_to(repo).as_posix())
    if not entries:
        raise GuardError("source-scope-empty")
    return entries


def worktree_bytes(repo, name, source_scope):
    source = repo / name
    try:
        if not source.parent.resolve().is_relative_to(repo):
            raise GuardError("worktree-path-escapes-repository")
        if source.is_symlink():
            return os.fsencode(os.readlink(source))
        if not source.exists():
            if source_scope is not None:
                raise GuardError("source-file-disappeared-during-scan")
            return None  # A working-tree deletion is absent in this mode.
        if not source.is_file():
            raise GuardError("worktree-file-type-unsupported")
        if source.stat().st_size > MAX_BLOB_BYTES:
            raise GuardError("file-too-large-for-guard")
        return source.read_bytes()
    except OSError:
        if source_scope is not None:
            source_scope["unreadable_paths"].append(safe_path(name))
            raise GuardError("source-file-unreadable") from None
        raise


def export_snapshot(repo, entries, target, mode, source_scope=None):
    mappings = {}
    digests = {}
    exported = 0
    exported_bytes = 0
    policy_findings = []
    symlinks = 0
    seen_paths = set()
    # Keep original ignore-file content in the scan under a neutral filename.
    # Gitleaks otherwise loads source/.gitleaksignore even with an explicit ignore path.
    rename = ".credential-guard-original-ignore-file"
    if any(rename in [part.casefold() for part in PurePosixPath(p).parts] for _, _, p in entries):
        raise GuardError("reserved-snapshot-path")
    proc = None
    try:
        if mode == "staged":
            proc = subprocess.Popen(["git", "-C", str(repo), "cat-file", "--batch"],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, env=clean_env())
        for file_mode, oid, name in entries:
            if mode == "staged":
                proc.stdin.write((oid + "\n").encode("ascii"))
                proc.stdin.flush()
                header = proc.stdout.readline().split()
                if len(header) != 3 or header[1] != b"blob":
                    raise GuardError("index-object-unreadable")
                size = int(header[2])
                if size > MAX_BLOB_BYTES:
                    raise GuardError("file-too-large-for-guard")
                data = proc.stdout.read(size)
                if len(data) != size or proc.stdout.read(1) != b"\n":
                    raise GuardError("index-object-truncated")
            else:
                data = worktree_bytes(repo, name, source_scope)
                if data is None:
                    continue
            if data.startswith(b"version https://git-lfs.github.com/spec/v1\n"):
                raise GuardError("lfs-object-needs-separate-scan")
            exported_bytes += len(data)
            if mode == "source" and exported_bytes > MAX_SOURCE_BYTES:
                raise GuardError("source-scope-limit-exceeded")
            if file_mode == "120000":
                symlinks += 1
            pieces = [rename if part.casefold() == ".gitleaksignore" else part for part in PurePosixPath(name).parts]
            renamed = "/".join(pieces)
            collision_key = unicodedata.normalize("NFC", renamed).casefold()
            if collision_key in seen_paths:
                raise GuardError("snapshot-path-collision")
            seen_paths.add(collision_key)
            destination = target / renamed
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
            if sensitive_path(name):
                if not (name.lower().endswith(".pem") and safe_public_pem(data)):
                    policy_findings.append(finding("source-sensitive-path" if mode == "source" else "tracked-sensitive-path", name))
            mappings[renamed] = name
            digests[name] = hashlib.sha256(data).hexdigest()
            exported += 1
    finally:
        if proc:
            proc.stdin.close()
            proc.stdout.close()
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=10)
    return mappings, exported, policy_findings, symlinks, digests, exported_bytes


def run_guard(repo, mode, scanner="gitleaks", expected_version=EXPECTED_VERSION, trusted_config=None,
              review_manifest=None, trusted_review_sha256=None, external_review_manifest=None, exclude_dirs=None):
    result = {"schema": 2, "mode": mode, "status": "error", "expected_version": expected_version, "scanner_version": None,
              "shallow": None, "head": "", "index": "alternate" if os.environ.get("GIT_INDEX_FILE") else "default",
              "counts": {"files_exported": 0, "bytes_exported": 0, "commits": 0, "findings": 0, "reviewed": 0, "unresolved": 0, "symlinks_as_text": 0},
              "findings": [], "reviewed_findings": [], "errors": [],
              "review_policy": {"active": False, "entries": 0, "source": "none"},
              "limitations": ["Available local refs only; no credential-validity checks.",
                              "Compressed archives are not expanded; binary payloads and LFS objects need separate review.",
                              "Symlink link text is scanned; symlink targets are never followed.",
                              "Worktree mode includes tracked paths only; ignored and untracked local files are not exported."]}
    try:
        if mode not in {"staged", "worktree", "history", "source"}:
            raise GuardError("unsupported-mode")
        repo = Path(repo).resolve()
        if mode == "source":
            if not repo.is_dir():
                raise GuardError("source-root-unavailable")
            result["index"] = "not-applicable"
            result["limitations"].append("Source mode is a bounded manual file scan, not Git commit enforcement or history verification.")
        else:
            if exclude_dirs:
                raise GuardError("source-exclusions-require-source-mode")
            if os.environ.get("GIT_INDEX_FILE") and not Path(os.environ["GIT_INDEX_FILE"]).is_file():
                raise GuardError("selected-index-unavailable")
            top = git(repo, "rev-parse", "--show-toplevel").stdout.strip()
            if not top:
                raise GuardError("repository-unavailable")
            repo = Path(os.fsdecode(top)).resolve()
            result["shallow"] = git(repo, "rev-parse", "--is-shallow-repository").stdout.strip() == b"true"
            if mode == "history" and result["shallow"]:
                result["errors"].append("shallow-history-incomplete")
            head = git(repo, "rev-parse", "--verify", "HEAD", check=False)
            if head.returncode == 0:
                result["head"] = head.stdout.decode("ascii").strip()
        reviews = load_reviews(repo, mode, review_manifest, trusted_review_sha256, external_review_manifest)
        if review_manifest or external_review_manifest:
            result["review_policy"] = {"active": True, "entries": len(reviews),
                                       "source": "external" if external_review_manifest else
                                                 "worktree" if mode == "worktree" else "index",
                                       "trusted_manifest_sha256": trusted_review_sha256}
        executable = shutil.which(scanner)
        if not executable:
            raise GuardError("gitleaks-not-installed")
        version = command([executable, "version"])
        version_match = re.search(rb"(?<!\d)v?(\d+\.\d+\.\d+)(?!\d)", version.stdout)
        if version_match:
            result["scanner_version"] = version_match.group(1).decode()
        if version.returncode or not version_match or version_match.group(1).decode() != expected_version:
            raise GuardError("gitleaks-version-mismatch")
        with tempfile.TemporaryDirectory(prefix="credential-guard-") as tmp:
            private = Path(tmp)
            os.chmod(private, 0o700)
            defaults = private / "trusted-defaults.toml"
            defaults.write_text('title = "Local credential guard defaults"\n[extend]\nuseDefault = true\n')
            config = Path(trusted_config).resolve() if trusted_config else defaults
            if not config.is_file():
                raise GuardError("trusted-config-unavailable")
            ignore = private / "empty-ignore"
            ignore.write_text("")
            report = private / "findings.json"
            mappings = {}
            digests = {}
            if mode == "history":
                # This never fetches a network remote. The private mirror removes working-tree
                # scanner controls and preserves every locally available ref without hardlinks.
                target = private / "history.git"
                copied = command(["git", "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
                                  "clone", "--mirror", "--no-hardlinks", str(repo), str(target)], cwd=private)
                if copied.returncode:
                    raise GuardError("local-history-copy-failed")
                result["counts"]["commits"] = int(git(target, "rev-list", "--all", "--count").stdout.strip() or b"0")
                names = git(target, "log", "--all", "--format=", "--name-only", "-z", "--no-renames").stdout
                for item in set(names.split(b"\0")):
                    if item:
                        path = os.fsdecode(item)
                        if sensitive_path(path):
                            result["findings"].append(finding("historical-sensitive-path", path))
                scan_args = ["git", str(target), "--log-opts=--all --full-history -m --text --no-ext-diff --no-textconv"]
            else:
                target = private / "snapshot"
                target.mkdir()
                entries = source_entries(repo, result, exclude_dirs or []) if mode == "source" else index_entries(repo)
                mappings, exported, policy_findings, symlinks, digests, exported_bytes = export_snapshot(
                    repo, entries, target, mode, result.get("source_scope"))
                result["findings"].extend(policy_findings)
                result["counts"]["files_exported"] = exported
                result["counts"]["bytes_exported"] = exported_bytes
                result["counts"]["symlinks_as_text"] = symlinks
                scan_args = ["dir", str(target)]
            args = [executable, *scan_args, "--redact=100", "--no-banner", "--log-level=error",
                    "--ignore-gitleaks-allow", "--gitleaks-ignore-path=" + str(ignore),
                    "--config=" + str(config), "--report-format=json", "--report-path=" + str(report),
                    "--max-target-megabytes=0", "--max-archive-depth=0", "--max-decode-depth=3"]
            args.append("--exit-code=3")
            scan = command(args, cwd=private)
            if scan.returncode not in (0, 3) or scan.stderr.strip():
                raise GuardError("gitleaks-scan-failed")
            if not report.is_file():
                raise GuardError("gitleaks-report-missing")
            try:
                records = json.loads(report.read_text())
                if records is None:
                    records = []
                if not isinstance(records, list):
                    raise ValueError()
                for record in records:
                    if not isinstance(record, dict) or not isinstance(record.get("File"), str) or not record.get("RuleID"):
                        raise ValueError()
                    filename = record["File"]
                    prefix = str(target) + os.sep
                    if filename.startswith(prefix):
                        filename = filename[len(prefix):]
                    filename = mappings.get(filename, filename)
                    result["findings"].append(finding(record["RuleID"], filename,
                                                      record.get("StartLine", 0), record.get("Commit", "")))
            except (ValueError, TypeError, KeyError, OSError):
                raise GuardError("gitleaks-report-invalid") from None
            if scan.returncode == 3 and not records:
                raise GuardError("gitleaks-inconsistent-result")
        unique = {json.dumps(f, sort_keys=True): f for f in result["findings"]}
        result["findings"] = sorted(unique.values(), key=lambda f: (f["path"], f["commit"], f["line"], f["rule"]))
        result["counts"]["findings"] = len(result["findings"])
        apply_reviews(result, reviews, repo, digests)
        result["status"] = "failed" if result["counts"]["unresolved"] else "passed"
    except GuardError as exc:
        result["errors"].append(str(exc))
    except (OSError, ValueError, subprocess.SubprocessError):
        result["errors"].append("local-scan-error")
    if result["errors"]:
        result["status"] = "error"
    result["counts"]["findings"] = len(result["findings"])
    result["counts"]["unresolved"] = len(result["findings"]) - result["counts"]["reviewed"]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--mode", choices=("staged", "worktree", "history", "source"), default="staged")
    parser.add_argument("--gitleaks", default="gitleaks")
    parser.add_argument("--expected-version", default=EXPECTED_VERSION)
    parser.add_argument("--trusted-config", help="Explicit reviewed configuration; otherwise built-in Gitleaks rules only")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--review-manifest", help="Tracked relative review manifest; index bytes in staged/history modes")
    group.add_argument("--external-review-manifest", help="Absolute trusted review manifest outside the source snapshot")
    parser.add_argument("--trusted-review-sha256", help="Independently approved SHA256 of exact manifest bytes")
    parser.add_argument("--exclude-dir", action="append", default=[], help="Exact relative nested-project directory omitted in source mode only")
    args = parser.parse_args()
    result = run_guard(args.repo, args.mode, args.gitleaks, args.expected_version, args.trusted_config,
                       args.review_manifest, args.trusted_review_sha256, args.external_review_manifest, args.exclude_dir)
    print(json.dumps(result, indent=2, ensure_ascii=True))
    return {"passed": 0, "failed": 1, "error": 2}[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
