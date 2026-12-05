import os
from datetime import date
from unittest.mock import MagicMock
import pytest
from PySide6.QtCore import QCoreApplication, QUrl


def _ensure_qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtGui import QGuiApplication

    app = QCoreApplication.instance()
    if app is None:
        app = QGuiApplication([])
    return app

from src.utils import propose_next_tag, parse_semver_tuple


def test_propose_next_tag_weekly_standard():
    # Test on a specific target date: 2026-09-23 (Week 39 of 2026 -> YYWW = 2639)
    target_dt = date(2026, 9, 23)
    
    # Existing tag is older week (Week 38)
    proposed = propose_next_tag("v01.02.2638", target_date=target_dt)
    assert proposed == "v01.02.2639"

    # Preserves 2-digit padding and leading v
    proposed_plain = propose_next_tag("1.2.2638", target_date=target_dt)
    assert proposed_plain == "1.2.2639"


def test_propose_next_tag_same_week_increment():
    # If a tag already exists for the current week (2639), it should increment patch to 2640
    target_dt = date(2026, 9, 23)
    proposed = propose_next_tag("v01.02.2639", target_date=target_dt)
    assert proposed == "v01.02.2640"


def test_propose_next_tag_none_or_empty():
    target_dt = date(2026, 9, 23)
    proposed = propose_next_tag(None, target_date=target_dt)
    assert proposed == "v01.00.2639"
    
    proposed_dash = propose_next_tag("-", target_date=target_dt)
    assert proposed_dash == "v01.00.2639"


def test_propose_next_tag_bumps():
    target_dt = date(2026, 9, 23)
    
    # Minor bump
    proposed_minor = propose_next_tag("v01.02.2638", target_date=target_dt, bump="minor")
    assert proposed_minor == "v01.03.2639"
    
    # Major bump
    proposed_major = propose_next_tag("v01.02.2638", target_date=target_dt, bump="major")
    assert proposed_major == "v02.00.2639"


def test_propose_next_tag_padding_options():
    target_dt = date(2026, 1, 5) # Week 02 of 2026 -> 2602
    proposed_unpadded = propose_next_tag("v1.2.2550", target_date=target_dt, pad_digits=1)
    assert proposed_unpadded == "v1.2.2602"

    proposed_padded = propose_next_tag("v1.2.2550", target_date=target_dt, pad_digits=True)
    assert proposed_padded == "v01.02.2602"


def test_create_repository_tag_handler():
    from src.azure.azure_info_handler import AzureInfoHandler
    
    mock_client = MagicMock()
    mock_db = MagicMock()
    
    # Mock client and handler
    handler = AzureInfoHandler(mock_client, mock_db)
    handler.get_repositories = MagicMock(return_value=[{"id": "repo-guid-123", "name": "MyRepo"}])
    
    # Mock resolving dev commit ID
    handler.get_branch_commit_id = MagicMock(return_value="deadbeef12345678")
    handler.create_annotated_tag = MagicMock(return_value={
        "name": "v01.02.2639",
        "objectId": "tagobject12345678",
        "taggedObject": {"objectId": "deadbeef12345678"}
    })
    handler.create_tag_ref = MagicMock(return_value={
        "value": [{"name": "refs/tags/v01.02.2639", "updateStatus": "succeeded", "success": True}]
    })
    handler.sync_single_repository = MagicMock(return_value={"info": {"id": "repo-guid-123"}})
    
    res = handler.create_repository_tag("my-project", "MyRepo", "v01.02.2639", branch_name="dev", message="Weekly Tag", cache_db=mock_db)
    assert res["success"] is True
    assert res["tag_name"] == "v01.02.2639"
    assert res["commit_id"] == "deadbeef12345678"
    handler.get_branch_commit_id.assert_called_with("my-project", "repo-guid-123", "dev")
    handler.create_annotated_tag.assert_called_once()
    # create_tag_ref is NOT called when create_annotated_tag succeeds (Azure DevOps creates ref automatically)
    handler.create_tag_ref.assert_not_called()
    handler.sync_single_repository.assert_called_once_with("my-project", "repo-guid-123", cache_db=mock_db)


