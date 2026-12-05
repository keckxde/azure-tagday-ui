# -*- coding: UTF-8 -*-
"""
Unit and integration tests for Milestone 1 (Submodule URL Auditor & Relative-Path Converter)
and Milestone 2 / Path 1 (LocalBackupManager with worktree, mirror, and both modes).
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock

# Ensure src is on sys.path
src_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if src_dir not in sys.path:
    sys.path.insert(0, src_dir)

from azure.azure_db import AzureDevOpsCache
from azure.azure_info_handler import AzureInfoHandler
from azure.migration_service import (
    CLASSIFICATION_ABSOLUTE_CROSS_PROJECT,
    CLASSIFICATION_ABSOLUTE_SAME_PROJECT,
    CLASSIFICATION_EXTERNAL_OR_MISSING,
    CLASSIFICATION_RELATIVE_OK,
    ForgejoClient,
    ForgejoStandbySyncManager,
    LocalBackupManager,
    SubmoduleAuditor,
    _candidate_safe_directory_patterns,
    _hidden_subprocess_kwargs,
    _is_repo_disabled,
    build_git_auth_args,
    classify_submodule_url,
    ensure_git_safe_directories,
    extract_dubious_ownership_paths,
    parse_gitmodules_content,
    rewrite_gitmodules_to_relative,
    scan_worktree_modifications,
    sort_repos_topologically,
)


class TestMilestone1SubmoduleAuditor(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test_migration.db")
        self.cache_db = AzureDevOpsCache(self.db_path)
        self.known_repos = ["CoreEngine", "CommonLib", "UiWidgets", "DriversPkg"]

    def tearDown(self):
        import logging
        root_logger = logging.getLogger()
        for h in list(root_logger.handlers):
            if isinstance(h, logging.FileHandler):
                try:
                    root_logger.removeHandler(h)
                    h.close()
                except Exception:
                    pass
        self.tmp_dir.cleanup()

    def test_parse_gitmodules_content(self):
        content = """# Project submodules
[submodule "libs/common"]
\tpath = libs/common
\turl = ../CommonLib
\tbranch = dev

[submodule "drivers"]
    path = src/drivers
    url = http://tfs.local:8080/tfs/DefaultCollection/MyProj/_git/DriversPkg
