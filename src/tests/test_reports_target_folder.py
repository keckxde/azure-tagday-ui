# -*- coding: UTF-8 -*-
import os
import sys
import unittest
import tempfile
import sqlite3

# Add src directory to sys.path
src_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if src_dir not in sys.path:
    sys.path.insert(0, src_dir)

import utils
import devops_helper
import generate_tagday_report
import generate_revision
import generate_artifacts_report
import generate_sprint_report
import generate_rescheduling_report
from azure import AzureDevOpsCache


class TestReportsTargetFolder(unittest.TestCase):

    def setUp(self):
        self.orig_base_folder = devops_helper.BASE_FOLDER
        self.orig_env_reports_dir = os.environ.get("REPORTS_DIR")
        self.orig_env_base_folder = os.environ.get("BASE_FOLDER")

    def tearDown(self):
        devops_helper.BASE_FOLDER = self.orig_base_folder
        if self.orig_env_reports_dir is not None:
            os.environ["REPORTS_DIR"] = self.orig_env_reports_dir
        else:
            os.environ.pop("REPORTS_DIR", None)
        if self.orig_env_base_folder is not None:
            os.environ["BASE_FOLDER"] = self.orig_env_base_folder
        else:
            os.environ.pop("BASE_FOLDER", None)

    def test_utils_get_reports_dir_default_and_env(self):
        # When not set, defaults to reports folder under cwd or custom default
        os.environ.pop("REPORTS_DIR", None)
        os.environ.pop("BASE_FOLDER", None)
        self.assertEqual(utils.get_reports_dir(), os.path.normpath(os.path.join(os.getcwd(), "reports")))
        self.assertEqual(utils.get_reports_dir(default="custom/path"), os.path.normpath("custom/path"))

        # When set via environment variable
        with tempfile.TemporaryDirectory() as tmp_dir:
            os.environ["REPORTS_DIR"] = tmp_dir
            self.assertEqual(utils.get_reports_dir(), os.path.normpath(tmp_dir))
            self.assertEqual(devops_helper.get_reports_dir(), os.path.normpath(tmp_dir))

    def test_generate_revision_reads_baseline_and_writes_to_configured_target(self):
        with tempfile.TemporaryDirectory() as baseline_dir, tempfile.TemporaryDirectory() as target_dir:
            # 1. Create a baseline REVISION.md in baseline_dir
            baseline_file = os.path.join(baseline_dir, "REVISION.md")
            baseline_content = """# Revision History

| Package | SuperInstaller | Unstable (Nightly) | Stable | Last Change | Owner |
| ------- | -------------- | ------------------ | ------ | ----------- | ----- |
| [CoreRepo](#corerepo) | v1.0.0 | v1.0.0 | v1.0.0 | 0 | Bob |

### CoreRepo

**Info:**
* Baseline package description

**Version:**
| Date | Version | Stable | Description |
| ---- | ------- | ------ | ----------- |
| 10.05.25 | v1.0.0 | Yes | Initial baseline release |
"""
            with open(baseline_file, "w", encoding="utf-8") as f:
                f.write(baseline_content)

            # 2. Setup DB with new tag and PR
            db_path = os.path.join(target_dir, "test.db")
            cache = AzureDevOpsCache(db_path)
            with cache._connection() as conn:
                conn.execute("INSERT INTO projects (id, name) VALUES (?, ?)", ("proj-1", "DemoProj"))
                conn.execute("INSERT INTO repositories (id, name, project_id) VALUES (?, ?, ?)", ("repo-1", "CoreRepo", "proj-1"))
                conn.execute(
                    "INSERT INTO tags (name, repo_id, commit_date, commit_id, is_stable, is_unstable, committer_name) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("v1.1.0", "repo-1", "2026-09-20T10:00:00", "commit-123", 1, 0, "Alice")
                )
                conn.execute(
                    "INSERT INTO pull_requests (id, repo_id, title, closed_date, raw_json) VALUES (?, ?, ?, ?, ?)",
                    (201, "repo-1", "Add feature XYZ", "2026-09-18T12:00:00", '{"lastMergeCommit": {"commitId": "commit-123"}}')
                )

            # Configure target reports directory
            os.environ["REPORTS_DIR"] = target_dir
            devops_helper.BASE_FOLDER = target_dir

            # Generate revision report specifying target path in target_dir
            target_report_file = os.path.join(target_dir, "REVISION.md")

            success = generate_revision.generate_revision_md(db_path, revision_md_path=target_report_file)
            self.assertTrue(success)
            self.assertTrue(os.path.exists(target_report_file))

            with open(target_report_file, "r", encoding="utf-8") as f:
                generated = f.read()
            self.assertIn("CoreRepo", generated)
            self.assertIn("v1.1.0", generated)

    def test_generate_tagday_report_in_configured_folder(self):
        with tempfile.TemporaryDirectory() as target_dir:
            db_path = os.path.join(target_dir, "test.db")
            cache = AzureDevOpsCache(db_path)
            with cache._connection() as conn:
                conn.execute("INSERT INTO projects (id, name) VALUES (?, ?)", ("p1", "TestProject"))
                conn.execute("INSERT INTO repositories (id, name, project_id, default_branch) VALUES (?, ?, ?, ?)", ("r1", "RepoAlpha", "p1", "main"))
                conn.execute("INSERT INTO tags (name, repo_id, commit_date, commit_id, is_stable, is_unstable) VALUES (?, ?, ?, ?, ?, ?)",
                             ("v1.0.2630", "r1", "2026-08-01T00:00:00", "c1", 1, 0))

            os.environ["REPORTS_DIR"] = target_dir
            devops_helper.BASE_FOLDER = target_dir

            success = devops_helper.generate_tagday_report(
                db_path=db_path,
                project_id="TestProject",
                reports_dir=target_dir
            )
            self.assertTrue(success)
            expected_tagday = os.path.join(target_dir, "TAGDAY.md")
            self.assertTrue(os.path.exists(expected_tagday))
            with open(expected_tagday, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertIn("Tag Day", content)

    def test_generate_artifacts_report_in_configured_folder(self):
        with tempfile.TemporaryDirectory() as target_dir:
            db_path = os.path.join(target_dir, "test.db")
            cache = AzureDevOpsCache(db_path)
            with cache._connection() as conn:
                conn.execute("INSERT INTO projects (id, name) VALUES (?, ?)", ("p1", "TestProject"))

            os.environ["REPORTS_DIR"] = target_dir
            devops_helper.BASE_FOLDER = target_dir

            success = devops_helper.generate_artifacts_report(
                db_path=db_path,
                reports_dir=target_dir
            )
            self.assertTrue(success)
            expected_md = os.path.join(target_dir, "BUILD_ARTIFACTS.md")
            expected_csv = os.path.join(target_dir, "BUILD_ARTIFACTS.csv")
            self.assertTrue(os.path.exists(expected_md))
            self.assertTrue(os.path.exists(expected_csv))

    def test_generate_sprint_and_rescheduling_reports_in_configured_folder(self):
        with tempfile.TemporaryDirectory() as target_dir:
            db_path = os.path.join(target_dir, "test.db")
            cache = AzureDevOpsCache(db_path)
            with cache._connection() as conn:
                conn.execute("INSERT INTO projects (id, name) VALUES (?, ?)", ("p1", "TestProject"))

            os.environ["REPORTS_DIR"] = target_dir
            devops_helper.BASE_FOLDER = target_dir

            # Sprint report
            md_out = os.path.join(target_dir, "SPRINT_REPORT_week-2635.md")
            csv_out = os.path.join(target_dir, "SPRINT_REPORT_week-2635.csv")
            data, md_content = generate_sprint_report.generate_sprint_report(
                cache,
                sprint_name="week-2635",
                output_md=md_out,
                output_csv=csv_out
            )
            self.assertTrue(os.path.exists(md_out))
            self.assertTrue(os.path.exists(csv_out))

            # Rescheduling report
            res = generate_rescheduling_report.generate_rescheduling_report(
                cache_db=cache,
                output_md=os.path.join(target_dir, "RESCHEDULING_REPORT.md"),
                output_csv=os.path.join(target_dir, "RESCHEDULING_REPORT.csv")
            )
            self.assertTrue(res["success"])
            self.assertTrue(os.path.exists(res["md_path"]))
            self.assertTrue(os.path.exists(res["csv_path"]))

    def test_reports_dir_persisted_and_restored_per_project(self):
        """
        Verifies per-project persistence and restoration of reportsDir / REPORTS_DIR /
        revisionFilePath / tagdayFilePath across SQLite project_config,
        user_settings["reports_dir_by_project"], DevOpsBackend.switch_database,
        and SettingsReportsTab.qml compilation.
        """
        import copy
        from unittest.mock import patch
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent
        from PySide6.QtCore import QUrl
        import gui.backend as backend_mod
        import gui.services.settings_service as settings_svc
        from gui.backend import DevOpsBackend

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        _app = QGuiApplication.instance() or QGuiApplication([])

        orig_project_id = devops_helper.AZURE_PROJECT_ID
        orig_tagday_md = devops_helper.TAGDAY_FILE_MD
        orig_revision_md = devops_helper.REVISION_FILE_MD
        orig_artifacts_md = devops_helper.BUILD_ARTIFACTS_MD
        orig_artifacts_csv = devops_helper.BUILD_ARTIFACTS_CSV
        os.environ.pop("REPORTS_DIR", None)
        os.environ.pop("BASE_FOLDER", None)

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_a_path = os.path.join(tmp_dir, "tfs_cache_ProjectA.db")
            db_b_path = os.path.join(tmp_dir, "tfs_cache_ProjectB.db")
            reports_a = os.path.join(tmp_dir, "reports_project_a")
            reports_b = os.path.join(tmp_dir, "reports_project_b")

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
            db_a.set_config("TAGDAY_FILE_MD", "TAGDAY_A.md")
            db_a.set_config("REVISION_FILE_MD", "REVISION_A.md")
            db_b.set_config("AZURE_PROJECT_ID", "ProjectB")
            db_b.set_config("PROJECT_NAME", "ProjectB")

            store = {"db_path": db_a_path}

            def _fake_load():
                return copy.deepcopy(store)

            def _fake_save(cfg):
                store.clear()
                store.update(copy.deepcopy(cfg))

            backend = None
            try:
                with patch.object(backend_mod, "_load_user_settings", side_effect=_fake_load), \
                     patch.object(backend_mod, "_save_user_settings", side_effect=_fake_save), \
                     patch.object(settings_svc, "load_user_settings", side_effect=_fake_load), \
                     patch.object(settings_svc, "save_user_settings", side_effect=_fake_save), \
                     patch.object(utils, "_load_active_user_settings", side_effect=_fake_load), \
                     patch.object(DevOpsBackend, "startup_load_async", return_value=None):

                    backend = DevOpsBackend()
                    if hasattr(backend, "_auto_sync_timer") and backend._auto_sync_timer:
                        backend._auto_sync_timer.stop()

                    reports_signals = []
                    backend.reportsDirChanged.connect(lambda: reports_signals.append(True))

                    # 1. Switch to Project A and set reportsDir -> persisted per-project, NOT globally
                    self.assertTrue(backend.switch_database(db_a_path))
                    self.assertEqual(backend.selectedProject, "ProjectA")

                    reports_signals.clear()
                    backend.setReportsDir(reports_a)
                    self.assertGreaterEqual(len(reports_signals), 1)
                    self.assertEqual(backend.reportsDir, os.path.normpath(reports_a))
                    self.assertEqual(backend.effectiveReportsDir, os.path.normpath(reports_a))
                    self.assertEqual(db_a.get_config("REPORTS_DIR"), os.path.normpath(reports_a))
                    self.assertEqual(
                        store.get("reports_dir_by_project", {}).get("ProjectA"),
                        os.path.normpath(reports_a),
                    )
                    self.assertNotIn("reports_dir", store)

                    # 2. Switch to Project B (fresh DB) -> resets to defaults, NO leakage from Project A
                    reports_signals.clear()
                    self.assertTrue(backend.switch_database(db_b_path))
                    self.assertGreaterEqual(len(reports_signals), 1)
                    self.assertEqual(backend.selectedProject, "ProjectB")
                    default_reports = utils.get_reports_dir()
                    self.assertEqual(backend.reportsDir, "")
                    self.assertEqual(backend.effectiveReportsDir, default_reports)
                    self.assertEqual(backend.revisionFilePath, os.path.join(default_reports, "REVISION.md"))
                    self.assertEqual(backend.tagdayFilePath, os.path.join(default_reports, "TAGDAY.md"))
                    self.assertEqual(devops_helper.BASE_FOLDER, default_reports)

                    # 3. Set distinct reportsDir on Project B -> persisted independently
                    backend.setReportsDir(reports_b)
                    self.assertEqual(backend.reportsDir, os.path.normpath(reports_b))
                    self.assertEqual(db_b.get_config("REPORTS_DIR"), os.path.normpath(reports_b))
                    self.assertEqual(
                        store.get("reports_dir_by_project", {}).get("ProjectB"),
                        os.path.normpath(reports_b),
                    )
                    self.assertEqual(
                        store.get("reports_dir_by_project", {}).get("ProjectA"),
                        os.path.normpath(reports_a),
                    )

                    # 4. Switch back to Project A -> restores Project A's exact paths and BASE_FOLDER
                    reports_signals.clear()
                    self.assertTrue(backend.switch_database(db_a_path))
                    self.assertGreaterEqual(len(reports_signals), 1)
                    self.assertEqual(backend.reportsDir, os.path.normpath(reports_a))
                    self.assertEqual(backend.effectiveReportsDir, os.path.normpath(reports_a))
                    self.assertEqual(
                        backend.revisionFilePath,
                        os.path.join(os.path.normpath(reports_a), "REVISION_A.md"),
                    )
                    self.assertEqual(
                        backend.tagdayFilePath,
                        os.path.join(os.path.normpath(reports_a), "TAGDAY_A.md"),
                    )
                    self.assertEqual(devops_helper.BASE_FOLDER, os.path.normpath(reports_a))

                    # 5. Reset Project A -> empty REPORTS_DIR persisted for Project A without affecting Project B
                    backend.setReportsDir("")
                    self.assertEqual(backend.reportsDir, "")
                    self.assertEqual(db_a.get_config("REPORTS_DIR"), "")
                    self.assertEqual(store.get("reports_dir_by_project", {}).get("ProjectA"), "")
                    self.assertEqual(db_b.get_config("REPORTS_DIR"), os.path.normpath(reports_b))
                    self.assertEqual(
                        store.get("reports_dir_by_project", {}).get("ProjectB"),
                        os.path.normpath(reports_b),
                    )
                    self.assertEqual(backend.effectiveReportsDir, utils.get_reports_dir())

                    # Switching back to Project B confirms Project B still retains its custom folder
                    self.assertTrue(backend.switch_database(db_b_path))
                    self.assertEqual(backend.reportsDir, os.path.normpath(reports_b))

                # 6. Verify SettingsReportsTab.qml compiles with zero QML errors
                engine = QQmlApplicationEngine()
                reports_qml = os.path.join(src_dir, "gui", "qml", "views", "settings", "SettingsReportsTab.qml")
                comp = QQmlComponent(engine, QUrl.fromLocalFile(reports_qml))
                self.assertFalse(
                    comp.isError(),
                    f"SettingsReportsTab.qml errors: {[e.toString() for e in comp.errors()]}",
                )
            finally:
                if backend is not None and hasattr(backend, "_auto_sync_timer") and backend._auto_sync_timer:
                    backend._auto_sync_timer.stop()
                devops_helper.AZURE_PROJECT_ID = orig_project_id
                devops_helper.TAGDAY_FILE_MD = orig_tagday_md
                devops_helper.REVISION_FILE_MD = orig_revision_md
                devops_helper.BUILD_ARTIFACTS_MD = orig_artifacts_md
                devops_helper.BUILD_ARTIFACTS_CSV = orig_artifacts_csv

    def test_release_doc_generation_uncoupled_from_background_jobs(self):
        """
        Verifies generate_revision_report_async and generate_tagday_report_async use
        the dedicated release-doc worker independent of global isBusy / _worker,
        never call refresh_all_data(), guard against concurrent duplicates, reset
        state on error, and compile cleanly in the relevant QML tabs.
        """
        import copy
        from unittest.mock import MagicMock, patch
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent
        from PySide6.QtCore import QUrl
        import gui.backend as backend_mod
        import gui.services.settings_service as settings_svc
        from gui.backend import DevOpsBackend

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QGuiApplication.instance() or QGuiApplication([])

        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "test_release_doc.db")
            cache = AzureDevOpsCache(db_path)
            with cache._connection() as conn:
                conn.execute(
                    "INSERT INTO projects (id, name, last_synced_at) VALUES (?, ?, ?)",
                    ("proj-1", "DemoProject", "2026-12-05T08:00:00"),
                )

            store = {"db_path": db_path}

            def _fake_load():
                return copy.deepcopy(store)

            def _fake_save(cfg):
                store.clear()
                store.update(copy.deepcopy(cfg))

            backend = None
            try:
                with patch.object(backend_mod, "_load_user_settings", side_effect=_fake_load), \
                     patch.object(backend_mod, "_save_user_settings", side_effect=_fake_save), \
                     patch.object(settings_svc, "load_user_settings", side_effect=_fake_load), \
                     patch.object(settings_svc, "save_user_settings", side_effect=_fake_save), \
                     patch.object(utils, "_load_active_user_settings", side_effect=_fake_load), \
                     patch.object(DevOpsBackend, "startup_load_async", return_value=None):

                    backend = DevOpsBackend()
                    if hasattr(backend, "_auto_sync_timer") and backend._auto_sync_timer:
                        backend._auto_sync_timer.stop()

                    backend._db_path = db_path
                    backend.get_effective_reports_dir = lambda: tmp_dir
                    backend.refresh_all_data = MagicMock()
                    backend._run_worker = MagicMock(side_effect=AssertionError("_run_worker must not be called"))

                    sentinel_worker = object()
                    backend._is_busy = True
                    backend._worker = sentinel_worker
                    backend._status_message = "Backing up repositories..."

                    doc_states = []
                    log_messages = []
                    backend.isGeneratingReleaseDocChanged.connect(
                        lambda: doc_states.append(backend.isGeneratingReleaseDoc)
                    )
                    backend.logMessage.connect(lambda m: log_messages.append(m))

                    self.assertFalse(backend.isGeneratingReleaseDoc)

                    # 1. generate_revision_report_async runs while _is_busy == True + concurrent duplicate ignored
                    with patch.object(devops_helper, "generate_revision_report", return_value=True) as mock_rev:
                        worker1 = backend.generate_revision_report_async()
                        self.assertIsNotNone(worker1)
                        self.assertIs(backend._release_doc_worker, worker1)
                        self.assertTrue(backend.isGeneratingReleaseDoc)
                        self.assertTrue(backend._is_busy)
                        self.assertIs(backend._worker, sentinel_worker)

                        dup_worker = backend.generate_tagday_report_async()
                        self.assertIsNone(dup_worker)

                        worker1.wait(5000)
                        app.processEvents()

                    self.assertEqual(mock_rev.call_count, 1)
                    self.assertFalse(backend.isGeneratingReleaseDoc)
                    self.assertIsNone(backend._release_doc_worker)
                    self.assertEqual(doc_states, [True, False])
                    self.assertTrue(backend._is_busy)
                    self.assertIs(backend._worker, sentinel_worker)
                    self.assertEqual(backend._status_message, "Backing up repositories...")
                    backend.refresh_all_data.assert_not_called()
                    self.assertTrue(any("✅" in m for m in log_messages))

                    # 2. generate_tagday_report_async runs while _is_busy == True
                    doc_states.clear()
                    log_messages.clear()
                    with patch.object(devops_helper, "generate_tagday_report", return_value=True) as mock_tagday:
                        worker2 = backend.generate_tagday_report_async()
                        self.assertIsNotNone(worker2)
                        self.assertIs(backend._release_doc_worker, worker2)
                        self.assertTrue(backend.isGeneratingReleaseDoc)

                        worker2.wait(5000)
                        app.processEvents()

                    self.assertEqual(mock_tagday.call_count, 1)
                    self.assertFalse(backend.isGeneratingReleaseDoc)
                    self.assertIsNone(backend._release_doc_worker)
                    self.assertEqual(doc_states, [True, False])
                    self.assertTrue(backend._is_busy)
                    self.assertIs(backend._worker, sentinel_worker)
                    self.assertEqual(backend._status_message, "Backing up repositories...")
                    backend.refresh_all_data.assert_not_called()
                    self.assertTrue(any("✅" in m for m in log_messages))

                    # 3. Error path resets isGeneratingReleaseDoc = False and emits logMessage without refresh_all_data
                    doc_states.clear()
                    log_messages.clear()
                    with patch.object(devops_helper, "generate_revision_report", side_effect=RuntimeError("Disk full")):
                        worker3 = backend.generate_revision_report_async()
                        self.assertIsNotNone(worker3)
                        self.assertTrue(backend.isGeneratingReleaseDoc)
                        worker3.wait(5000)
                        app.processEvents()

                    self.assertFalse(backend.isGeneratingReleaseDoc)
                    self.assertIsNone(backend._release_doc_worker)
                    self.assertEqual(doc_states, [True, False])
                    self.assertTrue(backend._is_busy)
                    self.assertIs(backend._worker, sentinel_worker)
                    self.assertEqual(backend._status_message, "Backing up repositories...")
                    backend.refresh_all_data.assert_not_called()
                    self.assertTrue(any("❌" in m and "Disk full" in m for m in log_messages))

                # 4. Verify QML tabs compile cleanly with zero QML errors
                engine = QQmlApplicationEngine()
                for rel_qml in (
                    os.path.join("gui", "qml", "views", "reports", "ReportsReleaseNotesTab.qml"),
                    os.path.join("gui", "qml", "views", "reports", "ReportsOverviewTab.qml"),
                    os.path.join("gui", "qml", "views", "reports", "ReportsTagDayExplorerTab.qml"),
                ):
                    qml_path = os.path.join(src_dir, rel_qml)
                    comp = QQmlComponent(engine, QUrl.fromLocalFile(qml_path))
                    self.assertFalse(
                        comp.isError(),
                        f"{rel_qml} errors: {[e.toString() for e in comp.errors()]}",
                    )
            finally:
                if backend is not None and hasattr(backend, "_auto_sync_timer") and backend._auto_sync_timer:
                    backend._auto_sync_timer.stop()


if __name__ == "__main__":
    unittest.main()