def test_create_repository_tag_fallback_to_lightweight_ref():
    from src.azure.azure_info_handler import AzureInfoHandler
    
    mock_client = MagicMock()
    mock_db = MagicMock()
    
    handler = AzureInfoHandler(mock_client, mock_db)
    handler.get_repositories = MagicMock(return_value=[{"id": "repo-guid-123", "name": "MyRepo"}])
    handler.get_branch_commit_id = MagicMock(return_value="deadbeef12345678")
    # Annotated tag fails (e.g. older TFS / missing API)
    handler.create_annotated_tag = MagicMock(side_effect=RuntimeError("API not supported"))
    handler.create_tag_ref = MagicMock(return_value={
        "value": [{"name": "refs/tags/v01.02.2639", "updateStatus": "succeeded", "success": True}]
    })
    handler.sync_single_repository = MagicMock(return_value={"info": {"id": "repo-guid-123"}})
    
    res = handler.create_repository_tag("my-project", "MyRepo", "v01.02.2639", branch_name="dev", message="Weekly Tag", cache_db=mock_db)
    assert res["success"] is True
    assert res["tag_name"] == "v01.02.2639"
    handler.create_annotated_tag.assert_called_once()
    handler.create_tag_ref.assert_called_once_with("my-project", "repo-guid-123", "v01.02.2639", "deadbeef12345678")
    handler.sync_single_repository.assert_called_once_with("my-project", "repo-guid-123", cache_db=mock_db)


def test_sync_single_repository_fetches_and_persists():
    from src.azure.azure_info_handler import AzureInfoHandler

    mock_client = MagicMock()
    mock_db = MagicMock()

    handler = AzureInfoHandler(mock_client, mock_db)
    handler.get_repositories = MagicMock(return_value=[{"id": "repo-guid-123", "name": "MyRepo"}])
    handler.get_repository_refs = MagicMock(return_value=[{"name": "refs/heads/dev", "objectId": "c1"}])
    handler._process_branches = MagicMock(return_value=True)
    handler._process_tags = MagicMock(return_value=([{"name": "v01.00.2639", "commit_id": "c1"}], None, None))
    handler._process_pushes_and_prs = MagicMock(return_value=([], []))

    res = handler.sync_single_repository("my-project", "MyRepo", cache_db=mock_db)
    assert res is not None
    assert len(res["branches"]) == 1
    assert len(res["tags"]) == 1
    mock_db.save_repository.assert_called_once_with("my-project", {"id": "repo-guid-123", "name": "MyRepo"})
    mock_db.save_branches.assert_called_once()
    mock_db.save_tags.assert_called_once()


def test_backend_propose_and_branches():
    app = _ensure_qt_app()

    from src.gui.backend import DevOpsBackend
    
    backend = DevOpsBackend()
    backend._tagday_data = {
        "repos_summary": [
            {"name": "RepoA", "latest_tag": "v01.00.2630"}
        ]
    }
    
    # Propose from tag string
    tag1 = backend.propose_next_tag("v01.02.2630", "patch")
    assert tag1.startswith("v01.02.")
    
    # Propose for repo
    repo_tag = backend.propose_repo_tag("RepoA", "minor")
    assert repo_tag.startswith("v01.01.")
    
    # Default branches fallback
    branches = backend.get_repo_branches("RepoA")
    assert "dev" in branches