"""
        parsed = parse_gitmodules_content(content)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["name"], "libs/common")
        self.assertEqual(parsed[0]["path"], "libs/common")
        self.assertEqual(parsed[0]["url"], "../CommonLib")
        self.assertEqual(parsed[0]["branch"], "dev")
        self.assertEqual(parsed[1]["name"], "drivers")
        self.assertEqual(parsed[1]["path"], "src/drivers")
        self.assertEqual(
            parsed[1]["url"],
            "http://tfs.local:8080/tfs/DefaultCollection/MyProj/_git/DriversPkg",
        )

    def test_classify_submodule_urls_all_categories(self):
        # 1. Clean relative URL pointing to an existing repo
        r1 = classify_submodule_url(
            "../CommonLib",
            parent_repo_name="CoreEngine",
            project_id="MyProj",
            known_repo_names=self.known_repos,
        )
        self.assertEqual(r1["classification"], CLASSIFICATION_RELATIVE_OK)
        self.assertTrue(r1["target_repo_exists"])
        self.assertEqual(r1["proposed_relative_url"], "../CommonLib")

        # 2. Clean relative URL with .git suffix
        r2 = classify_submodule_url(
            "../UiWidgets.git",
            parent_repo_name="CoreEngine",
            project_id="MyProj",
            known_repo_names=self.known_repos,
        )
        self.assertEqual(r2["classification"], CLASSIFICATION_RELATIVE_OK)
        self.assertTrue(r2["target_repo_exists"])

        # 3. Hardcoded HTTP TFS URL in the same project
        r3 = classify_submodule_url(
            "http://tfs.local:8080/tfs/DefaultCollection/MyProj/_git/CommonLib",
            parent_repo_name="CoreEngine",
            project_id="MyProj",
            known_repo_names=self.known_repos,
        )
        self.assertEqual(r3["classification"], CLASSIFICATION_ABSOLUTE_SAME_PROJECT)
        self.assertEqual(r3["proposed_relative_url"], "../CommonLib")
        self.assertTrue(r3["target_repo_exists"])

        # 4. Hardcoded SSH TFS URL in the same project (case-insensitive repo match)
        r4 = classify_submodule_url(
            "ssh://tfs.local:22/tfs/DefaultCollection/MyProj/_ssh/commonlib.git",
            parent_repo_name="CoreEngine",
            project_id="MyProj",
            known_repo_names=self.known_repos,
        )
        self.assertEqual(r4["classification"], CLASSIFICATION_ABSOLUTE_SAME_PROJECT)
        self.assertEqual(r4["proposed_relative_url"], "../CommonLib")
        self.assertTrue(r4["target_repo_exists"])

        # 5. Cross-project TFS URL
        r5 = classify_submodule_url(
            "http://tfs.local:8080/tfs/DefaultCollection/OtherTeamProj/_git/SharedHal",
            parent_repo_name="CoreEngine",
            project_id="MyProj",
            known_repo_names=self.known_repos,
        )
        self.assertEqual(r5["classification"], CLASSIFICATION_ABSOLUTE_CROSS_PROJECT)
        self.assertEqual(r5["proposed_relative_url"], "../SharedHal")
        self.assertEqual(r5["target_project"], "OtherTeamProj")

        # 6. External GitHub URL -> EXTERNAL_OR_MISSING (not rewritten)
        r6 = classify_submodule_url(
            "https://github.com/fmtlib/fmt.git",
            parent_repo_name="CoreEngine",
            project_id="MyProj",
            known_repo_names=self.known_repos,
        )
        self.assertEqual(r6["classification"], CLASSIFICATION_EXTERNAL_OR_MISSING)
        self.assertFalse(r6["target_repo_exists"])

        # 7. Relative URL to a deleted/missing repo -> EXTERNAL_OR_MISSING
        r7 = classify_submodule_url(
            "../DeletedLegacyRepo",
            parent_repo_name="CoreEngine",
            project_id="MyProj",
            known_repo_names=self.known_repos,
        )
        self.assertEqual(r7["classification"], CLASSIFICATION_EXTERNAL_OR_MISSING)
        self.assertFalse(r7["target_repo_exists"])

    def test_rewrite_gitmodules_to_relative_preserves_formatting_and_generates_diff(self):
        original = (
            '# Header comment\n'
            '[submodule "libs/common"]\n'
            '\tpath = libs/common\n'
            '\turl = ../CommonLib\n'
            '[submodule "src/drivers"]\n'
            '\tpath = src/drivers\n'
            '\turl = http://tfs.local:8080/tfs/DefaultCollection/MyProj/_git/DriversPkg\n'
            '\tbranch = dev\n'
            '[submodule "thirdparty/fmt"]\n'
            '\tpath = thirdparty/fmt\n'
            '\turl = https://github.com/fmtlib/fmt.git\n'
        )
        new_content, changes, diff_text = rewrite_gitmodules_to_relative(
            original,
            parent_repo_name="CoreEngine",
            project_id="MyProj",
            known_repo_names=self.known_repos,
        )
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["submodule_path"], "src/drivers")
        self.assertEqual(
            changes[0]["old_url"],
            "http://tfs.local:8080/tfs/DefaultCollection/MyProj/_git/DriversPkg",
        )
        self.assertEqual(changes[0]["new_url"], "../DriversPkg")
        self.assertIn("\turl = ../DriversPkg\n", new_content)
        self.assertIn("\turl = ../CommonLib\n", new_content)
        self.assertIn("\turl = https://github.com/fmtlib/fmt.git\n", new_content)
        self.assertIn("-	url = http://tfs.local:8080/tfs/DefaultCollection/MyProj/_git/DriversPkg", diff_text)
        self.assertIn("+	url = ../DriversPkg", diff_text)

    def test_auditor_and_interactive_tfs_conversion(self):
        handler = AzureInfoHandler("http://tfs.local:8080/tfs/DefaultCollection", "dummy_pat")
        repos = [
            {"id": "id-core", "name": "CoreEngine", "defaultBranch": "refs/heads/dev", "isDisabled": False},
            {"id": "id-common", "name": "CommonLib", "defaultBranch": "refs/heads/dev", "isDisabled": False},
            {"id": "id-ui", "name": "UiWidgets", "defaultBranch": "refs/heads/dev", "isDisabled": False},
        ]
        handler.get_repositories = MagicMock(return_value=repos)

        gitmodules_by_repo = {
            "id-core": (
                '[submodule "libs/common"]\n'
                '\tpath = libs/common\n'
                '\turl = http://tfs.local:8080/tfs/DefaultCollection/MyProj/_git/CommonLib\n'
                '[submodule "libs/ui"]\n'
                '\tpath = libs/ui\n'
                '\turl = ../UiWidgets\n'
            ),
            "id-ui": (
                '[submodule "libs/common"]\n'
                '\tpath = libs/common\n'
                '\turl = http://tfs.local:8080/tfs/DefaultCollection/MyProj/_git/CommonLib\n'
            ),
        }

        def fake_get_items(proj, repo_id, path, params=None, raw_text=False):
            if path == ".gitmodules" and repo_id in gitmodules_by_repo:
                return gitmodules_by_repo[repo_id]
            return ""

        handler.get_repository_items = MagicMock(side_effect=fake_get_items)
        handler.push_file_update = MagicMock(return_value={"pushId": 777})

        auditor = SubmoduleAuditor(info_handler=handler, project_id="MyProj", cache_db=self.cache_db)
        report = auditor.audit_project_submodules()

        self.assertEqual(report["total_repos_scanned"], 3)
        self.assertEqual(report["repos_with_submodules"], 2)
        self.assertEqual(report["repos_needing_conversion"], 2)
        self.assertEqual(report["total_submodules"], 3)
        self.assertEqual(report["relative_ok_count"], 1)
        self.assertEqual(report["needs_conversion_count"], 2)

        # Verify SQLite submodule_audit persistence
        cached_audit = self.cache_db.get_submodule_audit()
        self.assertEqual(len(cached_audit), 3)

        # Simulate interactive user prompt: accept CoreEngine, decline UiWidgets
        prompted_repos = []
        def user_prompt(repo_name, diff_text, changes):
            prompted_repos.append(repo_name)
            return repo_name == "CoreEngine"

        conv_res = auditor.convert_submodules_to_relative_in_tfs(
            audit_report=report,
            prompt_callback=user_prompt,
        )
        self.assertEqual(prompted_repos, ["CoreEngine", "UiWidgets"])
        self.assertEqual(conv_res["updated_repos"], ["CoreEngine"])
        self.assertEqual(conv_res["skipped_repos"], ["UiWidgets"])
        self.assertEqual(len(conv_res["failed_repos"]), 0)
        handler.push_file_update.assert_called_once()

        # Verify CoreEngine audit entries in DB are now updated to RELATIVE_OK
        core_audit = self.cache_db.get_submodule_audit("id-core")
        self.assertTrue(all(a["classification"] == CLASSIFICATION_RELATIVE_OK for a in core_audit))


class TestPath1LocalBackupManager(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.remotes_dir = os.path.join(self.tmp_dir.name, "remote_tfs_git")
        self.backup_dir = os.path.join(self.tmp_dir.name, "local_backup")
        self.db_path = os.path.join(self.tmp_dir.name, "tfs_cache_TestProj.db")
        self.cache_db = AzureDevOpsCache(self.db_path)
        os.makedirs(self.remotes_dir, exist_ok=True)

        # Create two real bare/source Git repositories:
        # 1. CommonLib (leaf repository)
        # 2. MainApp (parent repository that includes CommonLib as a relative submodule ../CommonLib)
        self.common_remote = os.path.join(self.remotes_dir, "CommonLib")
        self.app_remote = os.path.join(self.remotes_dir, "MainApp")
        self._init_source_repos()

    def tearDown(self):
        import logging
        root_logger = logging.getLogger()
        for h in list(root_logger.handlers):
            if isinstance(h, logging.FileHandler):
                try:
                    root_logger.removeHandler(h)
                    h.close()
                except Exception:
                    pass
        self.tmp_dir.cleanup()

    def _run_git(self, args, cwd):
        env = os.environ.copy()
        env["GIT_AUTHOR_NAME"] = "Test User"
        env["GIT_AUTHOR_EMAIL"] = "test@example.com"
        env["GIT_COMMITTER_NAME"] = "Test User"
        env["GIT_COMMITTER_EMAIL"] = "test@example.com"
        res = subprocess.run(
            ["git", "-c", "protocol.file.allow=always"] + args,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        return res.stdout.strip()

    def _init_source_repos(self):
        # 1. Create CommonLib
        os.makedirs(self.common_remote, exist_ok=True)
        self._run_git(["init", "-b", "dev"], self.common_remote)
        with open(os.path.join(self.common_remote, "common.h"), "w", encoding="utf-8") as f:
            f.write("#pragma once\nint common_version = 1;\n")
        self._run_git(["add", "common.h"], self.common_remote)
        self._run_git(["commit", "-m", "Initial CommonLib commit"], self.common_remote)
        self._run_git(["tag", "v01.00.2601"], self.common_remote)

        # 2. Create MainApp with relative submodule ../CommonLib at libs/common
        os.makedirs(self.app_remote, exist_ok=True)
        self._run_git(["init", "-b", "dev"], self.app_remote)
        with open(os.path.join(self.app_remote, "main.cpp"), "w", encoding="utf-8") as f:
            f.write('#include "libs/common/common.h"\nint main() { return 0; }\n')
        self._run_git(["add", "main.cpp"], self.app_remote)
        self._run_git([" submodule", "add", "../CommonLib", "libs/common"], self.app_remote) if False else None
        # Add submodule cleanly with relative URL ../CommonLib
        self._run_git(["submodule", "add", self.common_remote, "libs/common"], self.app_remote)
        # Rewrite .gitmodules in MainApp to use portable relative URL ../CommonLib
        gitmodules_path = os.path.join(self.app_remote, ".gitmodules")
        with open(gitmodules_path, "r", encoding="utf-8") as f:
            gm = f.read()
        gm_rel = gm.replace(self.common_remote, "../CommonLib")
        with open(gitmodules_path, "w", encoding="utf-8") as f:
            f.write(gm_rel)
        self._run_git(["add", ".gitmodules"], self.app_remote)
        self._run_git(["commit", "-m", "Initial MainApp with CommonLib submodule"], self.app_remote)

    def test_topological_repo_sorting(self):
        repos = [
            {"id": "r-app", "name": "MainApp"},
            {"id": "r-common", "name": "CommonLib"},
        ]
        sub_map = {"MainApp": ["CommonLib"]}
        ordered = sort_repos_topologically(repos, submodule_map=sub_map)
        self.assertEqual([r["name"] for r in ordered], ["CommonLib", "MainApp"])

    def test_build_git_auth_args_never_exposes_plaintext_pat_in_url(self):
        args = build_git_auth_args(
            pat="my_secret_pat_123",
            tfs_project_git_base="http://tfs:8080/tfs/DefaultCollection/Proj/_git",
            local_override_base="/tmp/mirrors",
        )
        joined = " ".join(args)
        self.assertNotIn("my_secret_pat_123", joined)
        self.assertIn("http.extraHeader=Authorization: Basic ", joined)
        self.assertIn("http.sslVerify=false", joined)
        self.assertIn("url./tmp/mirrors/.insteadOf=http://tfs:8080/tfs/DefaultCollection/Proj/_git/", joined)

    def test_backup_mode_toggle_mirror_worktree_and_both_with_incremental_standby(self):
        # Intentionally list MainApp BEFORE CommonLib to verify topological ordering
        repos = [
            {"id": "r-app", "name": "MainApp", "remoteUrl": self.app_remote, "last_push_id": 10},
            {"id": "r-common", "name": "CommonLib", "remoteUrl": self.common_remote, "last_push_id": 5},
        ]
        sub_map = {"MainApp": ["CommonLib"]}

        # 1. Run with mode="both"
        mgr = LocalBackupManager(
            target_dir=self.backup_dir,
            mode="both",
            project_id="TestProj",
            pat="test_pat_token",
            cache_db=self.cache_db,
        )
        manifest = mgr.backup_all_repositories(repos=repos, submodule_map=sub_map)

        self.assertEqual(manifest["total_repositories"], 2)
        self.assertEqual(manifest["ok_count"], 2)
        self.assertEqual(manifest["failed_count"], 0)
        self.assertTrue(os.path.isfile(mgr.manifest_path))
        self.assertTrue(os.path.isfile(manifest["sqlite_snapshot_path"]))

        # Verify topological execution order: CommonLib first, then MainApp
        self.assertEqual([r["repo_name"] for r in manifest["repositories"]], ["CommonLib", "MainApp"])

        # Verify both bare mirrors and recursive worktrees exist
        self.assertTrue(os.path.isfile(os.path.join(mgr.mirrors_dir, "CommonLib.git", "HEAD")))
        self.assertTrue(os.path.isfile(os.path.join(mgr.mirrors_dir, "MainApp.git", "HEAD")))
        self.assertTrue(os.path.isfile(os.path.join(mgr.worktrees_dir, "MainApp", "main.cpp")))
        # Verify recursive submodule was checked out inside MainApp/libs/common/common.h!
        sub_header = os.path.join(mgr.worktrees_dir, "MainApp", "libs/common", "common.h")
        self.assertTrue(os.path.isfile(sub_header))

        # Verify PAT was NOT written into .git/config
        with open(os.path.join(mgr.worktrees_dir, "MainApp", ".git", "config"), "r", encoding="utf-8") as f:
            git_cfg = f.read()
        self.assertNotIn("test_pat_token", git_cfg)

        # 2. Re-run standby backup with unchanged push_id -> should SKIP as up-to-date
        manifest2 = mgr.backup_all_repositories(repos=repos, submodule_map=sub_map, force=False)
        self.assertEqual(manifest2["skipped_up_to_date_count"], 2)

        # 3. Simulate a new commit in CommonLib & push_id increment -> incremental UPDATE
        with open(os.path.join(self.common_remote, "common.h"), "w", encoding="utf-8") as f:
            f.write("#pragma once\nint common_version = 2;\n")
        self._run_git(["add", "common.h"], self.common_remote)
        new_sha = self._run_git(["commit", "-m", "Bump common_version to 2"], self.common_remote)
        new_head = self._run_git(["rev-parse", "HEAD"], self.common_remote)

        repos[1]["last_push_id"] = 6  # CommonLib push ID advanced from 5 -> 6
        manifest3 = mgr.backup_all_repositories(repos=repos, submodule_map=sub_map, force=False)
        self.assertEqual(manifest3["skipped_up_to_date_count"], 1)  # MainApp skipped, CommonLib updated
        common_res = next(r for r in manifest3["repositories"] if r["repo_name"] == "CommonLib")
        self.assertEqual(common_res["action"], "UPDATED")
        self.assertEqual(common_res["head_commit"], new_head)

    def test_backup_mode_toggle_individual_mirror_and_worktree_modes(self):
        repos = [
            {"id": "r-app", "name": "MainApp", "remoteUrl": self.app_remote, "last_push_id": 10},
            {"id": "r-common", "name": "CommonLib", "remoteUrl": self.common_remote, "last_push_id": 5},
        ]
        sub_map = {"MainApp": ["CommonLib"]}

        # Mode = "mirror" only
        mirror_only_dir = os.path.join(self.tmp_dir.name, "backup_mirror_only")
        mgr_mirror = LocalBackupManager(
            target_dir=mirror_only_dir,
            mode="mirror",
            project_id="TestProj",
            cache_db=self.cache_db,
        )
        m_mirror = mgr_mirror.backup_all_repositories(repos=repos, submodule_map=sub_map, force=True)
        self.assertEqual(m_mirror["ok_count"], 2)
        self.assertTrue(os.path.isdir(mgr_mirror.mirrors_dir))
        self.assertFalse(os.path.exists(mgr_mirror.worktrees_dir))

        # Mode = "worktree" only
        wt_only_dir = os.path.join(self.tmp_dir.name, "backup_wt_only")
        mgr_wt = LocalBackupManager(
            target_dir=wt_only_dir,
            mode="worktree",
            project_id="TestProj",
            cache_db=self.cache_db,
        )
        m_wt = mgr_wt.backup_all_repositories(repos=repos, submodule_map=sub_map, force=True)
        self.assertEqual(m_wt["ok_count"], 2)
        self.assertTrue(os.path.isdir(mgr_wt.worktrees_dir))
        self.assertFalse(os.path.exists(mgr_wt.mirrors_dir))
        self.assertTrue(os.path.isfile(os.path.join(mgr_wt.worktrees_dir, "MainApp", "libs/common", "common.h")))


class TestPath2ForgejoStandbySync(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.remotes_dir = os.path.join(self.tmp_dir.name, "remote_tfs_git")
        self.backup_dir = os.path.join(self.tmp_dir.name, "local_backup")
        self.forgejo_git_dir = os.path.join(self.tmp_dir.name, "forgejo_server_repos")
        self.db_path = os.path.join(self.tmp_dir.name, "tfs_cache_ForgejoProj.db")
        self.cache_db = AzureDevOpsCache(self.db_path)
        os.makedirs(self.remotes_dir, exist_ok=True)
        os.makedirs(self.forgejo_git_dir, exist_ok=True)

        self.common_remote = os.path.join(self.remotes_dir, "CommonLib")
        self.app_remote = os.path.join(self.remotes_dir, "MainApp")
        self._init_source_repos()

    def tearDown(self):
        import logging
        root_logger = logging.getLogger()
        for h in list(root_logger.handlers):
            if isinstance(h, logging.FileHandler):
                try:
                    root_logger.removeHandler(h)
                    h.close()
                except Exception:
                    pass
        self.tmp_dir.cleanup()

    def _run_git(self, args, cwd):
        env = os.environ.copy()
        env["GIT_AUTHOR_NAME"] = "Test User"
        env["GIT_AUTHOR_EMAIL"] = "test@example.com"
        env["GIT_COMMITTER_NAME"] = "Test User"
        env["GIT_COMMITTER_EMAIL"] = "test@example.com"
        res = subprocess.run(
            ["git", "-c", "protocol.file.allow=always"] + args,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        return res.stdout.strip()

    def _init_source_repos(self):
        os.makedirs(self.common_remote, exist_ok=True)
        self._run_git(["init", "-b", "dev"], self.common_remote)
        with open(os.path.join(self.common_remote, "common.h"), "w", encoding="utf-8") as f:
            f.write("#pragma once\nint common_version = 1;\n")
        self._run_git(["add", "common.h"], self.common_remote)
        self._run_git(["commit", "-m", "Initial CommonLib commit"], self.common_remote)
        self._run_git(["tag", "v01.00.2601"], self.common_remote)

        os.makedirs(self.app_remote, exist_ok=True)
        self._run_git(["init", "-b", "dev"], self.app_remote)
        with open(os.path.join(self.app_remote, "main.cpp"), "w", encoding="utf-8") as f:
            f.write('#include "libs/common/common.h"\nint main() { return 0; }\n')
        self._run_git(["add", "main.cpp"], self.app_remote)
        self._run_git(["commit", "-m", "Initial MainApp commit"], self.app_remote)

    def test_forgejo_client_test_connection_and_org_provisioning(self):
        client = ForgejoClient("http://forgejo.local:3000", "fg_secret_token")

        def fake_request(method, path, params=None, data=None, timeout=30):
            if path == "/api/v1/version":
                return {"version": "9.0.1+gitea-1.22.0"}, 200
            if path == "/api/v1/user":
                return {"login": "devops_admin"}, 200
            if path == "/api/v1/orgs/MyTeamOrg" and method == "GET":
                return None, 404
            if path == "/api/v1/orgs" and method == "POST":
                return {"username": data["username"]}, 201
            return {}, 200

        client._request = MagicMock(side_effect=fake_request)
        conn_info = client.test_connection()
        self.assertTrue(conn_info["success"])
        self.assertEqual(conn_info["version"], "9.0.1+gitea-1.22.0")
        self.assertEqual(conn_info["username"], "devops_admin")
        self.assertTrue(conn_info["authenticated"])

        org_info = client.ensure_org("MyTeamOrg")
        self.assertEqual(org_info["username"], "MyTeamOrg")

    def test_forgejo_standby_push_and_pull_mirror_strategies(self):
        # Create bare repositories on disk to act as the Forgejo server's Git storage
        fg_common_bare = os.path.join(self.forgejo_git_dir, "CommonLib.git")
        fg_app_bare = os.path.join(self.forgejo_git_dir, "MainApp.git")
        os.makedirs(fg_common_bare, exist_ok=True)
        os.makedirs(fg_app_bare, exist_ok=True)
        self._run_git(["init", "--bare"], fg_common_bare)
        self._run_git(["init", "--bare"], fg_app_bare)

        client = ForgejoClient("http://forgejo.local:3000", "fg_token")
        client.ensure_org = MagicMock(return_value={"username": "MyOrg"})

        def fake_ensure_repo(org_name, repo_name, description="", private=True, default_branch="dev"):
            bare_target = fg_common_bare if repo_name == "CommonLib" else fg_app_bare
            return {
                "name": repo_name,
                "html_url": f"http://forgejo.local:3000/{org_name}/{repo_name}",
                "clone_url": bare_target,
            }

        client.ensure_repo = MagicMock(side_effect=fake_ensure_repo)
        client.update_repo_metadata = MagicMock(return_value={})
        client.migrate_pull_mirror = MagicMock(side_effect=lambda **kw: {
            "name": kw["repo_name"],
            "html_url": f"http://forgejo.local:3000/{kw['org_name']}/{kw['repo_name']}",
        })

        repos = [
            {"id": "r-app", "name": "MainApp", "remoteUrl": self.app_remote, "defaultBranch": "refs/heads/dev", "last_push_id": 10},
            {"id": "r-common", "name": "CommonLib", "remoteUrl": self.common_remote, "defaultBranch": "refs/heads/dev", "last_push_id": 5},
        ]
        sub_map = {"MainApp": ["CommonLib"]}

        # 1. Test "push" strategy (automatically creates Path 1 mirrors and pushes refs/heads/* & refs/tags/* to Forgejo)
        sync_mgr = ForgejoStandbySyncManager(
            forgejo_client=client,
            org_name="MyOrg",
            strategy="push",
            backup_dir=self.backup_dir,
            project_id="ForgejoProj",
            cache_db=self.cache_db,
        )
        res_push = sync_mgr.sync_all_repositories(repos=repos, submodule_map=sub_map)
        self.assertEqual(res_push["total_repositories"], 2)
        self.assertEqual(res_push["ok_count"], 2)
        self.assertEqual(res_push["failed_count"], 0)
        self.assertEqual([r["repo_name"] for r in res_push["repositories"]], ["CommonLib", "MainApp"])

        # Verify branches and tags actually arrived inside the target Forgejo bare repos
        tags_in_fg_common = self._run_git(["tag", "-l"], fg_common_bare)
        self.assertIn("v01.00.2601", tags_in_fg_common)
        branches_in_fg_app = self._run_git(["branch", "-l"], fg_app_bare)
        self.assertIn("dev", branches_in_fg_app)

        # Verify SQLite migration_status was updated with Forgejo status
        mig_rows = self.cache_db.get_migration_status(project_id="ForgejoProj")
        self.assertEqual(len(mig_rows), 2)
        self.assertTrue(all(r["forgejo_status"] == "OK" for r in mig_rows))

        # 2. Test "pull_mirror" strategy
        sync_mgr_pull = ForgejoStandbySyncManager(
            forgejo_client=client,
            org_name="MyOrg",
            strategy="pull_mirror",
            backup_dir=self.backup_dir,
            project_id="ForgejoProj",
            cache_db=self.cache_db,
        )
        res_pull = sync_mgr_pull.sync_all_repositories(repos=repos, submodule_map=sub_map)
        self.assertEqual(res_pull["ok_count"], 2)
        self.assertEqual(client.migrate_pull_mirror.call_count, 2)

    def test_devops_backend_get_migration_status_list_on_existing_project(self):
        """
        Verifies that opening an existing project database on DevOpsBackend and calling
        getMigrationStatusList() / getSubmoduleAuditList() / selectedProject / tfsToken
        succeeds without AttributeError and lists cached active repositories.
        """
        from gui.backend import DevOpsBackend
        self.cache_db.save_repository("LegacyProj", {"id": "leg-1", "name": "LegacyRepoA", "isDisabled": False}, 42)
        backend = DevOpsBackend()
        backend._cache_db = self.cache_db
        backend._project_id = "LegacyProj"

        self.assertEqual(backend.selectedProject, backend.selectedProject)
        self.assertIsInstance(backend.tfsToken, str)
        status_list = backend.getMigrationStatusList()
        self.assertEqual(len(status_list), 1)
        self.assertEqual(status_list[0]["repo_name"], "LegacyRepoA")
        self.assertEqual(status_list[0]["local_status"], "PENDING")
        self.assertEqual(backend.getSubmoduleAuditList(), [])

    def test_submodule_audit_suppresses_http_404_error_logs_for_repos_without_gitmodules_or_branches(self):
        """
        Verifies that repositories without a .gitmodules file (TF401174 HTTP 404) or
        empty repositories without branches (VS403403 HTTP 404) do not log ERRORs on
        azure.azure_base_client during ParseSubmodules or SubmoduleAuditor scans.
        """
        import io
        import urllib.error
        from unittest.mock import patch
        from azure.azure_info_handler import AzureInfoHandler

        handler = AzureInfoHandler(
            url="https://tfs.simdev.defence.ruag.com/tfs/DefaultCollection",
            token="dummy-pat",
        )

        repos_payload = {
            "value": [
                {
                    "id": "cda45509-6465-454b-ad76-a3d6b3b8302f",
                    "name": "elsa-tdp",
                    "defaultBranch": "refs/heads/dev",
                    "remoteUrl": "https://tfs.simdev.defence.ruag.com/tfs/DefaultCollection/CH_ELSA/_git/elsa-tdp",
                },
                {
                    "id": "94b47644-40fc-400e-a745-00655132186b",
                    "name": "CH_ELSA",
                    "defaultBranch": "",
                    "remoteUrl": "https://tfs.simdev.defence.ruag.com/tfs/DefaultCollection/CH_ELSA/_git/CH_ELSA",
                },
            ]
        }

        def fake_urlopen(req, *args, **kwargs):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "path=.gitmodules" in url:
                if "94b47644" in url:
                    err_body = b'{"$id":"1","message":"VS403403: Cannot find any branches for the CH_ELSA repository.","typeKey":"GitItemNotFoundException"}'
                else:
                    err_body = b'{"$id":"1","message":"TF401174: The item \'.gitmodules\' could not be found in the repository \'elsa-tdp\'","typeKey":"GitItemNotFoundException"}'
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(err_body))
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(handler, "get_repositories", return_value=repos_payload["value"]), \
             patch("urllib.request.urlopen", side_effect=fake_urlopen), \
             self.assertNoLogs("azure.azure_base_client", level="ERROR"):
            parsed = handler.ParseSubmodules(
                repo=repos_payload["value"][0],
                project_id="CH_ELSA",
                branch_name="dev",
                fetch_item_info=True,
            )
            self.assertEqual(parsed, [])

            auditor = SubmoduleAuditor(info_handler=handler, project_id="CH_ELSA", cache_db=self.cache_db)
            summary = auditor.audit_project_submodules()
            self.assertEqual(summary["total_repos_scanned"], 2)
            self.assertEqual(summary["total_submodules"], 0)

    def test_file_mirror_cli_cronjob_execution_and_lockfile(self):
        """
        Verifies that src/file_mirror_cli.py resolves configuration from a SQLite project DB,
        creates/cleans up .mirror.lock, mirrors repositories, and writes mirror_cron.log.
        """
        import file_mirror_cli
        src_repo_url = self.common_remote
        self.cache_db.set_many_config({
            "AZURE_BASE_URL": "https://tfs.simdev.defence.ruag.com/tfs",
            "AZURE_COLLECTION": "DefaultCollection",
            "AZURE_PROJECT_ID": "CH_ELSA",
            "PROJECT_NAME": "CH_ELSA",
            "AZURE_PERSONAL_ACCESS_TOKEN": "dummy-pat",
        })
        self.cache_db.save_repository(
            "CH_ELSA",
            {"id": "sub-1", "name": "CommonLib", "remoteUrl": src_repo_url, "webUrl": src_repo_url, "isDisabled": False},
            101,
        )

        cron_target = os.path.join(self.tmp_dir.name, "cron_backup")
        parser = file_mirror_cli.build_arg_parser()
        args = parser.parse_args([
            "--db-path", self.db_path,
            "--target-dir", cron_target,
            "--mode", "mirror",
            "--offline-cache",
        ])

        exit_code = file_mirror_cli.run_mirror_job(args)
        self.assertEqual(exit_code, 0)
        self.assertTrue(os.path.isdir(os.path.join(cron_target, "mirrors", "CommonLib.git")))
        self.assertTrue(os.path.isfile(os.path.join(cron_target, "mirror_cron.log")))
        self.assertFalse(os.path.exists(os.path.join(cron_target, ".mirror.lock")))
        import logging
        open_file_handlers = [
            h for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler)
        ]
        self.assertEqual(open_file_handlers, [])

    def test_timeout_handling_and_two_stage_recovery_does_not_abort_batch(self):
        """
        Verifies that:
        1. If `git clone --recurse-submodules` times out on a large repository, LocalBackupManager
           catches the timeout and recovers via base clone + per-submodule init (or records FAILED
           without raising an unhandled TimeoutExpired exception that aborts the remaining repos).
        2. Per-repository backup (`backupSingleRepositoryAsync`) and `backupGitTimeoutMinutes` work cleanly.
        3. `SettingsMigrationTab.qml` compiles without QML errors.
        """
        from unittest.mock import patch
        import gui.backend as backend_mod
        from gui.backend import DevOpsBackend

        mgr = LocalBackupManager(
            target_dir=os.path.join(self.tmp_dir.name, "timeout_test_backup"),
            mode="both",
            project_id="TestProj",
            cache_db=self.cache_db,
            git_timeout_seconds=120,
            extend_timeout_on_activity=False,
        )

        # Simulate a git command that raises subprocess.TimeoutExpired inside Popen.communicate
        class DummyTimeoutProc:
            returncode = -9
            def communicate(self, timeout=None):
                raise subprocess.TimeoutExpired(cmd=["git", "clone"], timeout=timeout or 10)
            def kill(self):
                pass

        with patch("subprocess.Popen", return_value=DummyTimeoutProc()):
            res = mgr._run_git(["clone", "--recurse-submodules", "https://example/huge.git", "/tmp/huge"])
            self.assertEqual(res.returncode, 124)
            self.assertIn("timed out", res.stderr.lower())

        # Now verify that if 1st repo fails/times out during backup_all_repositories, 2nd repo still succeeds!
        repos = [
            {"id": "r-broken", "name": "BrokenTimeoutRepo", "remoteUrl": "/nonexistent/broken/repo.git", "last_push_id": 1},
            {"id": "r-common", "name": "CommonLib", "remoteUrl": self.common_remote, "last_push_id": 5},
        ]
        manifest = mgr.backup_all_repositories(repos=repos, force=True)
        self.assertEqual(manifest["total_repositories"], 2)
        self.assertEqual(manifest["ok_count"], 1)
        self.assertEqual(manifest["failed_count"], 1)
        status_by_name = {r["repo_name"]: r["status"] for r in manifest["repositories"]}
        self.assertEqual(status_by_name["BrokenTimeoutRepo"], "FAILED")
        self.assertEqual(status_by_name["CommonLib"], "OK")

        # Verify backend timeout property & single-repository sync slot
        mock_cfg = {}
        with patch.object(backend_mod, "_load_user_settings", side_effect=lambda: dict(mock_cfg)), \
             patch.object(backend_mod, "_save_user_settings", side_effect=lambda c: mock_cfg.update(c)):
            backend = DevOpsBackend.__new__(DevOpsBackend)
            backend._cache_db = self.cache_db
            backend._project_id = "TestProj"
            backend._reports_dir = self.tmp_dir.name
            self.cache_db.save_repository(
                "TestProj",
                {"id": "r-common", "name": "CommonLib", "remoteUrl": self.common_remote, "webUrl": self.common_remote, "isDisabled": False},
                5,
            )
            resolved = backend._resolve_repo_dict_for_backup("CommonLib", db=self.cache_db)
            self.assertEqual(resolved["name"], "CommonLib")
            self.assertEqual(resolved["id"], "r-common")

        # Verify SettingsMigrationTab.qml compiles cleanly
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent
        from PySide6.QtCore import QUrl

        _app = QGuiApplication.instance() or QGuiApplication([])
        engine = QQmlApplicationEngine()
        mig_qml = os.path.join(src_dir, "gui", "qml", "views", "settings", "SettingsMigrationTab.qml")
        comp = QQmlComponent(engine, QUrl.fromLocalFile(mig_qml))
        self.assertFalse(comp.isError(), f"SettingsMigrationTab.qml errors: {[e.toString() for e in comp.errors()]}")

    def test_safe_directory_global_config_and_dubious_ownership_self_healing(self):
        """
        Verifies that:
        1. `build_git_auth_args` includes `-c safe.directory=*`.
        2. `extract_dubious_ownership_paths` extracts UNC and `%(prefix)///...` paths from Git's error output.
        3. `_run_git` automatically adds global `safe.directory` and retries when Git outputs
           `fatal: detected dubious ownership in repository`.
        """
        from unittest.mock import patch

        auth_args = build_git_auth_args(pat="dummy")
        self.assertIn("safe.directory=*", auth_args)

        sample_err = (
            "fatal: detected dubious ownership in repository at '//192.168.1.151/share/ELSA/mirrors/elsa-spz2000-plc.git'\n"
            "'//192.168.1.151/share/ELSA/mirrors/elsa-spz2000-plc.git' may refer to a non-local directory\n"
            "To add an exception for this directory, call:\n\n"
            "\tgit config --global --add safe.directory '%(prefix)///192.168.1.151/share/ELSA/mirrors/elsa-spz2000-plc.git'\n"
        )
        extracted = extract_dubious_ownership_paths(sample_err)
        self.assertIn("%(prefix)///192.168.1.151/share/ELSA/mirrors/elsa-spz2000-plc.git", extracted)
        self.assertIn("//192.168.1.151/share/ELSA/mirrors/elsa-spz2000-plc.git", extracted)

        cands = _candidate_safe_directory_patterns("//192.168.1.151/share/ELSA/mirrors")
        self.assertIn("%(prefix)///192.168.1.151/share/ELSA/mirrors", cands)
        self.assertIn("%(prefix)///192.168.1.151/share/ELSA/mirrors/*", cands)

        # Simulate _run_git encountering dubious ownership on 1st attempt, auto-configuring safe.directory, and succeeding on retry
        call_count = {"n": 0}
        class FakeProc:
            def __init__(self):
                call_count["n"] += 1
                self.attempt = call_count["n"]
                self.returncode = 128 if self.attempt == 1 else 0
            def communicate(self, timeout=None):
                if self.attempt == 1:
                    return ("", sample_err)
                return ("ok\n", "")

        mgr = LocalBackupManager(
            target_dir=os.path.join(self.tmp_dir.name, "safe_dir_backup"),
            mode="mirror",
            project_id="TestProj",
            cache_db=self.cache_db,
            auto_configure_safe_directory=False,
        )

        with patch("subprocess.Popen", side_effect=lambda *a, **kw: FakeProc()), \
             patch("azure.migration_service.ensure_git_safe_directories", return_value=["*"]) as mock_ensure:
            res = mgr._run_git(["remote", "update", "--prune"], cwd="//192.168.1.151/share/ELSA/mirrors/elsa-spz2000-plc.git")
            self.assertEqual(res.returncode, 0)
            self.assertEqual(call_count["n"], 2)
            mock_ensure.assert_called_once()

    def test_disabled_repositories_are_ignored_for_git_mirroring_and_forgejo(self):
        """
        Verifies that disabled repositories (`isDisabled` / `is_disabled` / `raw_json` / SQLite cache)
        are completely ignored during local Git mirroring, Forgejo standby sync, and DevOpsBackend
        migration status listing.
        """
        from unittest.mock import patch
        from gui.backend import DevOpsBackend

        # 1. Helper checks
        self.assertTrue(_is_repo_disabled({"id": "d1", "name": "D1", "isDisabled": True}))
        self.assertTrue(_is_repo_disabled({"id": "d2", "name": "D2", "is_disabled": 1}))
        self.assertTrue(_is_repo_disabled({"id": "d3", "name": "D3", "isDisabled": "true"}))
        self.assertTrue(_is_repo_disabled({"id": "d4", "name": "D4", "is_disabled": "yes"}))
        self.assertTrue(_is_repo_disabled({"id": "d5", "name": "D5", "raw_json": '{"isDisabled": true}'}))
        self.assertFalse(_is_repo_disabled({"id": "a1", "name": "A1", "isDisabled": False}))

        # Seed DB with an active repo, a disabled repo, and a repo initially marked active in DB
        self.cache_db.save_repository("ForgejoProj", {"id": "r-active", "name": "CommonLib", "isDisabled": False}, 10)
        self.cache_db.save_repository("ForgejoProj", {"id": "r-dis-db", "name": "DisabledInDb", "isDisabled": True}, 11)
        self.cache_db.save_repository("ForgejoProj", {"id": "r-will-disable", "name": "NewlyDisabled", "isDisabled": False}, 12)
        self.cache_db.save_repository("ForgejoProj", {"id": "r-cancel", "name": "CANCEL_OldApp", "isDisabled": False}, 13)
        # Seed stale migration_status rows for the disabled repo and CANCEL repo
        self.cache_db.save_migration_status({
            "repo_id": "r-dis-db",
            "repo_name": "DisabledInDb",
            "project_id": "ForgejoProj",
            "local_status": "FAILED",
            "forgejo_status": "FAILED",
            "last_error": "Old error before disable",
        })
        self.cache_db.save_migration_status({
            "repo_id": "r-cancel",
            "repo_name": "CANCEL_OldApp",
            "project_id": "ForgejoProj",
            "local_status": "PENDING",
        })

        # Fallback DB check when flag is omitted from repo dict
        self.assertTrue(_is_repo_disabled({"id": "r-dis-db", "name": "DisabledInDb"}, cache_db=self.cache_db))
        self.assertFalse(_is_repo_disabled({"id": "r-active", "name": "CommonLib"}, cache_db=self.cache_db))

        # 2. LocalBackupManager.backup_single_repository skips disabled repo without invoking git
        mgr = LocalBackupManager(
            target_dir=self.backup_dir,
            mode="mirror",
            project_id="ForgejoProj",
            cache_db=self.cache_db,
            auto_configure_safe_directory=False,
        )
        with patch.object(mgr, "_run_git", side_effect=AssertionError("git must not run for disabled repo")):
            single_res = mgr.backup_single_repository({"id": "r-dis-explicit", "name": "DisabledExplicit", "isDisabled": True})
            self.assertEqual(single_res["status"], "SKIPPED_DISABLED")
            self.assertEqual(single_res["action"], "SKIPPED_DISABLED")
            self.assertFalse(os.path.exists(os.path.join(mgr.mirrors_dir, "DisabledExplicit.git")))

            single_db_res = mgr.backup_single_repository({"id": "r-dis-db", "name": "DisabledInDb"})
            self.assertEqual(single_db_res["status"], "SKIPPED_DISABLED")
            self.assertFalse(os.path.exists(os.path.join(mgr.mirrors_dir, "DisabledInDb.git")))

        # 3a. LocalBackupManager.backup_all_repositories with explicit repos list
        explicit_repos = [
            {"id": "r-active", "name": "CommonLib", "remoteUrl": self.common_remote, "webUrl": self.common_remote, "isDisabled": False, "last_push_id": 10},
            {"id": "r-dis-a", "name": "DisabledRepoA", "remoteUrl": "/nonexistent/a", "isDisabled": True, "last_push_id": 20},
            {"id": "r-dis-b", "name": "DisabledRepoB", "remoteUrl": "/nonexistent/b", "is_disabled": "true", "last_push_id": 21},
        ]
        manifest_explicit = mgr.backup_all_repositories(repos=explicit_repos, force=True)
        self.assertEqual(manifest_explicit["total_repositories"], 1)
        self.assertEqual(manifest_explicit["ok_count"], 1)
        self.assertEqual(manifest_explicit["failed_count"], 0)
        self.assertEqual(manifest_explicit["ignored_disabled_count"], 2)
        self.assertTrue(os.path.isdir(os.path.join(mgr.mirrors_dir, "CommonLib.git")))
        self.assertFalse(os.path.exists(os.path.join(mgr.mirrors_dir, "DisabledRepoA.git")))
        self.assertFalse(os.path.exists(os.path.join(mgr.mirrors_dir, "DisabledRepoB.git")))

        # 3b. LocalBackupManager.backup_all_repositories with live info_handler (also syncs is_disabled to cache)
        mock_handler = MagicMock()
        mock_handler.get_repositories.return_value = [
            {"id": "r-active", "name": "CommonLib", "remoteUrl": self.common_remote, "webUrl": self.common_remote, "isDisabled": False, "last_push_id": 10},
            {"id": "r-will-disable", "name": "NewlyDisabled", "remoteUrl": "/nonexistent/newdis", "isDisabled": True, "last_push_id": 12},
            {"id": "r-cancel", "name": "CANCEL_OldApp", "remoteUrl": "/nonexistent/cancel", "isDisabled": False, "last_push_id": 13},
        ]
        mgr_live = LocalBackupManager(
            target_dir=self.backup_dir,
            mode="mirror",
            info_handler=mock_handler,
            project_id="ForgejoProj",
            cache_db=self.cache_db,
            auto_configure_safe_directory=False,
        )
        manifest_live = mgr_live.backup_all_repositories(force=False)
        self.assertEqual(manifest_live["total_repositories"], 1)
        self.assertEqual(manifest_live["ignored_disabled_count"], 1)
        self.assertFalse(os.path.exists(os.path.join(mgr_live.mirrors_dir, "NewlyDisabled.git")))
        # Verify cache_db updated is_disabled=1 for NewlyDisabled
        with self.cache_db._connection() as conn:
            row = conn.execute("SELECT is_disabled FROM repositories WHERE id = 'r-will-disable'").fetchone()
            self.assertEqual(row["is_disabled"], 1)

        # 3c. LocalBackupManager.backup_all_repositories cache_db fallback (info_handler fails)
        with self.cache_db._connection() as conn:
            conn.execute(
                "UPDATE repositories SET web_url = ?, raw_json = ? WHERE id = 'r-active'",
                (self.common_remote, json.dumps({"id": "r-active", "name": "CommonLib", "remoteUrl": self.common_remote, "isDisabled": False})),
            )
        mock_handler_fail = MagicMock()
        mock_handler_fail.get_repositories.side_effect = RuntimeError("TFS offline")
        mgr_fallback = LocalBackupManager(
            target_dir=self.backup_dir,
            mode="mirror",
            info_handler=mock_handler_fail,
            project_id="ForgejoProj",
            cache_db=self.cache_db,
            auto_configure_safe_directory=False,
        )
        manifest_fb = mgr_fallback.backup_all_repositories(force=False)
        self.assertEqual(manifest_fb["total_repositories"], 1)
        self.assertEqual(manifest_fb["repositories"][0]["repo_name"], "CommonLib")

        # 4. ForgejoStandbySyncManager skips disabled repos
        fg_client = ForgejoClient("http://forgejo.local:3000", "fg_token")
        fg_client.ensure_org = MagicMock()
        fg_client.ensure_repo = MagicMock(side_effect=lambda org_name, repo_name, default_branch="dev": {
            "html_url": f"http://forgejo.local:3000/{org_name}/{repo_name}",
            "clone_url": os.path.join(self.forgejo_git_dir, f"{repo_name}.git"),
        })
        fg_client.update_repo_metadata = MagicMock()
        fg_client.migrate_pull_mirror = MagicMock()

        sync_mgr = ForgejoStandbySyncManager(
            forgejo_client=fg_client,
            org_name="TestOrg",
            strategy="pull_mirror",
            backup_dir=self.backup_dir,
            info_handler=mock_handler,
            project_id="ForgejoProj",
            cache_db=self.cache_db,
        )
        fg_single = sync_mgr.sync_single_repository({"id": "r-dis-db", "name": "DisabledInDb"})
        self.assertEqual(fg_single["status"], "SKIPPED_DISABLED")
        self.assertEqual(fg_single["action"], "SKIPPED_DISABLED")
        fg_client.migrate_pull_mirror.assert_not_called()

        fg_all_explicit = sync_mgr.sync_all_repositories(repos=[
            {"id": "r-active", "name": "CommonLib", "remoteUrl": self.common_remote, "isDisabled": False},
            {"id": "r-dis-a", "name": "DisabledRepoA", "remoteUrl": "/nonexistent/a", "isDisabled": True},
        ])
        self.assertEqual(fg_all_explicit["total_repositories"], 1)
        self.assertEqual(fg_all_explicit["ok_count"], 1)
        self.assertEqual(fg_all_explicit["ignored_disabled_count"], 1)
        self.assertEqual(fg_client.migrate_pull_mirror.call_count, 1)

        fg_client.migrate_pull_mirror.reset_mock()
        fg_all_live = sync_mgr.sync_all_repositories()
        self.assertEqual(fg_all_live["total_repositories"], 1)
        self.assertEqual(fg_all_live["ignored_disabled_count"], 1)
        self.assertEqual(fg_client.migrate_pull_mirror.call_count, 1)

        # 5. DevOpsBackend.getMigrationStatusList() excludes disabled and CANCEL repos
        backend = DevOpsBackend()
        backend._cache_db = self.cache_db
        backend._project_id = "ForgejoProj"
        status_list = backend.getMigrationStatusList()
        returned_names = [item["repo_name"] for item in status_list]
        self.assertEqual(returned_names, ["CommonLib"])

    def test_git_mirror_commands_run_hidden_without_terminal_window(self):
        """
        Verifies that `_hidden_subprocess_kwargs()` always sets `stdin=subprocess.DEVNULL`
        and, on Windows (`os.name == 'nt'`), adds `CREATE_NO_WINDOW` and `STARTUPINFO`
        with `SW_HIDE`, and that all subprocess calls in `ensure_git_safe_directories`,
        `LocalBackupManager._run_git`, and `ForgejoStandbySyncManager._run_git_push_to_forgejo`
        pass those kwargs without interfering with output capture or logging.
        """
        from types import SimpleNamespace
        from unittest.mock import patch

        # Non-Windows check (or current OS): stdin=DEVNULL must always be present
        base_kw = _hidden_subprocess_kwargs()
        self.assertEqual(base_kw.get("stdin"), subprocess.DEVNULL)

        class FakeStartupInfo:
            def __init__(self):
                self.dwFlags = 0
                self.wShowWindow = None

        fake_create_no_window = 0x08000000
        fake_startf_useshowwindow = 0x00000001
        fake_sw_hide = 0

        with patch("azure.migration_service.os.name", "nt"), \
             patch.object(subprocess, "CREATE_NO_WINDOW", fake_create_no_window, create=True), \
             patch.object(subprocess, "STARTUPINFO", FakeStartupInfo, create=True), \
             patch.object(subprocess, "STARTF_USESHOWWINDOW", fake_startf_useshowwindow, create=True), \
             patch.object(subprocess, "SW_HIDE", fake_sw_hide, create=True):

            win_kw = _hidden_subprocess_kwargs()
            self.assertEqual(win_kw["stdin"], subprocess.DEVNULL)
            self.assertEqual(win_kw["creationflags"], fake_create_no_window)
            self.assertIsInstance(win_kw["startupinfo"], FakeStartupInfo)
            self.assertTrue(win_kw["startupinfo"].dwFlags & fake_startf_useshowwindow)
            self.assertEqual(win_kw["startupinfo"].wShowWindow, fake_sw_hide)

            run_calls = []
            def fake_run(cmd, **kwargs):
                run_calls.append((cmd, kwargs))
                if "show-ref" in cmd:
                    return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="deadbeef refs/heads/dev\n", stderr="")
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

            popen_calls = []
            class FakePopen:
                def __init__(self, cmd, **kwargs):
                    popen_calls.append((cmd, kwargs))
                    self.returncode = 0
                def communicate(self, timeout=None):
                    return ("mirror ok\n", "")

            def _assert_hidden(kw):
                self.assertEqual(kw.get("stdin"), subprocess.DEVNULL)
                self.assertEqual(kw.get("creationflags"), fake_create_no_window)
                si = kw.get("startupinfo")
                self.assertIsInstance(si, FakeStartupInfo)
                self.assertTrue(si.dwFlags & fake_startf_useshowwindow)
                self.assertEqual(si.wShowWindow, fake_sw_hide)

            with patch("subprocess.run", side_effect=fake_run), \
                 patch("subprocess.Popen", side_effect=FakePopen):
                ensure_git_safe_directories(["C:/mirrors"], include_wildcard=True)
                self.assertGreaterEqual(len(run_calls), 2)
                for _, kw in run_calls:
                    _assert_hidden(kw)

                mgr = LocalBackupManager(
                    target_dir=self.backup_dir,
                    mode="mirror",
                    project_id="ForgejoProj",
                    cache_db=self.cache_db,
                    auto_configure_safe_directory=False,
                )
                git_res = mgr._run_git(["remote", "update", "--prune"], cwd=self.backup_dir)
                self.assertEqual(git_res.returncode, 0)
                self.assertIn("mirror ok", git_res.stdout)
                self.assertEqual(len(popen_calls), 1)
                _assert_hidden(popen_calls[0][1])

                run_calls.clear()
                fg_client = ForgejoClient("http://forgejo.local:3000", "tok")
                sync_mgr = ForgejoStandbySyncManager(
                    forgejo_client=fg_client,
                    org_name="TestOrg",
                    strategy="push",
                    backup_dir=self.backup_dir,
                    project_id="ForgejoProj",
                    cache_db=self.cache_db,
                )
                push_res = sync_mgr._run_git_push_to_forgejo(self.backup_dir, "http://forgejo.local:3000/TestOrg/CommonLib.git")
                self.assertEqual(push_res.returncode, 0)
                self.assertEqual(len(run_calls), 2)
                for _, kw in run_calls:
                    _assert_hidden(kw)

    def test_migration_settings_persisted_and_restored_per_project(self):
        """
        Verifies per-project persistence and restoration of all 8 Git-Mirror / Migration
        settings across SQLite `project_config`, `user_settings["migration_by_project"]`,
        `DevOpsBackend.switch_database`, `file_mirror_cli.resolve_mirror_configuration`,
        and `SettingsMigrationTab.qml` compilation.
        """
        from types import SimpleNamespace
        from unittest.mock import patch
        import copy
        import devops_helper
        import file_mirror_cli
        import gui.backend as backend_mod
        import gui.services.settings_service as settings_svc
        from gui.backend import DevOpsBackend
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent
        from PySide6.QtCore import QUrl

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        _app = QGuiApplication.instance() or QGuiApplication([])

        orig_project_id = devops_helper.AZURE_PROJECT_ID
        orig_base_folder = devops_helper.BASE_FOLDER

        db_a_path = os.path.join(self.tmp_dir.name, "tfs_cache_ProjectA.db")
        db_b_path = os.path.join(self.tmp_dir.name, "tfs_cache_ProjectB.db")
        db_a = AzureDevOpsCache(db_a_path)
        db_b = AzureDevOpsCache(db_b_path)
        with db_a._connection() as conn:
            conn.execute(
                "INSERT INTO projects (id, name, last_synced_at) VALUES (?, ?, ?)",
                ("id-a", "ProjectA", "2026-12-05T08:00:00"),
            )
        with db_b._connection() as conn:
            conn.execute(
                "INSERT INTO projects (id, name, last_synced_at) VALUES (?, ?, ?)",
                ("id-b", "ProjectB", "2026-12-05T08:00:00"),
            )
        db_a.set_config("AZURE_PROJECT_ID", "ProjectA")
        db_a.set_config("PROJECT_NAME", "ProjectA")
        db_b.set_config("AZURE_PROJECT_ID", "ProjectB")
        db_b.set_config("PROJECT_NAME", "ProjectB")

        reports_b = os.path.join(self.tmp_dir.name, "reports_b")
        db_b.set_config("REPORTS_DIR", reports_b)

        store = {
            "db_path": db_a_path,
            "migration": {
                "backup_target_dir": "/legacy/global/backup",
                "backup_mode": "worktree",
                "forgejo_url": "http://legacy-forgejo:3000",
            },
        }

        def _fake_load():
            return copy.deepcopy(store)

        def _fake_save(cfg):
            store.clear()
            store.update(copy.deepcopy(cfg))

        backup_dir_a = os.path.join(self.tmp_dir.name, "backup_proj_a")
        backup_dir_b = os.path.join(self.tmp_dir.name, "backup_proj_b")

        try:
            with patch.object(backend_mod, "_load_user_settings", side_effect=_fake_load), \
                 patch.object(backend_mod, "_save_user_settings", side_effect=_fake_save), \
                 patch.object(settings_svc, "load_user_settings", side_effect=_fake_load), \
                 patch.object(DevOpsBackend, "configureGitSafeDirectory", return_value=[]), \
                 patch.object(DevOpsBackend, "startup_load_async", return_value=None):

                backend = DevOpsBackend()
                if hasattr(backend, "_auto_sync_timer") and backend._auto_sync_timer:
                    backend._auto_sync_timer.stop()

                mig_signals = []
                backend.migrationSettingsChanged.connect(lambda: mig_signals.append(True))

                self.assertTrue(backend.switch_database(db_a_path))
                self.assertGreaterEqual(len(mig_signals), 1)
                self.assertEqual(backend.selectedProject, "ProjectA")

                # 1. Save all 8 settings on Project A
                backend.backupTargetDir = backup_dir_a
                backend.backupMode = "mirror"
                backend.setBackupGitTimeoutMinutes(0)
                backend.forgejoUrl = "http://forgejo-a.local:3000/"
                backend.forgejoToken = "token-a-secret"
                backend.forgejoOrg = "OrgAlpha"
                backend.forgejoStrategy = "pull_mirror"
                backend.autoStandbySync = True

                # Verify SQLite project_config on Project A
                cfg_a = db_a.get_all_config()
                self.assertEqual(cfg_a.get("BACKUP_TARGET_DIR"), backup_dir_a)
                self.assertEqual(cfg_a.get("BACKUP_MODE"), "mirror")
                self.assertEqual(cfg_a.get("BACKUP_GIT_TIMEOUT_MINUTES"), "0")
                self.assertEqual(cfg_a.get("FORGEJO_URL"), "http://forgejo-a.local:3000")
                self.assertEqual(cfg_a.get("FORGEJO_TOKEN"), "token-a-secret")
                self.assertEqual(cfg_a.get("FORGEJO_ORG"), "OrgAlpha")
                self.assertEqual(cfg_a.get("FORGEJO_STRATEGY"), "pull_mirror")
                self.assertEqual(cfg_a.get("AUTO_STANDBY_SYNC"), "true")

                # Verify migration_by_project["ProjectA"]
                proj_a_cfg = store.get("migration_by_project", {}).get("ProjectA", {})
                self.assertEqual(proj_a_cfg.get("backup_target_dir"), backup_dir_a)
                self.assertEqual(proj_a_cfg.get("backup_mode"), "mirror")
                self.assertEqual(proj_a_cfg.get("git_timeout_minutes"), 0)
                self.assertEqual(proj_a_cfg.get("forgejo_url"), "http://forgejo-a.local:3000")
                self.assertEqual(proj_a_cfg.get("forgejo_token"), "token-a-secret")
                self.assertEqual(proj_a_cfg.get("forgejo_org"), "OrgAlpha")
                self.assertEqual(proj_a_cfg.get("forgejo_strategy"), "pull_mirror")
                self.assertIs(proj_a_cfg.get("auto_standby_sync"), True)

                # 2. Switch to Project B -> must get Project B's own defaults (NO leakage from Project A or legacy!)
                mig_signals.clear()
                self.assertTrue(backend.switch_database(db_b_path))
                self.assertGreaterEqual(len(mig_signals), 1)
                self.assertEqual(backend.selectedProject, "ProjectB")
                self.assertEqual(backend.backupTargetDir, os.path.join(reports_b, "backup"))
                self.assertEqual(backend.backupMode, "both")
                self.assertEqual(backend.backupGitTimeoutMinutes, 60)
                self.assertEqual(backend.forgejoUrl, "")
                self.assertEqual(backend.forgejoToken, "")
                self.assertEqual(backend.forgejoOrg, "ProjectB")
                self.assertEqual(backend.forgejoStrategy, "push")
                self.assertFalse(backend.autoStandbySync)

                # Save distinct settings on Project B
                backend.backupTargetDir = backup_dir_b
                backend.backupMode = "worktree"
                backend.setBackupGitTimeoutMinutes(120)
                backend.forgejoUrl = "https://forgejo-b.local:3443"
                backend.forgejoToken = "token-b-secret"
                backend.forgejoOrg = "OrgBeta"
                backend.forgejoStrategy = "push"
                backend.autoStandbySync = False

                # 3. Switch back to Project A -> all exact settings restored & signal emitted
                mig_signals.clear()
                self.assertTrue(backend.switch_database(db_a_path))
                self.assertGreaterEqual(len(mig_signals), 1)
                self.assertEqual(backend.selectedProject, "ProjectA")
                self.assertEqual(backend.backupTargetDir, backup_dir_a)
                self.assertEqual(backend.backupMode, "mirror")
                self.assertEqual(backend.backupGitTimeoutMinutes, 0)
                self.assertEqual(backend.forgejoUrl, "http://forgejo-a.local:3000")
                self.assertEqual(backend.forgejoToken, "token-a-secret")
                self.assertEqual(backend.forgejoOrg, "OrgAlpha")
                self.assertEqual(backend.forgejoStrategy, "pull_mirror")
                self.assertTrue(backend.autoStandbySync)

                # 4. Verify file_mirror_cli.resolve_mirror_configuration reads per-project SQLite settings
                resolved_a = file_mirror_cli.resolve_mirror_configuration(SimpleNamespace(db_path=db_a_path))
                self.assertEqual(resolved_a["project_id"], "ProjectA")
                self.assertEqual(resolved_a["target_dir"], os.path.abspath(backup_dir_a))
                self.assertEqual(resolved_a["mode"], "mirror")
                self.assertEqual(resolved_a["git_timeout_minutes"], 0)
                self.assertEqual(resolved_a["forgejo_url"], "http://forgejo-a.local:3000")
                self.assertEqual(resolved_a["forgejo_token"], "token-a-secret")
                self.assertEqual(resolved_a["forgejo_org"], "OrgAlpha")
                self.assertEqual(resolved_a["forgejo_strategy"], "pull_mirror")

                resolved_b = file_mirror_cli.resolve_mirror_configuration(SimpleNamespace(db_path=db_b_path))
                self.assertEqual(resolved_b["project_id"], "ProjectB")
                self.assertEqual(resolved_b["target_dir"], os.path.abspath(backup_dir_b))
                self.assertEqual(resolved_b["mode"], "worktree")
                self.assertEqual(resolved_b["git_timeout_minutes"], 120)
                self.assertEqual(resolved_b["forgejo_url"], "https://forgejo-b.local:3443")
                self.assertEqual(resolved_b["forgejo_token"], "token-b-secret")
                self.assertEqual(resolved_b["forgejo_org"], "OrgBeta")
                self.assertEqual(resolved_b["forgejo_strategy"], "push")

            # 5. Verify SettingsMigrationTab.qml compiles with zero QML errors
            engine = QQmlApplicationEngine()
            mig_qml = os.path.join(src_dir, "gui", "qml", "views", "settings", "SettingsMigrationTab.qml")
            comp = QQmlComponent(engine, QUrl.fromLocalFile(mig_qml))
            self.assertFalse(comp.isError(), f"SettingsMigrationTab.qml errors: {[e.toString() for e in comp.errors()]}")
        finally:
            devops_helper.AZURE_PROJECT_ID = orig_project_id
            devops_helper.BASE_FOLDER = orig_base_folder

    def test_scan_worktree_modifications_detects_dirty_unpushed_and_clean_repos(self):
        """
        Verifies `scan_worktree_modifications` and `LocalBackupManager.scan_worktree_modifications`
        accurately detect uncommitted changes and unpushed local commits across `<target_dir>/worktrees/`
        without ever pushing to upstream remotes.
        """
        from azure import scan_worktree_modifications as exported_scan

        scan_target = os.path.join(self.tmp_dir.name, "scan_backup_target")
        worktrees_dir = os.path.join(scan_target, "worktrees")
        bare_remotes_dir = os.path.join(self.tmp_dir.name, "scan_bare_remotes")
        seed_dir = os.path.join(self.tmp_dir.name, "scan_seed")
        os.makedirs(worktrees_dir, exist_ok=True)
        os.makedirs(bare_remotes_dir, exist_ok=True)
        os.makedirs(seed_dir, exist_ok=True)

        remote_heads_before = {}
        for name in ("CleanRepo", "DirtyRepo", "UnpushedRepo"):
            bare_path = os.path.join(bare_remotes_dir, f"{name}.git")
            seed_repo = os.path.join(seed_dir, name)
            wt_repo = os.path.join(worktrees_dir, name)

            self._run_git(["init", "--bare", "-b", "dev", bare_path], self.tmp_dir.name)
            self._run_git(["clone", bare_path, seed_repo], self.tmp_dir.name)
            self._run_git(["checkout", "-b", "dev"], seed_repo)
            with open(os.path.join(seed_repo, "README.md"), "w", encoding="utf-8") as f:
                f.write(f"# {name}\n")
            self._run_git(["add", "README.md"], seed_repo)
            self._run_git(["commit", "-m", f"Initial commit for {name}"], seed_repo)
            self._run_git(["push", "-u", "origin", "dev"], seed_repo)
            remote_heads_before[name] = self._run_git(["rev-parse", "refs/heads/dev"], bare_path)

            self._run_git(["clone", "-b", "dev", bare_path, wt_repo], self.tmp_dir.name)

        # 1. DirtyRepo: modified tracked file + untracked file
        dirty_wt = os.path.join(worktrees_dir, "DirtyRepo")
        with open(os.path.join(dirty_wt, "README.md"), "a", encoding="utf-8") as f:
            f.write("Local edit\n")
        with open(os.path.join(dirty_wt, "untracked_notes.txt"), "w", encoding="utf-8") as f:
            f.write("draft\n")

        # 2. UnpushedRepo: committed locally ahead of origin/dev
        unpushed_wt = os.path.join(worktrees_dir, "UnpushedRepo")
        with open(os.path.join(unpushed_wt, "feature.txt"), "w", encoding="utf-8") as f:
            f.write("new feature\n")
        self._run_git(["add", "feature.txt"], unpushed_wt)
        self._run_git(["commit", "-m", "Local unpushed commit"], unpushed_wt)

        res = exported_scan(scan_target)
        self.assertEqual(res["target_dir"], os.path.abspath(scan_target))
        self.assertEqual(res["worktrees_dir"], os.path.abspath(worktrees_dir))
        self.assertEqual(res["total_scanned"], 3)
        self.assertEqual(res["modified_count"], 2)
        self.assertEqual(res["clean_count"], 1)
        self.assertEqual(res["uncommitted_repos_count"], 1)
        self.assertEqual(res["unpushed_repos_count"], 1)

        mod_names = [r["repo_name"] for r in res["modified_repositories"]]
        self.assertEqual(mod_names, ["DirtyRepo", "UnpushedRepo"])

        by_name = {r["repo_name"]: r for r in res["repositories"]}
        clean_entry = by_name["CleanRepo"]
        self.assertFalse(clean_entry["is_modified"])
        self.assertEqual(clean_entry["hint"], "Clean")
        self.assertEqual(clean_entry["branch"], "dev")

        dirty_entry = by_name["DirtyRepo"]
        self.assertTrue(dirty_entry["is_modified"])
        self.assertTrue(dirty_entry["has_uncommitted_changes"])
        self.assertFalse(dirty_entry["has_unpushed_commits"])
        self.assertGreaterEqual(dirty_entry["changed_files_count"], 2)
        self.assertGreaterEqual(dirty_entry["unstaged_count"], 1)
        self.assertGreaterEqual(dirty_entry["untracked_count"], 1)
        self.assertIn("README.md", dirty_entry["changed_files_preview"])
        self.assertIn("untracked_notes.txt", dirty_entry["changed_files_preview"])
        self.assertIn("VSCode or Explorer", dirty_entry["hint"])

        unpushed_entry = by_name["UnpushedRepo"]
        self.assertTrue(unpushed_entry["is_modified"])
        self.assertFalse(unpushed_entry["has_uncommitted_changes"])
        self.assertTrue(unpushed_entry["has_unpushed_commits"])
        self.assertEqual(unpushed_entry["ahead_count"], 1)
        self.assertIn("unpushed commit", unpushed_entry["hint"])
        self.assertIn("VSCode or Explorer", unpushed_entry["hint"])

        # Convenience method on LocalBackupManager matches direct helper
        mgr = LocalBackupManager(target_dir=scan_target, mode="worktree", auto_configure_safe_directory=False)
        mgr_res = mgr.scan_worktree_modifications()
        self.assertEqual(mgr_res["modified_count"], 2)
        self.assertEqual([r["repo_name"] for r in mgr_res["modified_repositories"]], ["DirtyRepo", "UnpushedRepo"])

        # Confirm scanner never pushed to any upstream bare remote
        for name, old_sha in remote_heads_before.items():
            bare_path = os.path.join(bare_remotes_dir, f"{name}.git")
            self.assertEqual(self._run_git(["rev-parse", "refs/heads/dev"], bare_path), old_sha)

    def test_backend_worktree_scan_and_open_in_vscode_or_explorer(self):
        """
        Verifies `DevOpsBackend.scanWorktreeModificationsAsync()` runs non-blockingly even when
        `backend._is_busy = True`, emits `worktreeScanCompleted`, stores `getLastWorktreeScan()`,
        and verifies `open_path_in_vscode()` + Explorer fallback + `SettingsMigrationTab.qml`.
        """
        import copy
        import time
        from unittest.mock import patch
        import gui.backend as backend_mod
        import gui.services.settings_service as settings_svc
        from gui.backend import DevOpsBackend
        from PySide6.QtCore import QCoreApplication, QUrl
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        _app = QGuiApplication.instance() or QGuiApplication([])

        scan_target = os.path.join(self.tmp_dir.name, "backend_scan_target")
        sample_wt = os.path.join(scan_target, "worktrees", "SampleRepo")
        os.makedirs(sample_wt, exist_ok=True)
        self._run_git(["init", "-b", "dev"], sample_wt)
        with open(os.path.join(sample_wt, "file.txt"), "w", encoding="utf-8") as f:
            f.write("hello\n")
        self._run_git(["add", "file.txt"], sample_wt)
        self._run_git(["commit", "-m", "init"], sample_wt)
        with open(os.path.join(sample_wt, "file.txt"), "a", encoding="utf-8") as f:
            f.write("dirty\n")

        store = {}
        with patch.object(backend_mod, "_load_user_settings", side_effect=lambda: copy.deepcopy(store)), \
             patch.object(backend_mod, "_save_user_settings", side_effect=lambda cfg: store.update(copy.deepcopy(cfg))), \
             patch.object(settings_svc, "load_user_settings", side_effect=lambda: copy.deepcopy(store)), \
             patch.object(DevOpsBackend, "configureGitSafeDirectory", return_value=[]), \
             patch.object(DevOpsBackend, "startup_load_async", return_value=None):

            backend = DevOpsBackend()
            if hasattr(backend, "_auto_sync_timer") and backend._auto_sync_timer:
                backend._auto_sync_timer.stop()

            # Simulate another long-running job holding _is_busy=True
            backend._is_busy = True

            scan_events = []
            scanning_states = []
            backend.worktreeScanCompleted.connect(lambda res: scan_events.append(res))
            backend.isScanningWorktreesChanged.connect(lambda: scanning_states.append(backend.isScanningWorktrees))

            worker = backend.scanWorktreeModificationsAsync(scan_target)
            self.assertIsNotNone(worker)

            deadline = time.monotonic() + 10.0
            while not scan_events and time.monotonic() < deadline:
                QCoreApplication.processEvents()
                time.sleep(0.02)
            if worker.isRunning():
                worker.wait(5000)
                QCoreApplication.processEvents()

            self.assertEqual(len(scan_events), 1)
            self.assertFalse(backend.isScanningWorktrees)
            self.assertIn(True, scanning_states)
            self.assertIn(False, scanning_states)

            scan_res = scan_events[0]
            self.assertEqual(scan_res["total_scanned"], 1)
            self.assertEqual(scan_res["modified_count"], 1)
            self.assertEqual(scan_res["modified_repositories"][0]["repo_name"], "SampleRepo")
            self.assertEqual(backend.getLastWorktreeScan().get("modified_count"), 1)

            # Verify open_path_in_vscode launches VSCode with hidden subprocess kwargs when found
            with patch("gui.backend.shutil.which", return_value="/usr/bin/code"), \
                 patch("gui.backend.subprocess.Popen") as mock_popen:
                ok = backend.open_path_in_vscode(sample_wt)
                self.assertTrue(ok)
                mock_popen.assert_called_once()
                call_args, call_kwargs = mock_popen.call_args
                self.assertEqual(call_args[0], ["/usr/bin/code", os.path.abspath(sample_wt)])
                self.assertEqual(call_kwargs.get("stdin"), subprocess.DEVNULL)
                if os.name == "nt":
                    self.assertEqual(call_kwargs.get("creationflags"), subprocess.CREATE_NO_WINDOW)

            # Verify fallback to open_path_in_explorer when VSCode is not found
            with patch("gui.backend.shutil.which", return_value=None), \
                 patch("gui.backend.os.path.isfile", return_value=False), \
                 patch.object(backend, "open_path_in_explorer") as mock_explorer:
                ok_missing = backend.openInVSCode(sample_wt)
                self.assertFalse(ok_missing)
                mock_explorer.assert_called_once_with(os.path.abspath(sample_wt))

            # Verify SettingsMigrationTab.qml compiles with zero QML errors
            engine = QQmlApplicationEngine()
            mig_qml = os.path.join(src_dir, "gui", "qml", "views", "settings", "SettingsMigrationTab.qml")
            comp = QQmlComponent(engine, QUrl.fromLocalFile(mig_qml))
            self.assertFalse(comp.isError(), f"SettingsMigrationTab.qml errors: {[e.toString() for e in comp.errors()]}")




if __name__ == "__main__":
    unittest.main()