def test_proposed_tag_only_when_untagged_prs_exist(tmp_path):
    app = _ensure_qt_app()

    from src.gui.backend import DevOpsBackend
    from azure import AzureDevOpsCache
    import devops_helper

    devops_helper.AZURE_PROJECT_ID = "p1"
    db_path = str(tmp_path / "test_tagday.db")
    cache = AzureDevOpsCache(db_path)

    with cache._connection() as conn:
        conn.execute("INSERT OR REPLACE INTO projects (id, name) VALUES ('p1', 'p1')")
        conn.execute("INSERT OR REPLACE INTO repositories (id, name, project_id, default_branch, web_url, is_disabled) VALUES ('r1', 'RepoWithChanges', 'p1', 'main', '', 0)")
        conn.execute("INSERT OR REPLACE INTO repositories (id, name, project_id, default_branch, web_url, is_disabled) VALUES ('r2', 'RepoWithBranchesOnly', 'p1', 'main', '', 0)")

        # RepoWithChanges has latest tag v01.00.2630 and an untagged completed PR
        conn.execute("""
            INSERT OR REPLACE INTO tags (repo_id, name, commit_id, commit_date, raw_json)
            VALUES ('r1', 'v01.00.2630', 'c1', '2026-07-20 10:00:00', '{}')
        """)
        conn.execute("""
            INSERT OR REPLACE INTO pull_requests (id, repo_id, title, status, status_str, closed_date, raw_json)
            VALUES (101, 'r1', 'Untagged Feature PR', 'completed', 'COMPLETED', '2026-08-01 12:00:00', '{"lastMergeCommit": {"commitId": "m1"}}')
        """)

        # RepoWithBranchesOnly has latest tag v01.00.2630, unmerged branch, and PR closed before tag
        conn.execute("""
            INSERT OR REPLACE INTO tags (repo_id, name, commit_id, commit_date, raw_json)
            VALUES ('r2', 'v01.00.2630', 'c2', '2026-07-20 10:00:00', '{}')
        """)
        conn.execute("""
            INSERT OR REPLACE INTO pull_requests (id, repo_id, title, status, status_str, closed_date, raw_json)
            VALUES (102, 'r2', 'Old Tagged PR', 'completed', 'COMPLETED', '2026-07-15 12:00:00', '{"lastMergeCommit": {"commitId": "m2"}}')
        """)
        conn.execute("""
            INSERT OR REPLACE INTO branches (repo_id, name, commit_id, commit_date, ahead_count, behind_count)
            VALUES ('r2', 'feature/experiment', 'b1', '2026-08-02 12:00:00', 2, 0)
        """)

    backend = DevOpsBackend()
    backend._db_path = db_path
    backend.set_cache_db(cache)
    backend._load_all_data_sync()

    tagday = backend.tagDayData
    assert tagday is not None
    repos = {r["name"]: r for r in tagday.get("repos_summary", [])}

    # RepoWithChanges should propose a new release tag
    assert "RepoWithChanges" in repos
    r_changed = repos["RepoWithChanges"]
    assert r_changed["prs_count"] > 0
    assert r_changed["proposed_tag"] != ""
    assert r_changed["proposed_tag"].startswith("v01.00.")

    # RepoWithBranchesOnly has unmerged branch but NO untagged PRs -> should NOT propose a release tag
    assert "RepoWithBranchesOnly" in repos
    r_branches_only = repos["RepoWithBranchesOnly"]
    assert r_branches_only["prs_count"] == 0
    assert r_branches_only["branches_count"] > 0
    assert r_branches_only["proposed_tag"] == ""
    assert r_branches_only["proposed_minor_tag"] == ""
    assert r_branches_only["proposed_major_tag"] == ""


def test_create_tag_async_worker():
    app = _ensure_qt_app()

    from src.gui.backend import DevOpsBackend

    backend = DevOpsBackend()
    
    # Mock info_handler
    mock_handler = MagicMock()
    mock_handler.create_repository_tag.return_value = {
        "success": True,
        "tag_name": "v01.00.2639",
        "commit_id": "c123456"
    }
    backend._info_handler = mock_handler
    backend._project_id = "test-proj"
    
    emitted_tags = []
    backend.tagCreated.connect(lambda r, t, s, m: emitted_tags.append((r, t, s, m)))
    
    # Trigger create_tag_async
    worker = backend.create_tag_async("RepoA", "v01.00.2639", "dev", "Release tag")
    assert worker is not None
    worker.wait(5000)
    app.processEvents()
    
    assert len(emitted_tags) == 1
    assert emitted_tags[0][0] == "RepoA"
    assert emitted_tags[0][1] == "v01.00.2639"
    assert emitted_tags[0][2] is True


def test_create_tag_async_default_instance_no_attribute_error(monkeypatch):
    app = _ensure_qt_app()

    from src.gui.backend import DevOpsBackend
    import devops_helper

    backend = DevOpsBackend()
    assert hasattr(backend, "_info_handler")
    assert backend._info_handler is None

    mock_handler = MagicMock()
    mock_handler.create_repository_tag.return_value = {
        "success": True,
        "tag_name": "v01.00.2639",
        "commit_id": "c987654"
    }
    monkeypatch.setattr(devops_helper, "_getHandler", lambda: mock_handler)
    monkeypatch.setattr(devops_helper, "AZURE_PROJECT_ID", "p-test")

    emitted_tags = []
    backend.tagCreated.connect(lambda r, t, s, m: emitted_tags.append((r, t, s, m)))

    worker = backend.create_tag_async("DefaultRepo", "v01.00.2639", "dev", "Release tag")
    assert worker is not None
    worker.wait(5000)
    app.processEvents()

    assert len(emitted_tags) == 1
    assert emitted_tags[0][0] == "DefaultRepo"
    assert emitted_tags[0][1] == "v01.00.2639"
    assert emitted_tags[0][2] is True


def test_create_repository_tag_fast_cache_update(tmp_path):
    from src.azure.azure_info_handler import AzureInfoHandler
    from azure import AzureDevOpsCache

    db_path = str(tmp_path / "fast_tag.db")
    cache = AzureDevOpsCache(db_path)
    with cache._connection() as conn:
        conn.execute("INSERT OR REPLACE INTO projects (id, name) VALUES ('p1', 'p1')")
        conn.execute(
            "INSERT OR REPLACE INTO repositories (id, name, project_id, default_branch, web_url, is_disabled) "
            "VALUES ('repo-guid-fast', 'FastRepo', 'p1', 'dev', '', 0)"
        )

    save_single_spy = MagicMock(wraps=cache.save_single_tag)
    cache.save_single_tag = save_single_spy

    handler = AzureInfoHandler(MagicMock(), cache)
    handler.get_repositories = MagicMock(side_effect=AssertionError("get_repositories should not be called"))
    handler.get_branch_commit_id = MagicMock(return_value="cafebabe12345678")
    handler.create_annotated_tag = MagicMock(return_value={
        "name": "v01.02.2640",
        "objectId": "tagobj1234",
        "taggedObject": {"objectId": "cafebabe12345678"},
    })
    handler.sync_single_repository = MagicMock(side_effect=AssertionError("sync_single_repository should not be called"))

    res = handler.create_repository_tag(
        "p1",
        "fastrepo",
        "v01.02.2640",
        branch_name="dev",
        message="Fast tag",
        cache_db=cache,
        fast_cache_update=True,
    )

    assert res["success"] is True
    assert res["repo_id"] == "repo-guid-fast"
    assert res["repo_name"] == "FastRepo"
    assert res["tag_name"] == "v01.02.2640"
    handler.get_repositories.assert_not_called()
    handler.sync_single_repository.assert_not_called()
    handler.get_branch_commit_id.assert_called_once_with("p1", "repo-guid-fast", "dev")
    save_single_spy.assert_called_once()
    call_kwargs = save_single_spy.call_args.kwargs
    assert call_kwargs["repo_id"] == "repo-guid-fast"
    assert call_kwargs["tag_name"] == "v01.02.2640"
    assert call_kwargs["commit_id"] == "cafebabe12345678"

    with cache._connection() as conn:
        row = conn.execute(
            "SELECT name, commit_id FROM tags WHERE repo_id = 'repo-guid-fast' AND name = 'v01.02.2640'"
        ).fetchone()
        assert row is not None
        assert row["commit_id"] == "cafebabe12345678"


def test_create_tag_async_non_blocking_success_and_error(tmp_path, monkeypatch):
    app = _ensure_qt_app()

    from src.gui.backend import DevOpsBackend
    from azure import AzureDevOpsCache
    import devops_helper

    monkeypatch.setattr(devops_helper, "AZURE_PROJECT_ID", "p1")
    db_path = str(tmp_path / "async_tagday.db")
    cache = AzureDevOpsCache(db_path)
    with cache._connection() as conn:
        conn.execute("INSERT OR REPLACE INTO projects (id, name) VALUES ('p1', 'p1')")
        conn.execute(
            "INSERT OR REPLACE INTO repositories (id, name, project_id, default_branch, web_url, is_disabled) "
            "VALUES ('r-fast', 'FastRepo', 'p1', 'dev', '', 0)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO tags (repo_id, name, commit_id, commit_date, raw_json) "
            "VALUES ('r-fast', 'v01.00.2630', 'c0', '2026-07-20 10:00:00', '{}')"
        )
        conn.execute(
            "INSERT OR REPLACE INTO pull_requests (id, repo_id, title, status, status_str, closed_date, raw_json) "
            "VALUES (201, 'r-fast', 'Feature PR', 'completed', 'COMPLETED', '2026-08-01 12:00:00', '{\"lastMergeCommit\": {\"commitId\": \"m1\"}}')"
        )

    backend = DevOpsBackend()
    backend._db_path = db_path
    backend.set_cache_db(cache)
    backend._project_id = "p1"
    backend._repositories = [
        {
            "id": "r-fast",
            "name": "FastRepo",
            "latest_tag": "v01.00.2630",
            "latest_stable_tag": "v01.00.2630",
            "latest_unstable_tag": "-",
            "stable_tag": "v01.00.2630",
            "unstable_tag": "-",
        }
    ]

    # Simulate another active background task (e.g. Git Mirror backup or Sync)
    sentinel_worker = object()
    backend._is_busy = True
    backend._worker = sentinel_worker
    backend._status_message = "Backing up repositories..."

    backend.refresh_all_data = MagicMock()
    backend.load_interactive_reports = MagicMock()

    run_worker_calls = []
    orig_run_worker = backend._run_worker

    def spy_run_worker(*args, **kwargs):
        run_worker_calls.append(kwargs)
        return orig_run_worker(*args, **kwargs)

    backend._run_worker = spy_run_worker

    mock_handler = MagicMock()

    def fake_create_tag(project_id, repo_id_or_name, tag_name, branch_name="dev", message="", cache_db=None, fast_cache_update=False):
        assert fast_cache_update is True
        cache.save_single_tag(
            repo_id="r-fast",
            tag_name=tag_name,
            commit_id="deadbeef",
            commit_date="2026-09-24 10:00:00",
            committer="GUI User",
            comment=message,
        )
        return {
            "success": True,
            "repo_id": "r-fast",
            "repo_name": "FastRepo",
            "tag_name": tag_name,
            "branch_name": branch_name,
            "commit_id": "deadbeef",
        }

    mock_handler.create_repository_tag.side_effect = fake_create_tag
    backend._info_handler = mock_handler

    emitted_tags = []
    repo_changed_count = []
    tagday_changed_count = []
    tagging_states = []
    backend.tagCreated.connect(lambda r, t, s, m: emitted_tags.append((r, t, s, m)))
    backend.repositoriesChanged.connect(lambda: repo_changed_count.append(1))
    backend.tagDayDataChanged.connect(lambda: tagday_changed_count.append(1))
    backend.isTaggingChanged.connect(lambda: tagging_states.append(backend.isTagging))

    # 1. Success path while backend._is_busy == True (dedicated _tag_worker)
    assert backend.isTagging is False
    worker = backend.create_tag_async("FastRepo", "v01.02.2639", "dev", "Release tag")
    assert worker is not None
    assert backend._tag_worker is worker
    assert backend.isTagging is True
    assert backend._is_busy is True
    assert backend._worker is sentinel_worker

    # Concurrent duplicate call while _is_tagging == True must be ignored
    duplicate_worker = backend.create_tag_async("FastRepo", "v01.02.2640", "dev", "Duplicate tag")
    assert duplicate_worker is None

    worker.wait(5000)
    app.processEvents()

    assert len(run_worker_calls) == 0
    assert backend.isTagging is False
    assert backend._tag_worker is None
    assert tagging_states == [True, False]
    assert backend._is_busy is True
    assert backend._worker is sentinel_worker
    assert backend._status_message == "Backing up repositories..."
    assert len(emitted_tags) == 1
    assert emitted_tags[0][:3] == ("FastRepo", "v01.02.2639", True)
    assert backend._repositories[0]["latest_stable_tag"] == "v01.02.2639"
    assert backend._repositories[0]["latest_unstable_tag"] == "-"
    assert len(repo_changed_count) == 1
    assert len(tagday_changed_count) >= 1
    assert backend._tagday_data is not None
    all_summary = {r["name"]: r for r in backend._tagday_data.get("all_repos_summary", [])}
    assert all_summary["FastRepo"]["latest_tag"] == "v01.02.2639"
    backend.refresh_all_data.assert_not_called()
    backend.load_interactive_reports.assert_not_called()

    # 2. Success path with unstable tag (odd minor: 03)
    worker2 = backend.create_tag_async("FastRepo", "v01.03.2639", "dev", "Unstable tag")
    assert worker2 is not None
    worker2.wait(5000)
    app.processEvents()

    assert backend.isTagging is False
    assert backend._repositories[0]["latest_unstable_tag"] == "v01.03.2639"
    assert backend._repositories[0]["latest_stable_tag"] == "v01.02.2639"
    backend.refresh_all_data.assert_not_called()
    backend.load_interactive_reports.assert_not_called()

    # 3. Error path must reset isTagging and never trigger refresh_all_data or load_interactive_reports
    tagging_states.clear()
    mock_handler.create_repository_tag.side_effect = RuntimeError("Tag already exists")
    worker3 = backend.create_tag_async("FastRepo", "v01.04.2639", "dev", "Broken tag")
    assert worker3 is not None
    assert backend.isTagging is True
    worker3.wait(5000)
    app.processEvents()

    assert backend.isTagging is False
    assert backend._tag_worker is None
    assert tagging_states == [True, False]
    assert backend._is_busy is True
    assert backend._worker is sentinel_worker
    assert len(emitted_tags) == 3
    assert emitted_tags[2][0] == "FastRepo"
    assert emitted_tags[2][1] == "v01.04.2639"
    assert emitted_tags[2][2] is False
    assert "Tag already exists" in emitted_tags[2][3]
    backend.refresh_all_data.assert_not_called()
    backend.load_interactive_reports.assert_not_called()


def test_reports_tagging_modal_qml_compiles_without_is_busy():
    _ensure_qt_app()
    from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent

    base_src_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    modal_qml = os.path.join(base_src_dir, "gui", "qml", "views", "reports", "ReportsTaggingModal.qml")
    assert os.path.isfile(modal_qml)

    with open(modal_qml, "r", encoding="utf-8") as f:
        qml_source = f.read()
    assert "backend.isBusy" not in qml_source
    assert "backend.isTagging" in qml_source

    engine = QQmlApplicationEngine()
    comp = QQmlComponent(engine, QUrl.fromLocalFile(modal_qml))
    assert not comp.isError(), f"ReportsTaggingModal.qml errors: {[e.toString() for e in comp.errors()]}"





