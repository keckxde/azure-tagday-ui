# -*- coding: UTF-8 -*-
"""
QObject backend bridge connecting Python DevOps and SQLite caching services to Qt Quick / QML.
"""
import os
import sys
import json
import logging
import re
import shutil
import subprocess
import threading
import urllib.parse
from datetime import datetime, date, timedelta
from PySide6.QtCore import QObject, Signal, Slot, Property, QTimer

# Ensure scripts/py is in sys.path
py_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if py_dir not in sys.path:
    sys.path.insert(0, py_dir)

import utils
import devops_helper
from azure import AzureDevOpsCache, is_work_item_in_area_path
from gui.workers import TaskWorker

logger = logging.getLogger("gui.backend")


from gui.services.logging_service import QtLogEmitter, QtLogHandler, ConsoleOutputTee
from gui.services.settings_service import (
    USER_SETTINGS_PATH,
    get_user_settings_path,
    load_user_settings,
    save_user_settings,
    DEFAULT_TAG_CATEGORIES,
    classify_tag,
    scale_for_font_mode,
)

# Compatibility aliases
_get_user_settings_path = get_user_settings_path
_load_user_settings = load_user_settings
_save_user_settings = save_user_settings

DEFAULT_SPRINT_URL_TEMPLATE = "{base_url}/{collection}/{project}/_sprints/{view_mode}/{team}/{iteration_path}"


class DevOpsBackend(QObject):
    """
    Main backend interface for QML.
    """

    # Signals
    statsChanged = Signal()
    settingsChanged = Signal()
    repositoriesChanged = Signal()
    workItemsChanged = Signal()
    pullRequestsChanged = Signal()
    tagDayDataChanged = Signal()
    storageDataChanged = Signal()
    pipelinesDataChanged = Signal()
    pipelinesViewModeChanged = Signal()
    favoritePipelinesChanged = Signal()
    sprintReportGenerated = Signal(dict, str)  # data dict, markdown content
    workloadMatrixChanged = Signal()
    milestonesChanged = Signal()
    milestoneCategoriesChanged = Signal()
    repoCategoriesChanged = Signal()
    changeFiltersChanged = Signal()
    iterationShiftsChanged = Signal()
    tagCategoriesChanged = Signal()
    sidebarCollapsedChanged = Signal(bool)
    fontSizeModeChanged = Signal(str, float)  # mode string, scale factor
    bugHierarchyModeChanged = Signal(str)     # 'like_user_story' or 'like_task'
    sprintUrlTemplateChanged = Signal()
    autoSyncChanged = Signal()
    logRecord = Signal(str, str, str, str)  # timestamp, level, logger_name, message
    logMessage = Signal(str)                # legacy formatted string signal
    syncLogsChanged = Signal()
    busyChanged = Signal()
    statusMessageChanged = Signal()
    progressChanged = Signal()
    connectionLost = Signal(str)            # error description on repository server disconnect
    isTaggingChanged = Signal()
    isGeneratingReleaseDocChanged = Signal()
    tagCreated = Signal(str, str, bool, str) # repo_name, tag_name, success, message
    reportsDirChanged = Signal()
    teamMotivationChanged = Signal()
    teamMotivationTimeframeChanged = Signal()
    teamMotivationScoreConfigChanged = Signal()
    areaPathSettingsChanged = Signal()
    userAliasesChanged = Signal()
    userProfilesChanged = Signal()
    systemUsersChanged = Signal()
    rightSidebarWidthChanged = Signal(int)
    migrationSettingsChanged = Signal()
    submoduleAuditCompleted = Signal(dict)
    submoduleConversionCompleted = Signal(dict)
    repositoryBackupCompleted = Signal(dict)
    forgejoSyncCompleted = Signal(dict)
    worktreeScanCompleted = Signal("QVariantMap")
    isScanningWorktreesChanged = Signal()

    _MIGRATION_SETTING_DB_KEYS = {
        "backup_mode": "BACKUP_MODE",
        "backup_target_dir": "BACKUP_TARGET_DIR",
        "git_timeout_minutes": "BACKUP_GIT_TIMEOUT_MINUTES",
        "forgejo_url": "FORGEJO_URL",
        "forgejo_token": "FORGEJO_TOKEN",
        "forgejo_org": "FORGEJO_ORG",
        "forgejo_strategy": "FORGEJO_STRATEGY",
        "auto_standby_sync": "AUTO_STANDBY_SYNC",
    }

    @staticmethod
    def _scale_for_font_mode(mode):
        m = (mode or "medium").lower()
        if m == "small":
            return 0.90
        elif m == "large":
            return 1.15
        elif m in ("xlarge", "xl", "extra_large"):
            return 1.30
        return 1.0

    def __init__(self, parent=None):
        super().__init__(parent)
        self._is_busy = False
        self._is_tagging = False
        self._is_generating_release_doc = False
        self._status_message = "Ready"
        self._progress = 0
        self._worker = None
        self._tag_worker = None
        self._release_doc_worker = None
        self._is_scanning_worktrees = False
        self._worktree_scan_worker = None
        self._last_worktree_scan = {}

        # Font size & UI Scaling
        user_cfg = _load_user_settings()
        self._font_size_mode = user_cfg.get("font_size_mode", "medium")
        self._ui_scale = float(user_cfg.get("ui_scale", self._scale_for_font_mode(self._font_size_mode)))
        self._sidebar_collapsed = bool(user_cfg.get("sidebar_collapsed", False))
        self._right_sidebar_width = int(user_cfg.get("right_sidebar_width", 440))
        self._bug_hierarchy_mode = user_cfg.get("bug_behavior", "like_user_story")
        self._tfs_team_name = user_cfg.get("tfs_team_name", "")
        self._sprint_url_template = user_cfg.get("sprint_url_template", "")

        # Auto-Sync / Scheduled Synchronization settings
        self._auto_sync_enabled = bool(user_cfg.get("auto_sync_enabled", False))
        self._auto_sync_interval_minutes = int(user_cfg.get("auto_sync_interval_minutes", 5))
        if self._auto_sync_interval_minutes < 1:
            self._auto_sync_interval_minutes = 5
        self._auto_sync_scope = str(user_cfg.get("auto_sync_scope", "all"))
        if self._auto_sync_scope not in ("all", "work_items", "pull_requests", "pipelines"):
            self._auto_sync_scope = "all"
        self._seconds_until_next_sync = self._auto_sync_interval_minutes * 60

        # Build Pipelines View Mode & Favorites
        self._pipelines_view_mode = str(user_cfg.get("pipelines_view_mode", "cards") or "cards").lower()
        if self._pipelines_view_mode not in ("cards", "list"):
            self._pipelines_view_mode = "cards"
        raw_fav_pipes = user_cfg.get("favorite_pipelines", [])
        if isinstance(raw_fav_pipes, list):
            self._favorite_pipelines = [str(x).strip() for x in raw_fav_pipes if str(x).strip()]
        else:
            self._favorite_pipelines = []

        self._auto_sync_timer = QTimer(self)
        self._auto_sync_timer.setInterval(1000)
        self._auto_sync_timer.timeout.connect(self._on_auto_sync_timer_tick)
        self._auto_sync_timer.start()

        # Sync Logs storage & logger bridge
        self._sync_logs = []
        self._info_count = 0
        self._warning_count = 0
        self._error_count = 0

        self._log_emitter = QtLogEmitter()
        self._log_emitter.recordReady.connect(self._on_incoming_log_record)

        root_logger = logging.getLogger()
        for h in list(root_logger.handlers):
            if isinstance(h, QtLogHandler):
                try:
                    root_logger.removeHandler(h)
                except Exception:
                    pass

        self._qt_log_handler = QtLogHandler(self._log_emitter)
        self._qt_log_handler.setFormatter(logging.Formatter("%(message)s"))
        if root_logger.level == logging.NOTSET or root_logger.level > logging.INFO:
            root_logger.setLevel(logging.INFO)
        root_logger.addHandler(self._qt_log_handler)

        # Intercept stdout to also capture prints into sync log
        self._stdout_tee = ConsoleOutputTee(sys.stdout, self._on_stdout_line)
        sys.stdout = self._stdout_tee

        # Stats dict
        self._stats = {
            "repos_count": 0,
            "pending_repos_count": 0,
            "latest_stable_tag": "-",
            "latest_stable_repo": "",
            "latest_stable_date": "",
            "latest_unstable_tag": "-",
            "latest_unstable_repo": "",
            "latest_unstable_date": "",
            "work_items_count": 0,
            "active_work_items_count": 0,
            "closed_work_items_count": 0,
            "deleted_work_items_count": 0,
            "prs_count": 0,
            "prs_open_count": 0,
            "prs_completed_count": 0,
            "prs_abandoned_count": 0,
            "pipelines_count": 0,
            "pipelines_healthy_count": 0,
            "pipelines_failed_count": 0,
            "pipelines_unstable_count": 0,
            "pipelines_problem_count": 0,
            "pipelines_health_pct": 100,
            "pipelines_weather_icon": "☀️",
            "last_synced": "Never",
            "project_name": devops_helper.AZURE_PROJECT_ID or "N/A",
            "db_path": "",
        }

        self._repositories = []
        self._work_items = []
        self._pull_requests = []
        self._pr_repositories = []
        self._is_pr_titles_patched = False
        self._tagday_data = {}
        self._storage_data = {}
        self._pipelines_data = {}
        self._last_week_activity = {}
        self._current_week_planned = {}
        self._team_motivation_data = {}
        self._team_motivation_timeframe = "current_week"
        self._team_motivation_custom_sprint = ""
        import team_motivation
        self._team_motivation_score_config = user_cfg.get("team_motivation_score_config")
        if not self._team_motivation_score_config or not isinstance(self._team_motivation_score_config, dict):
            self._team_motivation_score_config = team_motivation.get_default_score_config()
        self._custom_deadline_field = _load_user_settings().get("custom_deadline_field", "") or utils.get_configured_deadline_field()
        reports_by_proj = user_cfg.get("reports_dir_by_project") if isinstance(user_cfg.get("reports_dir_by_project"), dict) else {}
        self._reports_dir = (
            os.path.normpath(str(user_cfg.get("reports_dir", "")).strip())
            if (not reports_by_proj and str(user_cfg.get("reports_dir", "") or "").strip())
            else ""
        )
        if self._reports_dir:
            devops_helper.BASE_FOLDER = self._reports_dir
        self._info_handler = None
        self._project_id = devops_helper.AZURE_PROJECT_ID or ""

        # Area Path settings & Work item filtering
        self._area_path_filter_enabled = False
        self._default_area_path = ""
        self._area_path_rules = []
        self._all_discovered_area_paths = []
        self._work_items_filtered_by_area_path_count = 0
        self._work_items_total_before_area_filter = 0

        # Work items metadata caches (pre-computed in Python for instant UI loading)
        self._cached_types = None
        self._cached_states = None
        self._cached_assignees = None
        self._cached_iterations = None
        self._cached_l1 = None
        self._cached_l2 = None
        self._cached_area_paths = None
        self._cached_tags = None
        self._cached_target_tags = None
        self._cached_tag_counts = None
        self._cached_overdue_count = 0
        self._cached_tagged_count = 0
        self._cached_unique_tags_count = 0

        # DB-backed property caches (prevents repeated SQLite roundtrips on QML binding evaluation)
        self._cached_iteration_shifts = None
        self._cached_shift_impact_metrics = None
        self._cached_milestones = None
        self._cached_coming_milestones = None
        self._cached_milestone_categories = None
        self._cached_repo_cat_config = None
        self._cached_repo_categories = None
        self._cached_repo_prefix_rules = None
        self._cached_repo_cat_overrides = None
        self._cached_change_filter_patterns = None
        self._suppress_cache_invalidation = False

        self.iterationShiftsChanged.connect(self._on_iteration_shifts_signal)
        self.milestonesChanged.connect(self._on_milestones_signal)
        self.milestoneCategoriesChanged.connect(self._on_milestone_categories_signal)
        self.repoCategoriesChanged.connect(self._on_repo_categories_signal)
        self.changeFiltersChanged.connect(self._on_change_filters_signal)

        # Initialize cache handler only — heavy data load happens in startup_load_async()
        self._init_cache()

    def _on_iteration_shifts_signal(self):
        if not self._suppress_cache_invalidation:
            self._cached_iteration_shifts = None
            self._cached_shift_impact_metrics = None

    def _on_milestones_signal(self):
        if not self._suppress_cache_invalidation:
            self._cached_milestones = None
            self._cached_coming_milestones = None

    def _on_milestone_categories_signal(self):
        if not self._suppress_cache_invalidation:
            self._cached_milestone_categories = None
            self._cached_milestones = None
            self._cached_coming_milestones = None

    def _on_repo_categories_signal(self):
        if not self._suppress_cache_invalidation:
            self._cached_repo_cat_config = None
            self._cached_repo_categories = None
            self._cached_repo_prefix_rules = None
            self._cached_repo_cat_overrides = None

    def _on_change_filters_signal(self):
        if not self._suppress_cache_invalidation:
            self._cached_change_filter_patterns = None

    def _invalidate_all_db_property_caches(self):
        self._cached_iteration_shifts = None
        self._cached_shift_impact_metrics = None
        self._cached_milestones = None
        self._cached_coming_milestones = None
        self._cached_milestone_categories = None
        self._cached_repo_cat_config = None
        self._cached_repo_categories = None
        self._cached_repo_prefix_rules = None
        self._cached_repo_cat_overrides = None
        self._cached_change_filter_patterns = None

    def _prune_missing_database_references(self, cfg=None, persist=True) -> dict:
        """
        Removes references to non-existent SQLite database files from `db_path`,
        `recent_databases`, and `recent_projects` in user settings.
        """
        if cfg is None:
            cfg = _load_user_settings()
        if not isinstance(cfg, dict):
            return {}

        changed = False

        raw_recent_dbs = cfg.get("recent_databases")
        if isinstance(raw_recent_dbs, list):
            valid_recent_dbs = [
                p for p in raw_recent_dbs
                if isinstance(p, str) and p.strip() and os.path.isfile(p.strip())
            ]
            if len(valid_recent_dbs) != len(raw_recent_dbs):
                cfg["recent_databases"] = valid_recent_dbs
                changed = True

        raw_recent_projs = cfg.get("recent_projects")
        if isinstance(raw_recent_projs, list):
            valid_recent_projs = [
                p for p in raw_recent_projs
                if isinstance(p, dict)
                and p.get("db_path")
                and isinstance(p.get("db_path"), str)
                and os.path.isfile(p["db_path"].strip())
            ]
            if len(valid_recent_projs) != len(raw_recent_projs):
                cfg["recent_projects"] = valid_recent_projs
                changed = True

        custom_db = cfg.get("db_path")
        if custom_db and isinstance(custom_db, str) and custom_db.strip() != ":memory:":
            if not os.path.isfile(custom_db.strip()):
                valid_dbs = cfg.get("recent_databases") if isinstance(cfg.get("recent_databases"), list) else []
                if valid_dbs:
                    cfg["db_path"] = valid_dbs[0]
                else:
                    cfg.pop("db_path", None)
                changed = True

        if changed and persist:
            _save_user_settings(cfg)

        return cfg

    def _get_db_directory(self) -> str:
        """
        Returns the directory of the original / currently configured SQLite database file.
        Never uses the Markdown reports output directory (BASE_FOLDER / reports_dir).
        """
        if getattr(self, "_db_path", None) and str(self._db_path).strip() and self._db_path != ":memory:":
            abs_cur = os.path.abspath(str(self._db_path).strip())
            if os.path.isfile(abs_cur) or not getattr(self, "_is_ephemeral_init_cache", False):
                d = os.path.dirname(abs_cur)
                if d and os.path.isdir(d):
                    return d
        try:
            cfg = self._prune_missing_database_references()
            if isinstance(cfg, dict):
                cfg_db = cfg.get("db_path")
                if cfg_db and str(cfg_db).strip() and cfg_db != ":memory:":
                    abs_cfg = os.path.abspath(str(cfg_db).strip())
                    if os.path.isfile(abs_cfg):
                        d = os.path.dirname(abs_cfg)
                        if d:
                            return d
        except Exception:
            pass
        env_db = os.getenv("AZURE_DB_PATH", "").strip()
        if env_db and env_db != ":memory:" and os.path.isfile(env_db):
            d = os.path.dirname(os.path.abspath(env_db))
            if d:
                return d
        return os.getcwd()

    def _ensure_file_cache_db(self):
        """Materializes the on-disk SQLite cache in _db_path if still using an ephemeral startup cache."""
        if getattr(self, "_is_ephemeral_init_cache", False) and self._db_path and self._db_path != ":memory:":
            parent_dir = os.path.dirname(os.path.abspath(self._db_path))
            if parent_dir and not os.path.exists(parent_dir):
                os.makedirs(parent_dir, exist_ok=True)
            self._cache_db = AzureDevOpsCache(self._db_path)
            self._is_ephemeral_init_cache = False

    def _init_cache(self):
        try:
            self._is_ephemeral_init_cache = False
            cfg = self._prune_missing_database_references()
            if cfg.get("custom_deadline_field"):
                self._custom_deadline_field = cfg["custom_deadline_field"]
            cfg_reports_by_proj = cfg.get("reports_dir_by_project") if isinstance(cfg.get("reports_dir_by_project"), dict) else {}
            if not cfg_reports_by_proj and cfg.get("reports_dir"):
                self._reports_dir = os.path.normpath(str(cfg["reports_dir"]).strip())
                devops_helper.BASE_FOLDER = self._reports_dir
            custom_db = cfg.get("db_path")
            if custom_db and os.path.exists(custom_db):
                self._db_path = os.path.abspath(custom_db)
                self._cache_db = AzureDevOpsCache(self._db_path)
                self._stats["db_path"] = self._db_path
                if cfg.get("project_id"):
                    devops_helper.AZURE_PROJECT_ID = cfg["project_id"]
                    self._stats["project_name"] = cfg["project_id"]
                if cfg.get("tfs_url"):
                    devops_helper.AZURE_BASE_URL = cfg["tfs_url"]
                if cfg.get("collection"):
                    devops_helper.AZURE_COLLECTION = cfg["collection"]
                if cfg.get("pat"):
                    devops_helper.AZURE_PERSONAL_ACCESS_TOKEN = cfg["pat"]
            else:
                project_id = (
                    cfg.get("project_id")
                    or cfg.get("project_name")
                    or devops_helper.AZURE_PROJECT_ID
                    or os.getenv("AZURE_PROJECT_ID", "default")
                    or "default"
                )
                if custom_db and str(custom_db).strip() and custom_db != ":memory:":
                    abs_default_db = os.path.abspath(str(custom_db).strip())
                else:
                    db_dir = self._get_db_directory()
                    abs_default_db = os.path.abspath(os.path.join(db_dir, f"tfs_cache_{project_id}.db"))
                self._db_path = abs_default_db
                self._stats["db_path"] = abs_default_db
                if os.path.exists(abs_default_db):
                    self._cache_db = AzureDevOpsCache(abs_default_db)
                else:
                    # Do not create stray empty .db files on disk until an actual sync or project creation runs
                    self._cache_db = AzureDevOpsCache(":memory:")
                    self._is_ephemeral_init_cache = True

            # Load project configuration stored inside the SQLite database if available
            if self._cache_db:
                self._load_project_config_from_db(self._cache_db)

        except Exception as e:
            logger.error(f"Error initializing SQLite cache: {e}")
            self._db_path = ""
            self._cache_db = None

    def set_cache_db(self, cache_db):
        """Sets the cache database instance (used for dependency injection and testing)."""
        self._cache_db = cache_db
        self._is_ephemeral_init_cache = False
        if cache_db and getattr(cache_db, "db_path", None) and cache_db.db_path != ":memory:":
            self._db_path = os.path.abspath(cache_db.db_path)
            if isinstance(getattr(self, "_stats", None), dict):
                self._stats["db_path"] = self._db_path
        self._invalidate_all_db_property_caches()
        if cache_db:
            self._load_project_config_from_db(cache_db)

    def _load_all_data_sync(self):
        """Synchronously computes and loads all cache data on the current thread."""
        if self._cache_db:
            data = self._compute_all_cache_data()
            self._apply_computed_cache_data(data)

    def _resolve_project_reports_dir(self, db_cfg=None) -> str:
        """
        Resolves the target reports directory with per-project isolation:
        1. Active project SQLite DB `project_config` (`REPORTS_DIR`, `reports_dir`, `BASE_FOLDER`, `base_folder`)
        2. `user_settings["reports_dir_by_project"][proj_key]`
        3. Legacy global `user_settings["reports_dir"]` ONLY when `reports_dir_by_project` is absent/empty
        4. Empty string `""` (meaning default `utils.get_reports_dir()`).
        """
        cfg_map = db_cfg if isinstance(db_cfg, dict) else None
        if cfg_map is None and getattr(self, "_cache_db", None) is not None:
            try:
                cfg_map = self._cache_db.get_all_config() or {}
            except Exception:
                cfg_map = {}
        cfg_map = cfg_map or {}

        if "REPORTS_DIR" in cfg_map:
            return str(cfg_map["REPORTS_DIR"] or "").strip()
        if "reports_dir" in cfg_map:
            return str(cfg_map["reports_dir"] or "").strip()
        if cfg_map.get("BASE_FOLDER") or cfg_map.get("base_folder"):
            return str(cfg_map.get("BASE_FOLDER") or cfg_map.get("base_folder") or "").strip()

        user_cfg = _load_user_settings() or {}
        reports_by_proj = (
            user_cfg.get("reports_dir_by_project")
            if isinstance(user_cfg.get("reports_dir_by_project"), dict)
            else {}
        )
        proj_key = self._get_migration_project_key()
        if proj_key and proj_key in reports_by_proj and reports_by_proj[proj_key] is not None:
            return str(reports_by_proj[proj_key] or "").strip()

        if not reports_by_proj:
            return str(user_cfg.get("reports_dir") or "").strip()

        return ""

    def _load_project_config_from_db(self, cache_db):
        """Loads and applies configuration keys stored in the database's project_config table."""
        if not cache_db:
            return
        try:
            db_cfg = cache_db.get_all_config()
            if not db_cfg:
                # Fallback to check projects or repositories table for project name if no config table yet
                with cache_db._connection() as conn:
                    p_row = conn.execute("SELECT name FROM projects ORDER BY last_synced_at DESC LIMIT 1").fetchone()
                    if p_row and p_row["name"]:
                        devops_helper.AZURE_PROJECT_ID = p_row["name"]
                        self._project_id = p_row["name"]
                        self._selected_project = ""
                        self._stats["project_name"] = p_row["name"]
                    else:
                        r_row = conn.execute(
                            "SELECT project_id FROM repositories WHERE project_id IS NOT NULL AND project_id != '' LIMIT 1"
                        ).fetchone()
                        if r_row and r_row["project_id"]:
                            devops_helper.AZURE_PROJECT_ID = r_row["project_id"]
                            self._project_id = r_row["project_id"]
                            self._selected_project = ""
                            self._stats["project_name"] = r_row["project_id"]

                devops_helper.TAGDAY_FILE_MD = os.getenv("TAGDAY_FILE_MD") or "TAGDAY.md"
                devops_helper.REVISION_FILE_MD = os.getenv("REVISION_FILE_MD") or "REVISION.md"
                devops_helper.BUILD_ARTIFACTS_MD = os.getenv("BUILD_ARTIFACTS_MD") or "BUILD_ARTIFACTS.md"
                devops_helper.BUILD_ARTIFACTS_CSV = os.getenv("BUILD_ARTIFACTS_CSV") or "BUILD_ARTIFACTS.csv"
                resolved_reports_dir = self._resolve_project_reports_dir(db_cfg={})
                self._reports_dir = os.path.normpath(resolved_reports_dir) if resolved_reports_dir else ""
                devops_helper.BASE_FOLDER = self._reports_dir if self._reports_dir else utils.get_reports_dir()
                return

            if db_cfg.get("AZURE_BASE_URL"):
                devops_helper.AZURE_BASE_URL = db_cfg["AZURE_BASE_URL"]
            if db_cfg.get("AZURE_COLLECTION"):
                devops_helper.AZURE_COLLECTION = db_cfg["AZURE_COLLECTION"]
            if db_cfg.get("AZURE_PROJECT_ID") or db_cfg.get("PROJECT_NAME"):
                p_name = db_cfg.get("PROJECT_NAME") or db_cfg.get("AZURE_PROJECT_ID")
                devops_helper.AZURE_PROJECT_ID = p_name
                self._project_id = p_name
                self._selected_project = ""
                self._stats["project_name"] = p_name
            if db_cfg.get("AZURE_PERSONAL_ACCESS_TOKEN"):
                devops_helper.AZURE_PERSONAL_ACCESS_TOKEN = db_cfg["AZURE_PERSONAL_ACCESS_TOKEN"]
            if db_cfg.get("WORK_ITEM_DEADLINE_FIELD") or db_cfg.get("custom_deadline_field"):
                self._custom_deadline_field = db_cfg.get("WORK_ITEM_DEADLINE_FIELD") or db_cfg.get("custom_deadline_field")
            if db_cfg.get("bug_behavior"):
                self._bug_hierarchy_mode = db_cfg["bug_behavior"]
            if db_cfg.get("AZURE_TEAM") or db_cfg.get("tfs_team_name"):
                self._tfs_team_name = db_cfg.get("AZURE_TEAM") or db_cfg.get("tfs_team_name")
            if db_cfg.get("SPRINT_URL_TEMPLATE") or db_cfg.get("sprint_url_template"):
                self._sprint_url_template = db_cfg.get("SPRINT_URL_TEMPLATE") or db_cfg.get("sprint_url_template")
            if "AUTO_SYNC_ENABLED" in db_cfg:
                self._auto_sync_enabled = str(db_cfg["AUTO_SYNC_ENABLED"]).lower() in ("true", "1", "yes")
            if "AUTO_SYNC_INTERVAL_MINUTES" in db_cfg:
                try:
                    self._auto_sync_interval_minutes = max(1, int(db_cfg["AUTO_SYNC_INTERVAL_MINUTES"]))
                except Exception:
                    pass
            if "AUTO_SYNC_SCOPE" in db_cfg:
                scope_val = str(db_cfg["AUTO_SYNC_SCOPE"] or "all").lower()
                self._auto_sync_scope = scope_val if scope_val in ("all", "work_items", "pull_requests", "pipelines") else "all"
            if "PIPELINES_VIEW_MODE" in db_cfg:
                pv_mode = str(db_cfg["PIPELINES_VIEW_MODE"] or "cards").lower()
                if pv_mode in ("cards", "list"):
                    self._pipelines_view_mode = pv_mode
            if "FAVORITE_PIPELINES" in db_cfg:
                try:
                    raw_fp = db_cfg["FAVORITE_PIPELINES"]
                    parsed_fp = json.loads(raw_fp) if isinstance(raw_fp, str) else raw_fp
                    if isinstance(parsed_fp, list):
                        self._favorite_pipelines = [str(x).strip() for x in parsed_fp if str(x).strip()]
                except Exception:
                    pass
            if "IGNORE_REPOS" in db_cfg:
                devops_helper.IGNORE_REPOS = db_cfg["IGNORE_REPOS"]
            if "FILTER_REPOS" in db_cfg:
                devops_helper.FILTER_REPOS = db_cfg["FILTER_REPOS"]
            devops_helper.TAGDAY_FILE_MD = (db_cfg.get("TAGDAY_FILE_MD") or "").strip() or os.getenv("TAGDAY_FILE_MD") or "TAGDAY.md"
            devops_helper.REVISION_FILE_MD = (db_cfg.get("REVISION_FILE_MD") or "").strip() or os.getenv("REVISION_FILE_MD") or "REVISION.md"
            devops_helper.BUILD_ARTIFACTS_MD = (db_cfg.get("BUILD_ARTIFACTS_MD") or "").strip() or os.getenv("BUILD_ARTIFACTS_MD") or "BUILD_ARTIFACTS.md"
            devops_helper.BUILD_ARTIFACTS_CSV = (db_cfg.get("BUILD_ARTIFACTS_CSV") or "").strip() or os.getenv("BUILD_ARTIFACTS_CSV") or "BUILD_ARTIFACTS.csv"
            resolved_reports_dir = self._resolve_project_reports_dir(db_cfg=db_cfg or {})
            self._reports_dir = os.path.normpath(resolved_reports_dir) if resolved_reports_dir else ""
            devops_helper.BASE_FOLDER = self._reports_dir if self._reports_dir else utils.get_reports_dir()
            if "RECENT_DELAY" in db_cfg:
                try:
                    devops_helper.RECENT_DELAY = int(db_cfg["RECENT_DELAY"])
                except Exception:
                    pass
            if "FILTER_VERSION_TAGS_FORMAT" in db_cfg:
                devops_helper.FILTER_VERSION_TAGS_FORMAT = str(db_cfg["FILTER_VERSION_TAGS_FORMAT"]).lower() == "true"
            if "MOTIVATION_SCORE_CONFIG" in db_cfg:
                try:
                    sc_db = json.loads(db_cfg["MOTIVATION_SCORE_CONFIG"]) if isinstance(db_cfg["MOTIVATION_SCORE_CONFIG"], str) else db_cfg["MOTIVATION_SCORE_CONFIG"]
                    if isinstance(sc_db, dict):
                        self._team_motivation_score_config = sc_db
                        self.teamMotivationScoreConfigChanged.emit()
                except Exception:
                    pass
            
            # Load Area Path settings
            try:
                area_cfg = cache_db.get_area_path_settings()
                self._area_path_filter_enabled = bool(area_cfg.get("enabled") if "enabled" in area_cfg else area_cfg.get("filter_enabled", False))
                self._default_area_path = area_cfg.get("default_area", "")
                self._area_path_rules = area_cfg.get("rules", [])
                self._all_discovered_area_paths = area_cfg.get("all_areas", [])
                self.areaPathSettingsChanged.emit()
            except Exception as ap_err:
                logger.debug("Could not load area path settings in _load_project_config_from_db: %s", ap_err)

            self.changeFiltersChanged.emit()
        except Exception as e:
            logger.warning(f"Error reading project config from database: {e}")
        finally:
            if hasattr(self, "reportsDirChanged"):
                try:
                    self.reportsDirChanged.emit()
                except Exception:
                    pass
            if hasattr(self, "migrationSettingsChanged"):
                try:
                    self.migrationSettingsChanged.emit()
                except Exception:
                    pass

    @Property(str, notify=settingsChanged)
    def dbPath(self):
        return self._db_path or ""

    @Property(str, notify=settingsChanged)
    def projectName(self):
        return self._stats.get("project_name") or devops_helper.AZURE_PROJECT_ID or "N/A"

    def _get_selected_project(self) -> str:
        """Returns the active project ID/name (alias for projectName without 'N/A' placeholder)."""
        p = (
            getattr(self, "_selected_project", "")
            or getattr(devops_helper, "AZURE_PROJECT_ID", "")
            or getattr(self, "_project_id", "")
            or self._stats.get("project_name", "")
        )
        return "" if p in ("N/A", None) else str(p).strip()

    def _set_selected_project(self, value: str) -> None:
        val = "" if value in ("N/A", None) else str(value).strip()
        self._selected_project = val
        self._project_id = val
        if val:
            devops_helper.AZURE_PROJECT_ID = val
            if isinstance(getattr(self, "_stats", None), dict):
                self._stats["project_name"] = val

    selectedProject = Property(str, _get_selected_project, _set_selected_project, notify=settingsChanged)

    @Property(dict, notify=statsChanged)
    def appVersionInfo(self):
        """Returns comprehensive version and Git tag / describe metadata."""
        import version
        return version.get_version_info()

    @Property(str, notify=statsChanged)
    def appVersion(self):
        """Returns the user-facing application display version string."""
        import version
        return version.get_version_info().get("display_version", "v0.01.2637")

    @Property(bool, notify=statsChanged)
    def isExactTagVersion(self):
        """Returns True if the current application build/run is on an exact Git release tag."""
        import version
        return bool(version.get_version_info().get("is_exact_tag", False))

    @Property(str, notify=statsChanged)
    def lastSynced(self):
        return self._stats.get("last_synced", "Never")

    @Property(str, notify=settingsChanged)
    def tfsUrl(self):
        return devops_helper.AZURE_BASE_URL or ""

    @Property(str, notify=settingsChanged)
    def tfsCollection(self):
        return devops_helper.AZURE_COLLECTION or "DefaultCollection"

    @Property(str, notify=settingsChanged)
    def tfsTeamName(self):
        """Returns the configured TFS / Azure DevOps team name used for sprint URLs."""
        return self._tfs_team_name or ""

    @Property(str, notify=settingsChanged)
    def defaultTfsTeam(self):
        """Returns the default TFS / Azure DevOps team name based on the active project ('{Project} Team')."""
        proj = (
            getattr(devops_helper, "AZURE_PROJECT_ID", "")
            or self._stats.get("project_name", "")
            or getattr(devops_helper, "DEFAULT_PROJECT", "")
            or "Project"
        ).strip()
        return f"{proj} Team"

    @Property(str, notify=settingsChanged)
    def effectiveTfsTeam(self):
        """Returns the effective team name: configured team if assigned, otherwise the default team."""
        return self._tfs_team_name or self.defaultTfsTeam

    @Slot(str)
    def setTfsTeamName(self, team_name):
        """Persists the TFS team name used to build sprint taskboard URLs."""
        val = (team_name or "").strip()
        if self._tfs_team_name != val:
            self._tfs_team_name = val
            cfg = _load_user_settings()
            cfg["tfs_team_name"] = val
            _save_user_settings(cfg)
            if self._cache_db:
                try:
                    self._cache_db.set_config("AZURE_TEAM", val)
                except Exception:
                    pass
            self.settingsChanged.emit()

    @Property(str, notify=sprintUrlTemplateChanged)
    def sprintUrlTemplate(self):
        """Returns the configured TFS / Azure DevOps sprint URL syntax template."""
        return self._sprint_url_template or ""

    @Property(str, constant=True)
    def defaultSprintUrlTemplate(self):
        """Returns the default sprint URL template."""
        return DEFAULT_SPRINT_URL_TEMPLATE

    @Slot(str)
    def setSprintUrlTemplate(self, template_str):
        """Persists the custom sprint URL template."""
        val = (template_str or "").strip()
        if self._sprint_url_template != val:
            self._sprint_url_template = val
            cfg = _load_user_settings()
            cfg["sprint_url_template"] = val
            _save_user_settings(cfg)
            if self._cache_db:
                try:
                    self._cache_db.set_config("SPRINT_URL_TEMPLATE", val)
                except Exception:
                    pass
            self.sprintUrlTemplateChanged.emit()
            self.settingsChanged.emit()

    # ==========================================
    # Area Path Settings & Work Item Filter
    # ==========================================
    @Property(bool, notify=areaPathSettingsChanged)
    def areaPathFilterEnabled(self):
        """Returns True if work items are automatically filtered by project Area Path settings."""
        return self._area_path_filter_enabled

    @Property(str, notify=areaPathSettingsChanged)
    def defaultAreaPath(self):
        """Returns the default project or team Area Path."""
        return self._default_area_path or ""

    @Slot(str, result=bool)
    def setDefaultAreaPath(self, path):
        """Sets or updates the default Area Path."""
        self._default_area_path = (path or "").strip().replace("/", "\\")
        if self._cache_db:
            try:
                self._cache_db.set_area_path_settings(default_area=self._default_area_path)
            except Exception as e:
                logger.error("Error setting default area path: %s", e)
        self.areaPathSettingsChanged.emit()
        self.refresh_all_data()
        return True

    @Slot(result=bool)
    def deleteDefaultAreaPath(self):
        """Deletes/clears the default Area Path, allowing filtering solely on configured sub-areas."""
        old_def = self._default_area_path
        self._default_area_path = ""
        # Also remove the default area rule from rules list if present
        if old_def:
            clean_def = old_def.strip().replace("/", "\\").lower()
            self._area_path_rules = [
                r for r in self._area_path_rules
                if str(r.get("path") or r.get("value") or "").strip().replace("/", "\\").lower() != clean_def
            ]
        if self._cache_db:
            try:
                self._cache_db.set_area_path_settings(
                    default_area="",
                    rules=self._area_path_rules
                )
            except Exception as e:
                logger.error("Error deleting default area path: %s", e)
        self.areaPathSettingsChanged.emit()
        self.refresh_all_data()
        self.logMessage.emit("🗑️ Deleted Default Area Path. Filter now applies strictly to configured Sub-Areas.")
        return True

    @Slot(result=bool)
    def delete_default_area_path(self):
        """Alias for deleteDefaultAreaPath."""
        return self.deleteDefaultAreaPath()

    @Slot(result=bool)
    def clear_default_area_path(self):
        """Alias for deleteDefaultAreaPath."""
        return self.deleteDefaultAreaPath()

    @Property('QVariantList', notify=areaPathSettingsChanged)
    def areaPathRules(self):
        """Returns the list of active Area Path rules: [{'path': str, 'include_children': bool}]."""
        return self._area_path_rules

    @Property('QVariantList', notify=areaPathSettingsChanged)
    def allDiscoveredAreaPaths(self):
        """Returns all discovered Area Paths in the project."""
        return self._all_discovered_area_paths

    @Property(int, notify=statsChanged)
    def workItemsFilteredByAreaPathCount(self):
        """Returns count of work items excluded because they were outside active Area Path rules."""
        return self._work_items_filtered_by_area_path_count

    @Property(int, notify=statsChanged)
    def workItemsTotalBeforeAreaFilterCount(self):
        """Returns total count of work items before Area Path filter was applied."""
        return self._work_items_total_before_area_filter

    @Slot(bool)
    def setAreaPathFilterEnabled(self, enabled):
        """Toggles the Area Path filter on or off."""
        self._area_path_filter_enabled = bool(enabled)
        if self._cache_db:
            try:
                self._cache_db.set_area_path_settings(enabled=self._area_path_filter_enabled)
            except Exception as e:
                logger.error("Error updating area_path_filter_enabled in DB: %s", e)
        self.areaPathSettingsChanged.emit()
        self.refresh_all_data()

    @Slot(str, bool, result=bool)
    def addAreaPathRule(self, path, include_children=True):
        """Adds or updates an Area Path rule."""
        clean_path = (path or "").strip().replace("/", "\\")
        if not clean_path:
            return False
        for r in self._area_path_rules:
            if str(r.get("path") or r.get("value") or "").strip().lower() == clean_path.lower():
                r["include_children"] = bool(include_children)
                r["includeChildren"] = bool(include_children)
                r["path"] = clean_path
                r["value"] = clean_path
                if self._cache_db:
                    self._cache_db.set_area_path_settings(rules=self._area_path_rules)
                self.areaPathSettingsChanged.emit()
                self.refresh_all_data()
                return True
        self._area_path_rules.append({
            "path": clean_path,
            "value": clean_path,
            "include_children": bool(include_children),
            "includeChildren": bool(include_children)
        })
        if self._cache_db:
            try:
                self._cache_db.set_area_path_settings(rules=self._area_path_rules)
            except Exception as e:
                logger.error("Error saving area path rules: %s", e)
        self.areaPathSettingsChanged.emit()
        self.refresh_all_data()
        return True

    @Slot(int, result=bool)
    @Slot(str, result=bool)
    def removeAreaPathRule(self, index_or_path):
        """Removes an Area Path rule by index or path string."""
        if isinstance(index_or_path, int):
            if 0 <= index_or_path < len(self._area_path_rules):
                self._area_path_rules.pop(index_or_path)
                if self._cache_db:
                    try:
                        self._cache_db.set_area_path_settings(rules=self._area_path_rules)
                    except Exception as e:
                        logger.error("Error saving area path rules after remove: %s", e)
                self.areaPathSettingsChanged.emit()
                self.refresh_all_data()
                return True
            return False
        else:
            clean = str(index_or_path or "").strip().replace("/", "\\").lower()
            orig_len = len(self._area_path_rules)
            self._area_path_rules = [
                r for r in self._area_path_rules
                if str(r.get("path") or r.get("value") or (r if isinstance(r, str) else "")).strip().replace("/", "\\").lower() != clean
            ]
            if len(self._area_path_rules) != orig_len:
                if self._cache_db:
                    try:
                        self._cache_db.set_area_path_settings(rules=self._area_path_rules)
                    except Exception as e:
                        logger.error("Error saving area path rules after remove: %s", e)
                self.areaPathSettingsChanged.emit()
                self.refresh_all_data()
                return True
            return False

    @Slot(str, bool, result=bool)
    def saveAreaPathRules(self, rules_json, enabled=True):
        """Saves full Area Path filter rules from JSON string."""
        try:
            parsed = json.loads(rules_json) if isinstance(rules_json, str) else rules_json
            norm_rules = []
            if isinstance(parsed, list):
                for r in parsed:
                    if isinstance(r, dict):
                        val = str(r.get("path") or r.get("value") or "").strip().replace("/", "\\")
                        if val:
                            norm_rules.append({
                                "path": val,
                                "value": val,
                                "include_children": bool(r.get("include_children") if "include_children" in r else r.get("includeChildren", True)),
                                "includeChildren": bool(r.get("include_children") if "include_children" in r else r.get("includeChildren", True))
                            })
                    elif isinstance(r, str) and r.strip():
                        val = r.strip().replace("/", "\\")
                        norm_rules.append({
                            "path": val,
                            "value": val,
                            "include_children": True,
                            "includeChildren": True
                        })
            self._area_path_rules = norm_rules
            self._area_path_filter_enabled = bool(enabled)
            if self._cache_db:
                self._cache_db.set_area_path_settings(
                    enabled=self._area_path_filter_enabled,
                    rules=self._area_path_rules
                )
            self.areaPathSettingsChanged.emit()
            self.refresh_all_data()
            return True
        except Exception as e:
            logger.error("Error saving area path rules: %s", e)
            return False

    @Slot(result='QVariantMap')
    def fetch_area_paths_from_tfs(self):
        """Queries TFS/Azure DevOps live for project area path settings and classification nodes."""
        try:
            proj = getattr(devops_helper, "AZURE_PROJECT_ID", "") or self.projectName
            if not proj or proj == "N/A":
                self.logMessage.emit("⚠️ Cannot fetch Area Paths: No active project configured.")
                return {"success": False, "error": "No project configured"}

            url = devops_helper.AZURE_BASE_URL or ""
            pat = devops_helper.AZURE_PERSONAL_ACCESS_TOKEN or ""
            if not url or not pat:
                self.logMessage.emit("⚠️ Cannot fetch Area Paths: Missing TFS URL or Token.")
                return {"success": False, "error": "Missing TFS URL or Token"}

            from azure.azure_info_handler import AzureInfoHandler
            handler = AzureInfoHandler(url, pat)
            team = self._tfs_team_name
            self.logMessage.emit(f"🌿 Fetching Area Path settings from TFS for project '{proj}'...")
            area_settings = handler.get_project_area_path_settings(project_id=proj, team_name=team)
            if area_settings:
                had_perm_err = bool(area_settings.get("had_permission_error", False))
                disc = area_settings.get("all_areas", [])
                rules = area_settings.get("rules", [])

                # If we retrieved new areas or had no prior rules, adopt the retrieved settings
                if rules and (len(rules) > 1 or rules[0].get("path") != proj or not self._area_path_rules):
                    self._default_area_path = area_settings.get("default_area", "")
                    self._area_path_rules = rules
                    self._all_discovered_area_paths = disc
                elif disc and len(disc) > 1:
                    self._all_discovered_area_paths = disc

                if self._cache_db:
                    self._cache_db.set_area_path_settings(
                        enabled=self._area_path_filter_enabled,
                        default_area=self._default_area_path,
                        rules=self._area_path_rules,
                        all_areas=self._all_discovered_area_paths
                    )
                self.areaPathSettingsChanged.emit()
                self.refresh_all_data()

                if had_perm_err:
                    perm_msg = "ℹ️ Note: PAT lacks full permissions for project classification nodes / teamsettings (HTTP 401/403). Fallback Area Path was set; you can configure custom Area Path rules manually below."
                    self.logMessage.emit(perm_msg)
                    return {
                        "success": True,
                        "is_permission_warning": True,
                        "message": perm_msg,
                        "default_area": self._default_area_path,
                        "rules_count": len(self._area_path_rules)
                    }

                msg = f"✓ Discovered {len(self._all_discovered_area_paths)} Area Path(s) with {len(self._area_path_rules)} active rule(s)."
                self.logMessage.emit(msg)
                return {"success": True, "message": msg, "default_area": self._default_area_path, "rules_count": len(self._area_path_rules)}
            else:
                return {"success": False, "error": "No Area Path settings returned"}
        except Exception as e:
            err_str = str(e)
            is_unauth = "401" in err_str or "403" in err_str or "authentication" in err_str.lower() or "unauthorized" in err_str.lower() or "forbidden" in err_str.lower() or "permission" in err_str.lower()
            logger.warning("Error fetching Area Paths from TFS: %s", e)
            if is_unauth:
                friendly_msg = (
                    "Your Personal Access Token (PAT) lacks permissions to read project team settings or classification nodes (HTTP 401/403). "
                    "You can still define and manage your Area Path filter rules manually below, or upgrade your PAT with 'Project and Team (Read)' permissions."
                )
                self.logMessage.emit(f"⚠️ {friendly_msg}")
                return {"success": False, "is_permission_error": True, "error": friendly_msg}
            self.logMessage.emit(f"⚠️ Error fetching Area Paths: {e}")
            return {"success": False, "error": str(e)}

    @Slot(result=bool)
    def reset_area_path_settings(self):
        """Resets Area Path filter settings to project root defaults."""
        proj = self.projectName if self.projectName != "N/A" else "Project"
        self._default_area_path = proj
        self._area_path_rules = [{"path": proj, "value": proj, "include_children": True, "includeChildren": True}]
        self._area_path_filter_enabled = False
        if self._cache_db:
            self._cache_db.set_area_path_settings(
                enabled=False,
                default_area=proj,
                rules=self._area_path_rules
            )
        self.areaPathSettingsChanged.emit()
        self.refresh_all_data()
        return True

    @Slot(str, result=bool)
    def delete_area_path_rule(self, area_path):
        """Deletes a specific Area Path rule by its path string."""
        try:
            target = (area_path or "").strip().replace("/", "\\").lower()
            if not target:
                return False
            initial_count = len(self._area_path_rules)
            self._area_path_rules = [
                r for r in self._area_path_rules
                if str(r.get("path") or r.get("value") or "").strip().replace("/", "\\").lower() != target
            ]
            if len(self._area_path_rules) != initial_count:
                if self._cache_db:
                    self._cache_db.set_area_path_settings(
                        enabled=self._area_path_filter_enabled,
                        rules=self._area_path_rules
                    )
                self.areaPathSettingsChanged.emit()
                self.refresh_all_data()
                self.logMessage.emit(f"🗑️ Deleted Area Path filter rule: {area_path}")
                return True
            return False
        except Exception as e:
            logger.error("Error deleting area path rule: %s", e)
            return False

    @Slot(result=bool)
    def clear_area_path_rules(self):
        """Clears all configured Area Path filter rules."""
        try:
            self._area_path_rules = []
            if self._cache_db:
                self._cache_db.set_area_path_settings(
                    enabled=self._area_path_filter_enabled,
                    rules=[]
                )
            self.areaPathSettingsChanged.emit()
            self.refresh_all_data()
            self.logMessage.emit("🗑️ Cleared all Area Path filter rules.")
            return True
        except Exception as e:
            logger.error("Error clearing area path rules: %s", e)
            return False

    @Slot(str, result='QVariantMap')
    def test_area_path_match(self, test_path):
        """Tests if a sample Area Path string matches the active Area Path filter rules."""
        clean = (test_path or "").strip().replace("/", "\\")
        if not clean:
            return {"matched": False, "rule": "", "matching_rule": None}
        matched = is_work_item_in_area_path(clean, self._area_path_rules)
        matching_rule = ""
        matching_rule_obj = None
        if matched and self._area_path_rules:
            for r in self._area_path_rules:
                rp = str(r.get("path") or r.get("value") or (r if isinstance(r, str) else "")).strip().replace("/", "\\")
                inc = bool(r.get("include_children") if "include_children" in r else r.get("includeChildren", True)) if isinstance(r, dict) else True
                if clean.lower() == rp.lower():
                    matching_rule = f"{rp} (exact match)"
                    matching_rule_obj = r if isinstance(r, dict) else {"path": rp, "value": rp, "include_children": inc, "includeChildren": inc}
                    break
                elif inc and clean.lower().startswith(rp.lower() + "\\"):
                    matching_rule = f"{rp} (sub-area match)"
                    matching_rule_obj = r if isinstance(r, dict) else {"path": rp, "value": rp, "include_children": inc, "includeChildren": inc}
                    break
        return {"matched": matched, "rule": matching_rule, "matching_rule": matching_rule_obj}

    @Property(str, notify=settingsChanged)
    def tfsPat(self):
        return devops_helper.AZURE_PERSONAL_ACCESS_TOKEN or ""

    @Property(str, notify=settingsChanged)
    def tfsToken(self) -> str:
        """Alias for tfsPat returning the active Personal Access Token."""
        return devops_helper.AZURE_PERSONAL_ACCESS_TOKEN or ""

    @Property(str, notify=settingsChanged)
    def customDeadlineField(self):
        return self._custom_deadline_field or ""

    @Slot(str)
    def setCustomDeadlineField(self, field_name):
        val = (field_name or "").strip()
        if self._custom_deadline_field != val:
            self._custom_deadline_field = val
            cfg = _load_user_settings()
            cfg["custom_deadline_field"] = val
            _save_user_settings(cfg)
            self.settingsChanged.emit()
            self.refresh_all_data()

    @Property(str, notify=fontSizeModeChanged)
    def fontSizeMode(self):
        return self._font_size_mode or "medium"

    @Property(float, notify=fontSizeModeChanged)
    def uiScale(self):
        return self._ui_scale or 1.0

    @Slot(str)
    def setFontSizeMode(self, mode):
        mode_str = (mode or "medium").lower()
        if mode_str not in ("small", "medium", "large", "xlarge"):
            mode_str = "medium"
        self._font_size_mode = mode_str
        self._ui_scale = self._scale_for_font_mode(mode_str)

        cfg = _load_user_settings()
        cfg["font_size_mode"] = self._font_size_mode
        cfg["ui_scale"] = self._ui_scale
        _save_user_settings(cfg)

        self.fontSizeModeChanged.emit(self._font_size_mode, self._ui_scale)
        self.settingsChanged.emit()

    @Property(bool, notify=sidebarCollapsedChanged)
    def sidebarCollapsed(self):
        return self._sidebar_collapsed

    @Slot(bool)
    def setSidebarCollapsed(self, collapsed):
        val = bool(collapsed)
        if self._sidebar_collapsed != val:
            self._sidebar_collapsed = val
            cfg = _load_user_settings()
            cfg["sidebar_collapsed"] = self._sidebar_collapsed
            _save_user_settings(cfg)
            self.sidebarCollapsedChanged.emit(self._sidebar_collapsed)

    @Slot()
    def toggleSidebar(self):
        self.setSidebarCollapsed(not self._sidebar_collapsed)

    @Property(int, notify=rightSidebarWidthChanged)
    def rightSidebarWidth(self):
        return self._right_sidebar_width

    @Slot(int)
    def setRightSidebarWidth(self, width):
        try:
            val = max(280, min(1400, int(width)))
        except (ValueError, TypeError):
            val = 440
        if self._right_sidebar_width != val:
            self._right_sidebar_width = val
            cfg = _load_user_settings()
            cfg["right_sidebar_width"] = self._right_sidebar_width
            _save_user_settings(cfg)
            if self._cache_db:
                try:
                    self._cache_db.set_config("RIGHT_SIDEBAR_WIDTH", str(self._right_sidebar_width))
                except Exception:
                    pass
            self.rightSidebarWidthChanged.emit(self._right_sidebar_width)

    @Property(bool, notify=autoSyncChanged)
    def autoSyncEnabled(self):
        return self._auto_sync_enabled

    @Slot(bool)
    def setAutoSyncEnabled(self, enabled):
        self._auto_sync_enabled = bool(enabled)
        self._seconds_until_next_sync = self._auto_sync_interval_minutes * 60
        cfg = _load_user_settings()
        cfg["auto_sync_enabled"] = self._auto_sync_enabled
        _save_user_settings(cfg)
        if self._cache_db:
            try:
                self._cache_db.set_config("AUTO_SYNC_ENABLED", str(self._auto_sync_enabled))
            except Exception:
                pass
        self.autoSyncChanged.emit()
        self.settingsChanged.emit()

    @Property(int, notify=autoSyncChanged)
    def autoSyncIntervalMinutes(self):
        return self._auto_sync_interval_minutes

    @Slot(int)
    def setAutoSyncInterval(self, minutes):
        val = max(1, int(minutes)) if minutes > 0 else 5
        self._auto_sync_interval_minutes = val
        self._seconds_until_next_sync = self._auto_sync_interval_minutes * 60
        cfg = _load_user_settings()
        cfg["auto_sync_interval_minutes"] = self._auto_sync_interval_minutes
        _save_user_settings(cfg)
        if self._cache_db:
            try:
                self._cache_db.set_config("AUTO_SYNC_INTERVAL_MINUTES", str(self._auto_sync_interval_minutes))
            except Exception:
                pass
        self.autoSyncChanged.emit()
        self.settingsChanged.emit()

    @Property(str, notify=autoSyncChanged)
    def autoSyncScope(self):
        return self._auto_sync_scope or "all"

    @Slot(str)
    def setAutoSyncScope(self, scope):
        val = (scope or "all").lower()
        if val not in ("all", "work_items", "pull_requests", "pipelines"):
            val = "all"
        self._auto_sync_scope = val
        cfg = _load_user_settings()
        cfg["auto_sync_scope"] = self._auto_sync_scope
        _save_user_settings(cfg)
        if self._cache_db:
            try:
                self._cache_db.set_config("AUTO_SYNC_SCOPE", self._auto_sync_scope)
            except Exception:
                pass
        self.autoSyncChanged.emit()
        self.settingsChanged.emit()

    @Property(int, notify=autoSyncChanged)
    def nextAutoSyncSeconds(self):
        return max(0, self._seconds_until_next_sync)

    @Property(str, notify=autoSyncChanged)
    def nextAutoSyncText(self):
        if not self._auto_sync_enabled:
            return "Off"
        if self._is_busy:
            return "Syncing"
        mm = self._seconds_until_next_sync // 60
        ss = self._seconds_until_next_sync % 60
        return f"{mm:02d}:{ss:02d}"

    @Property(str, notify=autoSyncChanged)
    def autoSyncStatusText(self):
        if not self._auto_sync_enabled:
            return "Auto-sync: Off"
        if self._is_busy:
            return "Syncing in progress..."
        mm = self._seconds_until_next_sync // 60
        ss = self._seconds_until_next_sync % 60
        if mm > 0:
            return f"Auto-sync in {mm}m {ss:02d}s (every {self._auto_sync_interval_minutes}m)"
        return f"Auto-sync in {ss}s (every {self._auto_sync_interval_minutes}m)"

    @Slot()
    def triggerAutoSyncNow(self):
        """Immediately triggers synchronization and resets the auto-sync timer."""
        self.reset_auto_sync_timer()
        if self._auto_sync_scope == "work_items":
            self.sync_work_items_async()
        elif self._auto_sync_scope == "pull_requests":
            self.sync_pull_requests_async()
        elif self._auto_sync_scope == "pipelines":
            self.sync_pipelines_async()
        else:
            self.sync_all_async()

    def reset_auto_sync_timer(self):
        """Resets the countdown timer to the full interval duration."""
        self._seconds_until_next_sync = self._auto_sync_interval_minutes * 60
        self.autoSyncChanged.emit()

    def _on_auto_sync_timer_tick(self):
        """Periodic 1s tick for auto-sync countdown and scheduled execution."""
        if not self._auto_sync_enabled or self._auto_sync_interval_minutes <= 0:
            return

        # If currently busy with a sync or task, don't tick countdown past 0; defer
        if self._is_busy:
            if self._seconds_until_next_sync <= 0:
                self._seconds_until_next_sync = 30
            self.autoSyncChanged.emit()
            return

        self._seconds_until_next_sync -= 1

        if self._seconds_until_next_sync <= 0:
            logger.info(
                f"[Auto-Sync] Interval reached ({self._auto_sync_interval_minutes}m). "
                f"Starting scheduled synchronization (scope: {self._auto_sync_scope})..."
            )
            self._seconds_until_next_sync = self._auto_sync_interval_minutes * 60
            self.autoSyncChanged.emit()
            if self._auto_sync_scope == "work_items":
                self.sync_work_items_async()
            elif self._auto_sync_scope == "pull_requests":
                self.sync_pull_requests_async()
            elif self._auto_sync_scope == "pipelines":
                self.sync_pipelines_async()
            else:
                self.sync_all_async()
        else:
            self.autoSyncChanged.emit()

    @Property(str, notify=bugHierarchyModeChanged)
    def bugHierarchyMode(self):
        return self._bug_hierarchy_mode or "like_user_story"

    @Slot(str)
    def setBugHierarchyMode(self, mode):
        mode_str = (mode or "like_user_story").lower()
        if mode_str not in ("like_user_story", "like_task"):
            mode_str = "like_user_story"
        self._bug_hierarchy_mode = mode_str
        cfg = _load_user_settings()
        cfg["bug_behavior"] = self._bug_hierarchy_mode
        _save_user_settings(cfg)
        self.bugHierarchyModeChanged.emit(self._bug_hierarchy_mode)
        self.workloadMatrixChanged.emit()
        self.settingsChanged.emit()

    @Property(list, notify=settingsChanged)
    def availableDatabases(self):
        return self.get_available_databases()

    @Property(list, notify=settingsChanged)
    def recentDatabases(self):
        cfg = self._prune_missing_database_references()
        return cfg.get("recent_databases", [])

    @Property(list, notify=settingsChanged)
    def recentProjects(self):
        cfg = self._prune_missing_database_references()
        return cfg.get("recent_projects", [])

    # Properties
    @Property(bool, notify=busyChanged)
    def isBusy(self):
        return self._is_busy

    @Property(bool, notify=isTaggingChanged)
    def isTagging(self) -> bool:
        return bool(getattr(self, "_is_tagging", False))

    @Property(bool, notify=isGeneratingReleaseDocChanged)
    def isGeneratingReleaseDoc(self) -> bool:
        return bool(getattr(self, "_is_generating_release_doc", False))

    @Property(str, notify=statusMessageChanged)
    def statusMessage(self):
        return self._status_message

    @Property(int, notify=progressChanged)
    def progress(self):
        return self._progress

    @Property(dict, notify=statsChanged)
    def stats(self):
        return self._stats

    @Property(dict, notify=statsChanged)
    def lastWeekActivity(self):
        return self._last_week_activity

    @Property(dict, notify=statsChanged)
    def currentWeekPlanned(self):
        return self._current_week_planned

    @Property(dict, notify=teamMotivationChanged)
    def teamMotivationData(self):
        return self._team_motivation_data

    @Property(str, notify=teamMotivationTimeframeChanged)
    def teamMotivationTimeframe(self):
        return self._team_motivation_timeframe

    @Property(str, notify=teamMotivationTimeframeChanged)
    def teamMotivationCustomSprint(self):
        return self._team_motivation_custom_sprint

    @Property(dict, notify=teamMotivationScoreConfigChanged)
    def teamMotivationScoreConfig(self):
        return self._team_motivation_score_config or {}

    @Property(dict, notify=teamMotivationScoreConfigChanged)
    def teamMotivationScorePresets(self):
        import team_motivation
        return team_motivation.get_score_presets()

    @Property(list, notify=repositoriesChanged)
    def repositories(self):
        return self._repositories

    @Property(int, notify=workItemsChanged)
    def overdueWorkItemsCount(self):
        """Returns the pre-computed count of non-deleted overdue work items."""
        if self._cached_overdue_count is None:
            self._invalidate_work_items_cache()
        return self._cached_overdue_count or 0

    @Property(int, notify=workItemsChanged)
    def taggedWorkItemsCount(self):
        """Returns the pre-computed count of non-deleted tagged work items."""
        if self._cached_tagged_count is None:
            self._invalidate_work_items_cache()
        return self._cached_tagged_count or 0

    @Property(int, notify=workItemsChanged)
    def uniqueWorkItemTagsCount(self):
        """Returns the pre-computed count of unique tags across work items."""
        if self._cached_unique_tags_count is None:
            self._invalidate_work_items_cache()
        return self._cached_unique_tags_count or 0

    @Property(list, notify=workItemsChanged)
    def workItems(self):
        return self._work_items

    @Property(list, notify=workItemsChanged)
    def workItemTypes(self):
        """Returns the sorted unique list of work item types currently in cache."""
        if self._cached_types is None:
            self._invalidate_work_items_cache()
        return self._cached_types or []

    @Property(list, notify=workItemsChanged)
    def workItemStates(self):
        """Returns the sorted unique list of work item states currently in cache."""
        if self._cached_states is None:
            self._invalidate_work_items_cache()
        return self._cached_states or []

    @Property(list, notify=workItemsChanged)
    def workItemAssignees(self):
        """Returns the sorted unique list of assignees currently in cache."""
        if self._cached_assignees is None:
            self._invalidate_work_items_cache()
        return self._cached_assignees or []

    @Property(list, notify=workItemsChanged)
    def workItemIterations(self):
        """Returns the sorted unique list of planned iteration names currently in cache."""
        if self._cached_iterations is None:
            self._invalidate_work_items_cache()
        return self._cached_iterations or []

    @Property(list, notify=workItemsChanged)
    def workItemLevel1List(self):
        """Returns the sorted unique list of Level 1 (Epic / Sub-System) display names, with [<NR>] <Name> complying items first."""
        if self._cached_l1 is None:
            self._invalidate_work_items_cache()
        return self._cached_l1 or []

    @Property(list, notify=workItemsChanged)
    def workItemLevel2List(self):
        """Returns the sorted unique list of Level 2 (Feature / Major Component) display names, with [<NR>] <Name> complying items first."""
        if self._cached_l2 is None:
            self._invalidate_work_items_cache()
        return self._cached_l2 or []

    @Property(list, notify=workItemsChanged)
    def workItemAreaPaths(self):
        """Returns the sorted unique list of Area Paths currently present on work items in cache."""
        if self._cached_area_paths is None:
            self._invalidate_work_items_cache()
        return self._cached_area_paths or []

    @Property(list, notify=workItemsChanged)
    def workItemTags(self):
        """Returns the sorted unique list of all tags currently present on work items in cache."""
        if self._cached_tags is None:
            self._invalidate_work_items_cache()
        return self._cached_tags or []

    @Property(list, notify=workItemsChanged)
    def workItemTargetTags(self):
        """Returns the sorted unique list of Target:<Name> milestone tags present on work items."""
        if self._cached_target_tags is None:
            self._invalidate_work_items_cache()
        return self._cached_target_tags or []

    @Property(dict, notify=workItemsChanged)
    def workItemTagCounts(self):
        """Returns a dict mapping tag name -> count of work items having that tag."""
        if self._cached_tag_counts is None:
            self._invalidate_work_items_cache()
        return self._cached_tag_counts or {}

    def _invalidate_work_items_cache(self):
        """Pre-computes and caches all unique filter lists, search indices, and count summaries in a single fast pass."""
        types_seen = set()
        states_seen = set()
        assignees_seen = set()
        iterations_seen = set()
        l1_seen = set()
        l2_seen = set()
        area_seen = set()
        tags_seen = set()
        target_tags_seen = set()
        tag_counts = {}
        overdue_count = 0
        tagged_count = 0

        for wi in self._work_items:
            is_del = bool(wi.get("deleted"))

            # Types
            t = wi.get("type") or ""
            if t:
                types_seen.add(t)

            # States
            s = wi.get("state") or ""
            if s and s != "Deleted":
                states_seen.add(s)

            # Assignees
            a = wi.get("assigned_to") or ""
            if a and a != "Unassigned":
                assignees_seen.add(a)

            # Iterations
            if wi.get("is_iteration_planned") and wi.get("iteration_name"):
                iterations_seen.add(wi.get("iteration_name"))

            # Level 1 / Level 2
            l1 = wi.get("level1_display") or ""
            if l1 and l1 != "Ungrouped Sub-System":
                l1_seen.add(l1)
            l2 = wi.get("level2_display") or ""
            if l2 and l2 != "Ungrouped Component":
                l2_seen.add(l2)

            # Area Paths
            ap = (wi.get("area_path") or "").strip()
            if ap:
                area_seen.add(ap)

            # Tags
            t_list = wi.get("tag_list") or []
            if not is_del and (t_list or (wi.get("tags") and str(wi.get("tags")).strip())):
                tagged_count += 1

            for tag in t_list:
                if tag:
                    tags_seen.add(tag)
                    tag_counts[tag] = tag_counts.get(tag, 0) + 1

            for tt in wi.get("target_tags") or []:
                if tt:
                    target_tags_seen.add(tt)

            # Overdue
            if not is_del and wi.get("urgency_status") == "overdue":
                overdue_count += 1

            # Pre-compute _search_text on each item if missing or empty
            if "_search_text" not in wi:
                tokens = [
                    str(wi.get("id") or ""),
                    wi.get("title") or "",
                    wi.get("assigned_to") or "",
                    wi.get("type") or "",
                    wi.get("state") or "",
                    wi.get("iteration_name") or "",
                    wi.get("iteration_path") or "",
                    wi.get("level1_display") or "",
                    wi.get("level2_display") or "",
                    wi.get("prio_tag") or "",
                    wi.get("tags") or "",
                    wi.get("milestone_name") or "",
                    wi.get("effective_milestone_name") or "",
                    wi.get("milestone_category") or "",
                    wi.get("area_path") or "",
                ]
                wi["_search_text"] = " ".join(t.lower() for t in tokens if t)

        for r in getattr(self, "_area_path_rules", []):
            p = str(r.get("path") or r.get("value") or "").strip()
            if p:
                area_seen.add(p)

        preferred_order = ["Active", "In Progress", "In Planning", "Proposed", "New", "Resolved", "Closed", "Done"]
        ordered_states = [s for s in preferred_order if s in states_seen] + sorted([s for s in states_seen if s not in preferred_order])

        def sort_pbs_key(s):
            tag, name, sk = utils.parse_pbs_tag(str(s).strip())
            if tag:
                return (0, sk, name.lower())
            return (1, (0,), str(s).lower())

        self._cached_types = sorted(types_seen)
        self._cached_states = ordered_states
        self._cached_assignees = sorted(assignees_seen)
        self._cached_iterations = sorted(iterations_seen)
        self._cached_l1 = sorted(l1_seen, key=sort_pbs_key)
        self._cached_l2 = sorted(l2_seen, key=sort_pbs_key)
        self._cached_area_paths = sorted(area_seen, key=lambda s: s.lower())
        self._cached_tags = sorted(tags_seen, key=lambda s: s.lower())
        self._cached_target_tags = sorted(target_tags_seen, key=lambda s: s.lower())
        self._cached_tag_counts = tag_counts
        self._cached_overdue_count = overdue_count
        self._cached_tagged_count = tagged_count
        self._cached_unique_tags_count = len(tags_seen)

    @Slot(result=list)
    def get_work_item_tags_summary(self):
        """Returns structured list of unique tags with item counts and Target milestone indicator."""
        counts = self.workItemTagCounts
        results = []
        for tag, count in counts.items():
            is_target = tag.lower().startswith("target:")
            results.append({
                "tag": tag,
                "count": count,
                "is_target": is_target,
                "target_short_name": tag.split(":", 1)[1].strip() if is_target else ""
            })
        return sorted(results, key=lambda x: (-x["count"], x["tag"].lower()))

    # ------------------------------------------------------------------
    # Tag-category configuration
    # ------------------------------------------------------------------

    @Property(list, notify=tagCategoriesChanged)
    def tagCategories(self):
        """
        Returns the ordered list of tag-category mapping rules.

        Each item is a dict ``{"pattern": str, "category": str}``.
        Rules are evaluated in order; the first match wins.
        Falls back to :data:`DEFAULT_TAG_CATEGORIES` when nothing is configured.
        """
        cfg = _load_user_settings()
        cats = cfg.get("tag_categories")
        if cats and isinstance(cats, list):
            return cats
        return list(DEFAULT_TAG_CATEGORIES)

    @Slot(str)
    def save_tag_categories(self, categories_json):
        """
        Persists a JSON-encoded list of ``{"pattern", "category"}`` dicts to
        ``user_settings.yaml`` and notifies QML.

        Args:
            categories_json (str): JSON string of the list.
        """
        try:
            cats = json.loads(categories_json)
            if not isinstance(cats, list):
                logger.warning("save_tag_categories: expected a JSON list, got %s", type(cats))
                return
            # Sanitise entries
            cleaned = [
                {"pattern": str(e.get("pattern", "")).strip(),
                 "category": str(e.get("category", "")).strip()}
                for e in cats
                if isinstance(e, dict) and e.get("pattern", "").strip()
            ]
            cfg = _load_user_settings()
            cfg["tag_categories"] = cleaned
            _save_user_settings(cfg)
            self.tagCategoriesChanged.emit()
            self.workItemsChanged.emit()   # refresh tag-by-category derived data
            logger.info("Tag categories saved (%d rules)", len(cleaned))
        except Exception as e:
            logger.error("save_tag_categories failed: %s", e)

    @Slot(result=str)
    def get_tags_by_category(self):
        """
        Returns a JSON string mapping category name → sorted list of tags
        for all tags currently present in work items.

        Used by QML to populate the two-step Category → Tag filter.
        The special category ``"All"`` contains every tag.

        Returns:
            str: JSON-encoded ``{category: [tag, ...], ...}``.
        """
        cats = self.tagCategories
        result = {}
        for tag in self.workItemTags:
            cat = classify_tag(tag, cats)
            result.setdefault(cat, []).append(tag)
        # Sort each bucket
        for key in result:
            result[key] = sorted(result[key], key=lambda s: s.lower())
        return json.dumps(result, ensure_ascii=False)

    @Slot(result=list)
    def get_tag_category_names(self):
        """
        Returns a sorted list of category names that currently have at least
        one matching tag in the work item cache.

        Returns:
            list: Sorted list of category name strings.
        """
        try:
            raw = json.loads(self.get_tags_by_category())
            return sorted(raw.keys())
        except Exception:
            return []

    @Property(list, notify=milestonesChanged)
    def workItemMilestones(self):
        """Returns the sorted list of unique milestone names from configured milestones and work items."""
        seen = set()
        try:
            if self._cache_db:
                for m in self._cache_db.get_milestones():
                    name = (m.get("name") or "").strip()
                    if name:
                        seen.add(name)
        except Exception:
            pass
        for wi in self._work_items:
            m_name = (wi.get("milestone_name") or wi.get("effective_milestone_name") or "").strip()
            if m_name:
                seen.add(m_name)
            for tt in wi.get("target_tags") or []:
                if tt:
                    seen.add(tt)
        return sorted(seen)

    @Property(list, notify=workItemsChanged)
    def availableSprintList(self):
        """Returns the chronologically sorted list of all week-YYWW sprint names in cache and advance prepared iterations."""
        seen = set()
        for wi in self._work_items:
            s_name = wi.get("sprint_week_name")
            if s_name and "week-" in s_name.lower():
                seen.add(s_name)
            else:
                y, w, b_name = utils.parse_sprint_week(wi.get("iteration_name") or wi.get("iteration_path") or "")
                if b_name:
                    seen.add(b_name)
        if self._cache_db:
            try:
                cached_iters = self._cache_db.get_cached_iterations(project=self.selectedProject)
                for ci in cached_iters:
                    cname = ci.get("iteration_name")
                    if cname:
                        seen.add(cname)
            except Exception:
                pass
        def sort_key(s):
            y, w, _ = utils.parse_sprint_week(s)
            return (y or 0, w or 0)
        return sorted(seen, key=sort_key, reverse=True)

    @Property(str, constant=True)
    def currentSprintName(self):
        """Returns the current ISO week sprint name in week-YYWW format (e.g. week-2640)."""
        today = date.today()
        cur_y, cur_w, _ = today.isocalendar()
        return f"week-{str(cur_y)[-2:]}{cur_w:02d}"

    def _get_default_sprint_name(self, sprint_name=""):
        clean = (sprint_name or "").strip()
        if clean and clean.lower() != "latest":
            return clean
        curr = self.currentSprintName
        if self.availableSprintList:
            if curr in self.availableSprintList:
                return curr
            return self.availableSprintList[0]
        return curr

    @Property(list, notify=pullRequestsChanged)
    def pullRequests(self):
        return self._pull_requests

    @Property(list, notify=pullRequestsChanged)
    def prRepositories(self):
        return self._pr_repositories

    @Property(bool, notify=pullRequestsChanged)
    def isPrTitlesPatched(self):
        return self._is_pr_titles_patched

    @Slot(result=int)
    def patch_pr_titles(self):
        """
        On user request (e.g. from PR View), patches PR titles by enforcing
        [<TYPE>_<NR>] prefixes from referenced work items.
        Returns the number of patched PR titles.
        """
        if not self._cache_db:
            return 0
        patched_count = 0
        for pr in self._pull_requests:
            orig = pr.get("title") or ""
            patched = devops_helper.patch_pr_title_for_release_notes(pr, cache_db=self._cache_db)
            if patched != orig:
                pr["title"] = patched
                patched_count += 1
        self._is_pr_titles_patched = True
        logger.info(f"PR Title Patcher: Patched {patched_count} pull request titles on request.")
        self.pullRequestsChanged.emit()
        return patched_count

    @Property(dict, notify=tagDayDataChanged)
    def tagDayData(self):
        return self._tagday_data

    @Property(list, notify=tagDayDataChanged)
    def unmergedBranches(self):
        """Returns all unmerged branches across all repositories with repository metadata."""
        all_branches = []
        if self._tagday_data and self._tagday_data.get("repos_summary"):
            for repo in self._tagday_data.get("repos_summary", []):
                for b in repo.get("unmerged_branches", []):
                    all_branches.append(dict(b))
        elif self._repositories:
            for repo in self._repositories:
                for b in repo.get("unmerged_branches", []):
                    all_branches.append(dict(b))
        return all_branches

    @Property(dict, notify=storageDataChanged)
    def storageData(self):
        return self._storage_data

    @Property(dict, notify=pipelinesDataChanged)
    def pipelinesData(self):
        return self._pipelines_data

    @Property(str, notify=pipelinesViewModeChanged)
    def pipelinesViewMode(self):
        mode = getattr(self, "_pipelines_view_mode", "cards") or "cards"
        return mode if mode in ("cards", "list") else "cards"

    @Slot(str)
    def setPipelinesViewMode(self, mode):
        val = str(mode or "cards").strip().lower()
        if val not in ("cards", "list"):
            val = "cards"
        self._pipelines_view_mode = val
        cfg = _load_user_settings()
        cfg["pipelines_view_mode"] = self._pipelines_view_mode
        _save_user_settings(cfg)
        if getattr(self, "_cache_db", None):
            try:
                self._cache_db.set_config("PIPELINES_VIEW_MODE", self._pipelines_view_mode)
            except Exception:
                pass
        self.pipelinesViewModeChanged.emit()
        self.settingsChanged.emit()

    @Slot(str)
    def set_pipelines_view_mode(self, mode):
        self.setPipelinesViewMode(mode)

    @Property(list, notify=favoritePipelinesChanged)
    def favoritePipelines(self):
        return list(getattr(self, "_favorite_pipelines", []))

    def _apply_favorite_pipelines_in_memory(self):
        """Updates is_favorite flags and re-sorts self._pipelines_data in place so favorites always appear first."""
        pipes_data = getattr(self, "_pipelines_data", None)
        if not isinstance(pipes_data, dict) or not isinstance(pipes_data.get("pipelines"), list):
            return
        import generate_pipelines_report
        fav_list = getattr(self, "_favorite_pipelines", []) or []
        fav_set = generate_pipelines_report._normalize_favorites_set(fav_list)
        status_sort_priority = {
            "failed": 0,
            "unstable": 1,
            "running": 2,
            "success": 3,
            "aborted": 4,
            "not_built": 5,
        }
        for p in pipes_data["pipelines"]:
            if isinstance(p, dict):
                p["is_favorite"] = generate_pipelines_report.is_pipeline_favorite(
                    p.get("pipeline_id"), p.get("name"), fav_set
                )
        pipes_data["pipelines"].sort(
            key=lambda p: (
                0 if p.get("is_favorite") else 1,
                status_sort_priority.get(p.get("status_key"), 9),
                0 if p.get("has_problem") else 1,
                p.get("weather_score", 100),
                str(p.get("name") or "").lower(),
            )
        )
        pipes_data["problem_pipelines"] = [p for p in pipes_data["pipelines"] if p.get("has_problem")]
        if isinstance(pipes_data.get("summary"), dict):
            pipes_data["summary"]["favorite_count"] = sum(
                1 for p in pipes_data["pipelines"] if p.get("is_favorite")
            )

    def _persist_favorite_pipelines(self):
        favs = list(getattr(self, "_favorite_pipelines", []))
        cfg = _load_user_settings()
        cfg["favorite_pipelines"] = favs
        _save_user_settings(cfg)
        if getattr(self, "_cache_db", None):
            try:
                self._cache_db.set_config("FAVORITE_PIPELINES", json.dumps(favs))
            except Exception:
                pass

    @Slot(str, result=bool)
    def isPipelineFavorite(self, key_or_name):
        import generate_pipelines_report
        k = str(key_or_name or "").strip()
        if not k:
            return False
        fav_list = getattr(self, "_favorite_pipelines", []) or []
        pipes_data = getattr(self, "_pipelines_data", None)
        if isinstance(pipes_data, dict):
            for p in pipes_data.get("pipelines", []):
                if str(p.get("pipeline_id")) == k or str(p.get("name") or "").strip().lower() == k.lower():
                    return generate_pipelines_report.is_pipeline_favorite(
                        p.get("pipeline_id"), p.get("name"), fav_list
                    )
        return generate_pipelines_report.is_pipeline_favorite(k, k, fav_list)

    @Slot(str, bool, result=bool)
    def setPipelineFavorite(self, key_or_name, is_fav):
        import generate_pipelines_report
        k = str(key_or_name or "").strip()
        if not k:
            return False
        if not hasattr(self, "_favorite_pipelines") or not isinstance(self._favorite_pipelines, list):
            self._favorite_pipelines = []

        matched_pid = None
        matched_name = None
        pipes_data = getattr(self, "_pipelines_data", None)
        if isinstance(pipes_data, dict):
            for p in pipes_data.get("pipelines", []):
                pid_val = p.get("pipeline_id")
                pname_val = str(p.get("name") or "").strip()
                if (pid_val and str(pid_val) == k) or (pname_val and pname_val.lower() == k.lower()):
                    matched_pid = pid_val
                    matched_name = pname_val
                    break

        remove_tokens = {k.lower(), f"id:{k.lower()}", f"name:{k.lower()}"}
        if matched_pid:
            remove_tokens.add(str(matched_pid).lower())
            remove_tokens.add(f"id:{str(matched_pid).lower()}")
        if matched_name:
            remove_tokens.add(matched_name.lower())
            remove_tokens.add(f"name:{matched_name.lower()}")

        self._favorite_pipelines = [
            x for x in self._favorite_pipelines if str(x).strip().lower() not in remove_tokens
        ]
        if is_fav:
            canonical = matched_name or (str(matched_pid) if matched_pid else k)
            if canonical not in self._favorite_pipelines:
                self._favorite_pipelines.append(canonical)
            if matched_pid and str(matched_pid) not in self._favorite_pipelines:
                self._favorite_pipelines.append(str(matched_pid))

        self._persist_favorite_pipelines()
        self._apply_favorite_pipelines_in_memory()
        self.favoritePipelinesChanged.emit()
        self.pipelinesDataChanged.emit()
        self.settingsChanged.emit()
        return bool(is_fav)

    @Slot(str, str, result=bool)
    @Slot(str, result=bool)
    def toggleFavoritePipeline(self, key_or_name, pipeline_name=""):
        cur = self.isPipelineFavorite(key_or_name) or (
            bool(pipeline_name) and self.isPipelineFavorite(pipeline_name)
        )
        return self.setPipelineFavorite(key_or_name or pipeline_name, not cur)

    @Slot(str, str, result=bool)
    @Slot(str, result=bool)
    def toggle_favorite_pipeline(self, key_or_name, pipeline_name=""):
        return self.toggleFavoritePipeline(key_or_name, pipeline_name)

    @Slot(int, str, result=str)
    @Slot(int, result=str)
    def get_pipeline_tfs_url(self, pipeline_id, fallback_url=""):
        import generate_pipelines_report
        fb = str(fallback_url or "").strip()
        if fb and fb.startswith("http") and "/_apis/" not in fb:
            return fb
        base_url = generate_pipelines_report._resolve_tfs_project_base_url(
            cache_db=getattr(self, "_cache_db", None),
            project_id=devops_helper.AZURE_PROJECT_ID or getattr(self, "_project_id", ""),
        )
        return generate_pipelines_report._build_pipeline_web_url(
            pipeline_id, raw_url=fb, project_base_url=base_url
        )

    @Slot(int, str)
    @Slot(int)
    def open_pipeline_in_tfs(self, pipeline_id, fallback_url=""):
        url = self.get_pipeline_tfs_url(pipeline_id, fallback_url)
        if url:
            self.open_url(url)

    @Slot(int, str, result=str)
    @Slot(int, result=str)
    def get_build_tfs_url(self, build_id, fallback_url=""):
        import generate_pipelines_report
        fb = str(fallback_url or "").strip()
        if fb and fb.startswith("http") and "/_apis/" not in fb:
            return fb
        base_url = generate_pipelines_report._resolve_tfs_project_base_url(
            cache_db=getattr(self, "_cache_db", None),
            project_id=devops_helper.AZURE_PROJECT_ID or getattr(self, "_project_id", ""),
        )
        return generate_pipelines_report._build_job_web_url(
            build_id, raw_url=fb, project_base_url=base_url
        )

    @Slot(int, str)
    @Slot(int)
    def open_build_in_tfs(self, build_id, fallback_url=""):
        url = self.get_build_tfs_url(build_id, fallback_url)
        if url:
            self.open_url(url)

    @Property(str, notify=reportsDirChanged)
    def reportsDir(self):
        return self._reports_dir or ""

    @Property(str, notify=reportsDirChanged)
    def effectiveReportsDir(self):
        return self.get_effective_reports_dir()

    @Property(str, notify=statsChanged)
    def revisionFilePath(self):
        return os.path.join(self.get_effective_reports_dir(), devops_helper.REVISION_FILE_MD)

    @Property(str, notify=statsChanged)
    def tagdayFilePath(self):
        return os.path.join(self.get_effective_reports_dir(), devops_helper.TAGDAY_FILE_MD)

    @Property(list, notify=syncLogsChanged)
    def syncLogs(self):
        return self._sync_logs

    @Property(dict, notify=repoCategoriesChanged)
    def categoryColors(self):
        try:
            if self._cached_repo_cat_config is None and self._cache_db:
                self._cached_repo_cat_config = self._cache_db.get_full_repo_category_config() or {}
            if self._cached_repo_cat_config and self._cached_repo_cat_config.get("category_colors"):
                return self._cached_repo_cat_config["category_colors"]
        except Exception:
            pass
        return {}

    @Slot(str, result=str)
    def get_category_color(self, category):
        try:
            colors = self.categoryColors
            return colors.get(category, colors.get("OTHERS", "#6e7681"))
        except Exception:
            pass
        return "#6e7681"

    @Property(list, notify=repoCategoriesChanged)
    def repoCategories(self):
        return self.get_repo_categories()

    @Property(list, notify=changeFiltersChanged)
    def repoCategoryFilterPatterns(self):
        if self._cached_change_filter_patterns is None:
            self._cached_change_filter_patterns = utils.load_change_filter_patterns(cache_db=self._cache_db)
        return self._cached_change_filter_patterns[0]

    @Property(list, notify=changeFiltersChanged)
    def branchFilterPatterns(self):
        if self._cached_change_filter_patterns is None:
            self._cached_change_filter_patterns = utils.load_change_filter_patterns(cache_db=self._cache_db)
        return self._cached_change_filter_patterns[1]

    @Property(list, notify=repoCategoriesChanged)
    def repoPrefixRules(self):
        if not self._cache_db:
            return []
        if self._cached_repo_prefix_rules is None:
            try:
                self._cached_repo_prefix_rules = self._cache_db.get_repo_prefix_rules()
            except Exception:
                self._cached_repo_prefix_rules = []
        return self._cached_repo_prefix_rules

    @Property(list, notify=repoCategoriesChanged)
    def repoCategoryOverrides(self):
        if not self._cache_db:
            return []
        if self._cached_repo_cat_overrides is None:
            try:
                overrides = self._cache_db.get_repo_category_overrides()
                self._cached_repo_cat_overrides = [{"repo_name": k, "category": v} for k, v in overrides.items()]
            except Exception:
                self._cached_repo_cat_overrides = []
        return self._cached_repo_cat_overrides

    @Property(dict, notify=syncLogsChanged)
    def logCounts(self):
        return {
            "all": len(self._sync_logs),
            "info": self._info_count,
            "warning": self._warning_count,
            "error": self._error_count
        }

    @Property(list, notify=iterationShiftsChanged)
    def iterationShifts(self):
        if not self._cache_db:
            return []
        if self._cached_iteration_shifts is None:
            try:
                self._cached_iteration_shifts = self._cache_db.get_iteration_shifts(limit=200)
            except Exception:
                self._cached_iteration_shifts = []
        return self._cached_iteration_shifts

    @Property(dict, notify=iterationShiftsChanged)
    def shiftImpactMetrics(self):
        default_metrics = {
            "total_shifts": 0, "affected_work_items": 0, "total_postponed": 0,
            "total_accelerated": 0, "net_delayed_weeks": 0, "top_postponed": []
        }
        if not self._cache_db:
            return default_metrics
        if self._cached_shift_impact_metrics is None:
            try:
                self._cached_shift_impact_metrics = self._cache_db.get_shift_metrics()
            except Exception:
                self._cached_shift_impact_metrics = default_metrics
        return self._cached_shift_impact_metrics

    @Property(list, notify=milestonesChanged)
    def milestones(self):
        return self.get_milestones()

    @Property(list, notify=milestonesChanged)
    def comingMilestones(self):
        """Returns configured milestones starting from the current week sorted ascending by target date."""
        return self.get_coming_milestones()

    @Property(list, notify=milestoneCategoriesChanged)
    def milestoneCategories(self):
        return self.get_milestone_categories()

    @Slot(str, str, str, str)
    def _on_incoming_log_record(self, timestamp, level, logger_name, message):
        norm_level = (level or "INFO").upper()
        if norm_level in ("WARN", "WARNING"):
            norm_level = "WARNING"
            self._warning_count += 1
        elif norm_level in ("ERROR", "CRITICAL"):
            norm_level = "ERROR"
            self._error_count += 1
        else:
            norm_level = "INFO"
            self._info_count += 1

        formatted = f"[{timestamp}] [{norm_level}] [{logger_name}] {message}"
        entry = {
            "id": len(self._sync_logs) + 1,
            "timestamp": timestamp,
            "level": norm_level,
            "logger": logger_name,
            "message": message,
            "text": formatted
        }

        self._sync_logs.append(entry)
        if len(self._sync_logs) > 2000:
            removed = self._sync_logs.pop(0)
            lvl = removed.get("level")
            if lvl == "ERROR" and self._error_count > 0:
                self._error_count -= 1
            elif lvl == "WARNING" and self._warning_count > 0:
                self._warning_count -= 1
            elif lvl == "INFO" and self._info_count > 0:
                self._info_count -= 1

        self.logRecord.emit(timestamp, norm_level, logger_name, message)
        self.logMessage.emit(formatted)
        self.syncLogsChanged.emit()

    def _on_stdout_line(self, line):
        ts = datetime.now().strftime("%H:%M:%S")
        self._log_emitter.recordReady.emit(ts, "INFO", "console", line)

    @Slot()
    def clear_logs(self):
        """Clears all accumulated sync logs and resets severity counters."""
        self._sync_logs.clear()
        self._info_count = 0
        self._warning_count = 0
        self._error_count = 0
        self.syncLogsChanged.emit()

    @Slot(str)
    def copy_to_clipboard(self, text):
        """Copies given text to the system clipboard."""
        try:
            from PySide6.QtGui import QGuiApplication
            clipboard = QGuiApplication.clipboard()
            if clipboard:
                clipboard.setText(text)
        except Exception as e:
            logger.error(f"Failed to copy to clipboard: {e}")

    @Slot(result=str)
    def get_all_logs_text(self):
        """Returns all logs as a newline-separated string."""
        return "\n".join(e.get("text", "") for e in self._sync_logs)

    def _set_busy(self, busy: bool, message: str = ""):
        self._is_busy = busy
        if message:
            self._status_message = message
            self.statusMessageChanged.emit()
        self.busyChanged.emit()

    @Slot()
    def _compute_all_cache_data(self, worker=None):
        """
        Computes and structures all cache datasets in a single fast pass.
        Designed to run safely in background threads or on demand without modifying GUI state.
        """
        if not self._cache_db:
            return {}

        if worker:
            worker.report_progress(5, "Analyzing repositories and version tags...")

        # 1. Tag Day Analysis & Repositories
        import generate_tagday_report
        td_raw = generate_tagday_report.load_tagday_data(self._cache_db, project_id=devops_helper.AZURE_PROJECT_ID, patch_titles=False)
        repos_changed_map = td_raw.get("repos_with_any_changes", {})

        # Query tag markers (stable / unstable / latest)
        with self._cache_db._connection() as conn:
            tag_rows = conn.execute("""
                SELECT r.name AS repo_name, t.name, t.commit_date, t.is_stable, t.is_unstable
                FROM tags t
                JOIN repositories r ON t.repo_id = r.id
            """).fetchall()

        # Sort tags by commit_date and semver descending (only consider tags starting with "v*")
        sorted_tag_rows = sorted(
            [t for t in tag_rows if utils.is_version_tag(t["name"])],
            key=lambda t: (t["commit_date"] or "1970-01-01", utils.parse_semver_tuple(t["name"])),
            reverse=True
        )

        stable_tags_map = {}
        unstable_tags_map = {}
        latest_tags_map = {}
        global_latest_stable = None
        global_latest_unstable = None

        for t in sorted_tag_rows:
            rname = t["repo_name"]
            tname = t["name"]
            tdate = (t["commit_date"] or "").split(" ")[0].split("T")[0]

            if rname not in latest_tags_map:
                latest_tags_map[rname] = tname
            if t["is_stable"]:
                if not global_latest_stable:
                    global_latest_stable = {"tag": tname, "repo": rname, "date": tdate}
                if rname not in stable_tags_map:
                    stable_tags_map[rname] = tname
            if t["is_unstable"]:
                if not global_latest_unstable:
                    global_latest_unstable = {"tag": tname, "repo": rname, "date": tdate}
                if rname not in unstable_tags_map:
                    unstable_tags_map[rname] = tname

        repos_dict = self._cache_db.get_all_cached_repositories(devops_helper.AZURE_PROJECT_ID)
        devops_helper.addCategoriesToRepos(repos_dict, cache_db=self._cache_db, auto_save_missing=True)
        db_cat_pat, _ = utils.load_change_filter_patterns(cache_db=self._cache_db)

        repo_list = []
        for r_id, r in repos_dict.items():
            info = r.get("info", {})
            rname = info.get("name", str(r_id))
            rcat = r.get("category", "OTHERS")
            is_cat_important = generate_tagday_report.check_repo_category_important(rcat, db_cat_pat, repo_name=rname)

            # Check pending changes from Tag Day dataset
            td_repo = repos_changed_map.get(rname) if is_cat_important else None
            prs_after_tag_count = len(td_repo.get("prs_after_tag", [])) if td_repo else 0
            unmerged_branches_count = len(td_repo.get("unmerged_branches", [])) if td_repo else 0
            active_prs_count = len(td_repo.get("active_prs", [])) if td_repo else 0
            pending_count = (prs_after_tag_count + unmerged_branches_count + active_prs_count) if is_cat_important else 0
            has_pending = pending_count > 0 and is_cat_important
            has_untagged_prs = prs_after_tag_count > 0 and is_cat_important
            has_unmerged_branches = unmerged_branches_count > 0 and is_cat_important
            has_active_prs = active_prs_count > 0 and is_cat_important

            parts = []
            if is_cat_important:
                if prs_after_tag_count > 0:
                    parts.append(f"{prs_after_tag_count} untagged PR{'s' if prs_after_tag_count > 1 else ''}")
                if unmerged_branches_count > 0:
                    parts.append(f"{unmerged_branches_count} unmerged branch{'es' if unmerged_branches_count > 1 else ''}")
                if active_prs_count > 0:
                    parts.append(f"{active_prs_count} active PR{'s' if active_prs_count > 1 else ''}")

            status_text = ", ".join(parts) if parts else "Up to date"

            clean_repo_branches = []
            if td_repo and td_repo.get("unmerged_branches"):
                r_web_url = info.get("webUrl", "")
                for b in td_repo.get("unmerged_branches", []):
                    prep_pr_id = ""
                    prep_pr_title = ""
                    prep_pr_status = ""
                    is_abandoned = b.get("is_abandoned", False)
                    if b.get("prepared_pr"):
                        prep_pr_id = str(b["prepared_pr"].get("pr_id", ""))
                        prep_pr_title = str(b["prepared_pr"].get("title", ""))
                        prep_pr_status = str(b["prepared_pr"].get("status", ""))
                        if not is_abandoned and prep_pr_status in ("abandoned", "2"):
                            is_abandoned = True

                    b_name = b.get("branch_name", "")
                    clean_b_name = b_name.replace("refs/heads/", "")
                    branch_url = f"{r_web_url}?version=GB{clean_b_name}" if r_web_url else ""

                    clean_repo_branches.append({
                        "branch_name": b_name,
                        "repo_name": rname,
                        "repo_url": r_web_url,
                        "branch_url": branch_url,
                        "repo_category": rcat,
                        "default_branch": info.get("defaultBranch", "").replace("refs/heads/", "") or "main",
                        "commit_id": b.get("commit_id", ""),
                        "short_hash": b.get("short_hash", "") or (b.get("commit_id", "")[:7] if b.get("commit_id") else ""),
                        "commit_date": b.get("commit_date", ""),
                        "committer": b.get("committer", ""),
                        "comment": b.get("comment", ""),
                        "ahead": b.get("ahead", 0),
                        "behind": b.get("behind", 0),
                        "prepared_pr_id": prep_pr_id,
                        "prepared_pr_title": prep_pr_title,
                        "prepared_pr_status": prep_pr_status,
                        "is_abandoned": is_abandoned,
                    })

            repo_list.append({
                "id": str(r_id),
                "name": rname,
                "category": rcat,
                "default_branch": info.get("defaultBranch", "").replace("refs/heads/", ""),
                "web_url": info.get("webUrl", ""),
                "latest_tag": latest_tags_map.get(rname, "-"),
                "stable_tag": stable_tags_map.get(rname, "-"),
                "unstable_tag": unstable_tags_map.get(rname, "-"),
                "branches_count": len(r.get("branches", [])),
                "dev_prs_count": len(r.get("devPRs", [])),
                "has_pending_changes": has_pending,
                "has_untagged_prs": has_untagged_prs,
                "has_unmerged_branches": has_unmerged_branches,
                "has_active_prs": has_active_prs,
                "pending_changes_count": pending_count,
                "prs_after_tag_count": prs_after_tag_count,
                "unmerged_branches_count": unmerged_branches_count,
                "active_prs_count": active_prs_count,
                "unmerged_branches": clean_repo_branches,
                "pending_status_text": status_text,
                "is_deleted": bool((rcat or "").strip().upper() == "DELETED" or r.get("is_deleted")),
            })
        sorted_repos = sorted(repo_list, key=lambda x: x["name"].lower())

        if worker:
            worker.report_progress(25, "Processing work items and hierarchy...")

        # 2. Work Items
        raw_wis = self._cache_db.get_all_work_items(include_deleted=True)
        pr_to_wi_map = utils.build_pr_to_work_items_map(raw_wis)
        self._pr_to_wi_map = pr_to_wi_map

        # Build WI -> PR cross-reference map from all PR references and direct links
        all_prs_raw = self._cache_db.get_all_prs()
        wi_to_prs = {}   # wi_id (int) -> list of {pr_id, repo_name, title}
        wi_to_repos = {} # wi_id (int) -> set of repo names
        try:
            for pr in all_prs_raw:
                pr_id = pr.get("pr_id")
                repo_name = pr.get("repo_name", "")
                pr_title = pr.get("title", "") or ""
                for wi_id_ref in utils.extract_work_item_ids_from_pr(pr, pr_to_wi_map=pr_to_wi_map):
                    if wi_id_ref not in wi_to_prs:
                        wi_to_prs[wi_id_ref] = []
                    if not any(p.get("pr_id") == pr_id for p in wi_to_prs[wi_id_ref]):
                        wi_to_prs[wi_id_ref].append({
                            "pr_id": pr_id,
                            "repo_name": repo_name,
                            "title": pr_title[:60],
                        })
                    if wi_id_ref not in wi_to_repos:
                        wi_to_repos[wi_id_ref] = set()
                    if repo_name:
                        wi_to_repos[wi_id_ref].add(repo_name)
        except Exception as e:
            logger.warning(f"Could not build WI->PR cross-reference map: {e}")

        # Build TFS web base URL for work item links
        tfs_base = (devops_helper.AZURE_BASE_URL or "").rstrip("/")
        tfs_col = (devops_helper.AZURE_COLLECTION or "").strip("/")
        tfs_proj = devops_helper.AZURE_PROJECT_ID or ""
        tfs_wi_url_base = f"{tfs_base}/{tfs_col}/{tfs_proj}/_workitems/edit/" if (tfs_base and tfs_col and tfs_proj) else ""

        # Determine iteration hierarchy to identify planned sprint iterations vs root / backlog containers
        all_iter_paths = set()
        for wi in raw_wis:
            ipath = wi.get("iteration_path") or ""
            if not ipath:
                raw_fields = wi.get("fields")
                if raw_fields and isinstance(raw_fields, dict):
                    ipath = raw_fields.get("System.IterationPath") or ""
                else:
                    raw_s = wi.get("raw_json")
                    if raw_s and isinstance(raw_s, str):
                        try:
                            raw_data = json.loads(raw_s)
                            ipath = raw_data.get("fields", {}).get("System.IterationPath") or ""
                        except Exception:
                            pass
            if ipath:
                all_iter_paths.add(ipath)

        norm_iter_paths = {p.replace("\\", "/").strip("/"): p for p in all_iter_paths}
        parent_iter_paths = set()
        for np in norm_iter_paths:
            for other in norm_iter_paths:
                if other != np and other.startswith(np + "/"):
                    parent_iter_paths.add(np)
                    break

        shift_summary_map = {}
        try:
            with self._cache_db._connection() as conn:
                shift_rows = conn.execute("""
                    SELECT work_item_id, COUNT(*) as shift_count, 
                           SUM(CASE WHEN delta_weeks > 0 THEN delta_weeks ELSE 0 END) as total_delayed_weeks,
                           SUM(delta_weeks) as net_delta_weeks,
                           MAX(recorded_at) as last_shift_at
                    FROM iteration_shifts
                    GROUP BY work_item_id
                """).fetchall()
                for s_row in shift_rows:
                    shift_summary_map[s_row["work_item_id"]] = {
                        "shift_count": s_row["shift_count"],
                        "total_delayed_weeks": s_row["total_delayed_weeks"] or 0,
                        "net_delta_weeks": s_row["net_delta_weeks"] or 0,
                        "last_shift_at": s_row["last_shift_at"] or ""
                    }
        except Exception as e:
            logger.debug(f"Could not query iteration shifts summary: {e}")

        deadline_field_setting = self._custom_deadline_field or ""

        # Check Area Path settings for filtering work items
        area_filter_enabled = False
        area_rules = []
        if self._cache_db and hasattr(self._cache_db, "get_area_path_settings"):
            try:
                area_cfg = self._cache_db.get_area_path_settings()
                if isinstance(area_cfg, dict):
                    area_filter_enabled = bool(area_cfg.get("enabled") if "enabled" in area_cfg else area_cfg.get("filter_enabled", False))
                    area_rules = area_cfg.get("rules", []) if isinstance(area_cfg.get("rules"), list) else []
                    self._area_path_filter_enabled = area_filter_enabled
                    self._area_path_rules = area_rules
                    self._default_area_path = area_cfg.get("default_area", "")
                    self._all_discovered_area_paths = area_cfg.get("all_areas", [])
                else:
                    area_filter_enabled = False
                    area_rules = []
            except Exception:
                area_filter_enabled = bool(getattr(self, "_area_path_filter_enabled", False))
                area_rules = getattr(self, "_area_path_rules", [])
        else:
            area_filter_enabled = bool(getattr(self, "_area_path_filter_enabled", False))
            area_rules = getattr(self, "_area_path_rules", [])

        total_before_area_filter = len(raw_wis)
        filtered_by_area_path_count = 0

        wi_list = []
        deleted_count = 0
        active_wi_count = 0
        closed_wi_count = 0

        for wi in raw_wis:
            is_del = bool(wi.get("deleted"))
            wi_id = wi.get("id")

            # Extract fields and area path early for filtering
            iter_path = wi.get("iteration_path") or ""
            area_path = wi.get("area_path") or ""
            raw_fields = wi.get("fields")
            raw_data = wi.get("raw_dict")
            if raw_fields is None or raw_data is None:
                raw_s = wi.get("raw_json")
                if raw_s and isinstance(raw_s, str):
                    try:
                        raw_data = json.loads(raw_s)
                        raw_fields = raw_data.get("fields", {})
                    except Exception:
                        raw_fields = {}
                        raw_data = {}
                else:
                    raw_fields = {}
                    raw_data = {}

            if not area_path:
                area_path = raw_fields.get("System.AreaPath") or ""

            # Check Area Path filter
            if area_filter_enabled and area_rules:
                if not is_work_item_in_area_path(area_path, area_rules):
                    filtered_by_area_path_count += 1
                    continue

            if is_del:
                deleted_count += 1
            linked_prs = wi_to_prs.get(wi_id, [])
            linked_repos = sorted(wi_to_repos.get(wi_id, set()))
            html_link = wi.get("htmlLink", "") or ""
            if not html_link and tfs_wi_url_base and wi_id:
                html_link = f"{tfs_wi_url_base}{wi_id}"
            
            raw_state = (wi.get("state") or wi.get("State") or "").strip()
            state_val = "Deleted" if is_del else (raw_state if raw_state else "Unknown")
            
            raw_assigned = wi.get("assigned_to") or wi.get("AssignedTo") or ""
            if isinstance(raw_assigned, dict):
                assigned_val = raw_assigned.get("displayName") or raw_assigned.get("uniqueName") or ""
            else:
                assigned_val = str(raw_assigned).strip()
            if not assigned_val or assigned_val.lower() in ("undefined", "none", "unknown"):
                assigned_val = "Unassigned"

            if not is_del:
                s_lower = state_val.lower()
                if s_lower in ("closed", "done", "resolved", "completed", "removed", "cut"):
                    closed_wi_count += 1
                else:
                    active_wi_count += 1

            # AreaPath TargetMilestone target date calculation (Monday of the milestone week)
            area_ms_info = utils.parse_target_milestone_area_path(area_path)
            if area_ms_info:
                target_date = area_ms_info["target_date"]
            else:
                target_date, _ = utils.extract_work_item_deadline(raw_fields, custom_field=deadline_field_setting)
                if not target_date:
                    target_date = wi.get("target_date") or wi.get("finish_date") or wi.get("due_date") or ""

            raw_tags = raw_fields.get("System.Tags") or raw_fields.get("Tags") or wi.get("tags") or ""
            if isinstance(raw_tags, list):
                tag_list = [str(t).strip() for t in raw_tags if str(t).strip()]
                raw_tags = "; ".join(tag_list)
            else:
                tag_list = [t.strip() for t in re.split(r'[;,]', str(raw_tags)) if t.strip()]
            target_tags = utils.extract_target_milestone_tags(raw_tags)

            # Parent ID extraction
            parent_id = None
            p_val = raw_fields.get("System.Parent")
            if p_val is not None:
                try:
                    parent_id = int(str(p_val).lstrip("#"))
                except (ValueError, TypeError):
                    parent_id = None
            elif raw_data and isinstance(raw_data, dict) and "relations" in raw_data:
                for rel in raw_data.get("relations") or []:
                    rel_name = rel.get("rel") or ""
                    if "Hierarchy-Reverse" in rel_name or rel_name == "Parent" or (rel.get("attributes") or {}).get("name") == "Parent":
                        url = rel.get("url", "")
                        if url:
                            try:
                                parent_id = int(url.rstrip("/").split("/")[-1])
                                break
                            except (ValueError, TypeError):
                                pass

            norm_ip = iter_path.replace("\\", "/").strip("/") if iter_path else ""
            ip_parts = [p for p in norm_ip.split("/") if p]

            is_planned = False
            iter_name = ""
            if ip_parts and len(ip_parts) > 1 and norm_ip not in parent_iter_paths:
                leaf = ip_parts[-1]
                if "backlog" not in leaf.lower():
                    is_planned = True
                    iter_name = leaf
                else:
                    iter_name = leaf
            elif ip_parts and len(ip_parts) > 1:
                iter_name = ip_parts[-1]
            elif ip_parts:
                iter_name = ip_parts[0]

            sprint_y, sprint_w, base_sprint_name = utils.parse_sprint_week(iter_name or iter_path)
            sprint_end_str = ""
            if sprint_y and sprint_w:
                _, _, _, sprint_end_str = utils.get_sprint_date_range(sprint_y, sprint_w)
                if not target_date:
                    target_date = sprint_end_str

            s_lower = state_val.lower()
            is_done = s_lower in ("closed", "done", "resolved", "completed", "removed", "cut")
            urgency = utils.calculate_deadline_urgency(target_date, is_completed=is_done)

            s_info = shift_summary_map.get(wi_id, {})
            s_count = s_info.get("shift_count", 0)
            d_weeks = s_info.get("total_delayed_weeks", 0)
            s_badge = ""
            if d_weeks > 0:
                s_badge = f"⚠️ Shifted +{d_weeks}w"
            elif s_count > 0:
                s_badge = f"🔄 Shifted ({s_count}x)"

            # Area Path & Team resolution (uses configured team or default '{Project} Team')
            area_path = raw_fields.get("System.AreaPath") or wi.get("area_path") or ""
            team_name = (self._tfs_team_name or f"{tfs_proj} Team").strip()

            sprint_leaf = (base_sprint_name or iter_name or "").strip()
            
            # Fast sprint URL construction
            if tfs_base and tfs_col and tfs_proj and team_name:
                has_sprint = (
                    sprint_leaf
                    and sprint_leaf.lower() not in ("unplanned", "none", "backlog", "default", "root", "current", "")
                    and sprint_leaf.lower() != tfs_proj.lower()
                )
                full_ip_parts = ip_parts if (ip_parts and ip_parts[0].lower() == tfs_proj.lower()) else ([tfs_proj] + ip_parts if ip_parts else [])
                encoded_sprint_path = "/".join(urllib.parse.quote(p, safe="") for p in full_ip_parts) if (has_sprint and full_ip_parts) else ""
                tfs_sprint_url = self._render_sprint_url(
                    base_url=tfs_base,
                    col=tfs_col,
                    proj=tfs_proj,
                    team=team_name,
                    raw_team=team_name,
                    view_mode="taskboard",
                    iteration_path=encoded_sprint_path,
                    iteration_leaf=sprint_leaf if has_sprint else "",
                    raw_iteration_leaf=sprint_leaf if has_sprint else "",
                    clean_id=wi_id,
                )
            else:
                tfs_sprint_url = ""

            wi_list.append({
                "id": wi_id,
                "title": wi.get("title") or f"Work Item #{wi_id}",
                "type": wi.get("type") or wi.get("WorkItemType") or "Task",
                "state": state_val,
                "assigned_to": assigned_val,
                "parent_id": parent_id,
                "tags": raw_tags,
                "tag_list": tag_list,
                "target_tags": target_tags,
                "changed_date": wi.get("changed_date") or "",
                "iteration_path": iter_path,
                "iteration_name": iter_name,
                "is_iteration_planned": is_planned,
                "sprint_week_name": base_sprint_name or (iter_name if is_planned else ""),
                "area_path": area_path,
                "team_name": team_name,
                "target_date": target_date,
                "deadline_str": urgency.get("deadline_str", ""),
                "urgency_status": urgency.get("status", "none"),
                "urgency_badge": urgency.get("badge_text", "—"),
                "urgency_color": urgency.get("badge_color", "#8b949e"),
                "days_diff": urgency.get("days_diff"),
                "shift_count": s_count,
                "total_delayed_weeks": d_weeks,
                "shift_badge": s_badge,
                "deleted": is_del,
                "tfs_url": html_link,
                "tfs_sprint_url": tfs_sprint_url,
                "linked_pr_count": len(linked_prs),
                "linked_prs": linked_prs[:10],
                "linked_repos": linked_repos[:8],
                "linked_repo_count": len(linked_repos),
            })

        self._work_items_filtered_by_area_path_count = filtered_by_area_path_count
        self._work_items_total_before_area_filter = total_before_area_filter

        # Resolve Backlog Hierarchy (Level 1-4), PBS Syntax Grouping, and Level 3 Prio 1 Priorities
        all_wis_map = {w["id"]: w for w in wi_list}
        for item in wi_list:
            h_info = utils.resolve_work_item_hierarchy(
                item, all_wis_map, bug_hierarchy_mode=self._bug_hierarchy_mode
            )
            item.update(h_info)

        sorted_wis = sorted(wi_list, key=lambda x: x["id"], reverse=True)
        self._enrich_work_items_with_milestones(items=sorted_wis, all_wis_map=all_wis_map)

        for item in sorted_wis:
            tokens = [
                str(item.get("id") or ""),
                item.get("title") or "",
                item.get("assigned_to") or "",
                item.get("type") or "",
                item.get("state") or "",
                item.get("iteration_name") or "",
                item.get("iteration_path") or "",
                item.get("level1_display") or "",
                item.get("level2_display") or "",
                item.get("prio_tag") or "",
                item.get("tags") or "",
                item.get("milestone_name") or "",
                item.get("effective_milestone_name") or "",
                item.get("milestone_category") or "",
                item.get("area_path") or "",
            ]
            item["_search_text"] = " ".join(t.lower() for t in tokens if t)

        if worker:
            worker.report_progress(60, "Processing pull requests and links...")

        # 3. Pull Requests
        pr_tag_info_map = {}
        for rname_td, r_data in td_raw.get("all_repositories", {}).items():
            for p_td in r_data.get("all_prs", []):
                pr_tag_info_map[p_td["pr_id"]] = {
                    "is_tagged": p_td.get("is_tagged", False),
                    "tag_name": p_td.get("tag_name", ""),
                    "tag_type": p_td.get("tag_type", "")
                }

        pr_list = []
        repos_with_prs = set()
        seen_pr_ids = set()
        for pr in all_prs_raw:
            pr_id = pr.get("pr_id")
            if pr_id in seen_pr_ids:
                continue
            seen_pr_ids.add(pr_id)

            rname = pr.get("repo_name") or "Unknown"
            repos_with_prs.add(rname)
            raw_str = pr.get("raw_json")
            raw_dict = {}
            if raw_str and isinstance(raw_str, str):
                try:
                    raw_dict = json.loads(raw_str)
                except Exception:
                    pass

            title = pr.get("title") or ""
            description = raw_dict.get("description") or ""
            status = utils.normalize_pr_status(pr.get("status") or raw_dict.get("status") or "unknown")

            closed_date = pr.get("closed_date") or ""
            if not closed_date and raw_dict.get("closedDate"):
                closed_date = utils.UpdateDateString(raw_dict.get("closedDate"))

            creation_date = raw_dict.get("creationDate") or pr.get("creation_date") or ""
            created_date_clean = utils.UpdateDateString(creation_date) if creation_date else ""
            sort_time = closed_date if (status != "active" and closed_date) else (created_date_clean or closed_date)

            source_branch = (pr.get("source_branch") or raw_dict.get("sourceRefName") or "").replace("refs/heads/", "")
            target_branch = (pr.get("target_branch") or raw_dict.get("targetRefName") or "").replace("refs/heads/", "")

            created_by = pr.get("created_by") or ""
            if not created_by and isinstance(raw_dict.get("createdBy"), dict):
                created_by = raw_dict["createdBy"].get("displayName") or ""

            closed_by = pr.get("closed_by") or ""
            if not closed_by and isinstance(raw_dict.get("closedBy"), dict):
                closed_by = raw_dict["closedBy"].get("displayName") or ""

            web_url = f"{tfs_base}/{tfs_col}/{tfs_proj}/_git/{rname}/pullrequest/{pr_id}" if tfs_base else ""
            tasks = self._extract_pr_tasks(pr, work_items_map=all_wis_map)

            tag_meta = pr_tag_info_map.get(pr_id)
            if tag_meta:
                is_tagged = tag_meta.get("is_tagged", False)
                tag_name = tag_meta.get("tag_name", "")
                tag_type = tag_meta.get("tag_type", "")
            else:
                direct_tag = pr.get("direct_tag_name")
                is_tagged = bool(direct_tag)
                tag_name = direct_tag or ""
                tag_type = "direct" if direct_tag else ("untagged" if status == "completed" else status)

            pr_list.append({
                "id": pr_id,
                "repo_name": rname,
                "title": title,
                "description": description,
                "status": status,
                "source_branch": source_branch,
                "target_branch": target_branch,
                "created_by": created_by,
                "closed_by": closed_by,
                "closed_date": closed_date,
                "created_date": created_date_clean,
                "timestamp": sort_time,
                "display_date": sort_time or "N/A",
                "web_url": web_url,
                "tasks": tasks,
                "is_tagged": is_tagged,
                "tag_name": tag_name,
                "tag_type": tag_type,
            })

        sorted_prs = sorted(pr_list, key=lambda x: (x.get("timestamp") or "", x.get("id") or 0), reverse=True)
        pr_repositories = sorted(list(repos_with_prs), key=lambda x: x.lower())

        if worker:
            worker.report_progress(80, "Building storage metrics and report timelines...")

        # 4. Storage / Artifacts Data
        import generate_artifacts_report
        artifacts = generate_artifacts_report.load_artifacts_data(self._cache_db)
        storage_data = self._build_storage_payload(artifacts)

        # 4b. Jenkins Build Pipelines Health & Culprit Data
        pipelines_data = {}
        try:
            import generate_pipelines_report
            pipelines_data = generate_pipelines_report.analyze_pipelines_health(
                self._cache_db,
                favorite_pipelines=getattr(self, "_favorite_pipelines", None),
            )
        except Exception as pe:
            logger.debug(f"Could not compute pipelines health data: {pe}")
            pipelines_data = {
                "summary": {
                    "total_pipelines": 0,
                    "healthy_count": 0,
                    "unstable_count": 0,
                    "failed_count": 0,
                    "problem_count": 0,
                    "running_count": 0,
                    "aborted_or_idle_count": 0,
                    "total_builds": 0,
                    "overall_health_pct": 100,
                    "overall_weather_icon": "☀️",
                    "overall_weather_key": "sunny",
                },
                "pipelines": [],
                "problem_pipelines": [],
                "recent_failed_builds": [],
                "all_builds": [],
            }
        pipe_sum = pipelines_data.get("summary", {})

        # 5. Tag Day Structure
        timeline = td_raw.get("all_changes_timeline", [])
        all_repos_raw = td_raw.get("all_repositories") or {}
        if not all_repos_raw:
            all_repos_raw = repos_changed_map

        all_repos_summary = []
        repos_summary = []
        for rname, rinfo in sorted(all_repos_raw.items()):
            item = self._format_repo_summary_item(rname, rinfo, all_wis_map)
            all_repos_summary.append(item)
            if rname in repos_changed_map or item["prs_count"] > 0 or item["active_prs_count"] > 0 or item["branches_count"] > 0:
                repos_summary.append(item)

        repos_with_prs_count = sum(1 for r in repos_summary if r.get("prs_count", 0) > 0)
        repos_with_branches_count = sum(1 for r in repos_summary if r.get("branches_count", 0) > 0)

        tagday_data = {
            "repos_analyzed": len(all_repos_summary),
            "repos_with_changes_count": len(repos_summary),
            "repos_with_prs_count": repos_with_prs_count,
            "repos_with_branches_count": repos_with_branches_count,
            "timeline_items_count": len(timeline),
            "timeline": timeline[:100],
            "repos_summary": repos_summary,
            "all_repos_summary": all_repos_summary,
            "generated_at": td_raw.get("generated_at", ""),
        }

        # 6. Stats Summary
        last_sync_dt = self._cache_db.get_project_last_synced(devops_helper.AZURE_PROJECT_ID)
        pending_repos_count = sum(1 for r in sorted_repos if r.get("has_pending_changes"))
        untagged_prs_repos_count = sum(1 for r in sorted_repos if r.get("has_untagged_prs"))
        unmerged_branches_repos_count = sum(1 for r in sorted_repos if r.get("has_unmerged_branches"))
        prs_open_count = sum(1 for p in sorted_prs if p.get("status") == "active")
        prs_completed_count = sum(1 for p in sorted_prs if p.get("status") == "completed")
        prs_abandoned_count = sum(1 for p in sorted_prs if p.get("status") == "abandoned")

        ignored_wi_count = sum(1 for w in sorted_wis if not w.get("deleted") and w.get("is_ignored"))
        to_be_investigated_count = sum(1 for w in sorted_wis if not w.get("deleted") and w.get("is_to_be_investigated"))
        active_valid_wi_count = sum(1 for w in sorted_wis if not w.get("deleted") and not w.get("is_ignored") and w.get("state", "").lower() not in ("closed", "done", "resolved", "completed", "removed", "cut"))

        stats = {
            "repos_count": len(sorted_repos),
            "pending_repos_count": pending_repos_count,
            "untagged_prs_repos_count": untagged_prs_repos_count,
            "pending_releases_count": untagged_prs_repos_count,
            "unmerged_branches_repos_count": unmerged_branches_repos_count,
            "latest_stable_tag": global_latest_stable["tag"] if global_latest_stable else "-",
            "latest_stable_repo": global_latest_stable["repo"] if global_latest_stable else "",
            "latest_stable_date": global_latest_stable["date"] if global_latest_stable else "",
            "latest_unstable_tag": global_latest_unstable["tag"] if global_latest_unstable else "-",
            "latest_unstable_repo": global_latest_unstable["repo"] if global_latest_unstable else "",
            "latest_unstable_date": global_latest_unstable["date"] if global_latest_unstable else "",
            "work_items_count": len(sorted_wis),
            "active_work_items_count": active_wi_count,
            "active_valid_work_items_count": active_valid_wi_count,
            "closed_work_items_count": closed_wi_count,
            "ignored_work_items_count": ignored_wi_count,
            "to_be_investigated_count": to_be_investigated_count,
            "deleted_work_items_count": deleted_count,
            "prs_count": len(sorted_prs),
            "prs_open_count": prs_open_count,
            "prs_completed_count": prs_completed_count,
            "prs_abandoned_count": prs_abandoned_count,
            "pipelines_count": pipe_sum.get("total_pipelines", 0),
            "pipelines_healthy_count": pipe_sum.get("healthy_count", 0),
            "pipelines_failed_count": pipe_sum.get("failed_count", 0),
            "pipelines_unstable_count": pipe_sum.get("unstable_count", 0),
            "pipelines_problem_count": pipe_sum.get("problem_count", 0),
            "pipelines_health_pct": pipe_sum.get("overall_health_pct", 100),
            "pipelines_weather_icon": pipe_sum.get("overall_weather_icon", "☀️"),
            "project_name": devops_helper.AZURE_PROJECT_ID or self._stats.get("project_name", "TFS Project"),
            "db_path": self._db_path or "tfs_cache.db",
            "last_synced_at": last_sync_dt.strftime("%Y-%m-%d %H:%M:%S") if last_sync_dt else "Never",
        }

        # 7. Compute Last Week Activities and Current Week Planned
        now = datetime.now()
        cur_year, cur_week, _ = now.isocalendar()
        cur_sprint_name = f"week-{str(cur_year)[-2:]}{cur_week:02d}"
        cur_s_d, cur_e_d, cur_start_str, cur_end_str = utils.get_sprint_date_range(cur_year, cur_week)
        cur_range_label = utils.format_sprint_range_label(cur_year, cur_week)

        if cur_week > 1:
            last_year = cur_year
            last_week = cur_week - 1
        else:
            last_year = cur_year - 1
            last_week = date(last_year, 12, 28).isocalendar()[1]
        last_sprint_name = f"week-{str(last_year)[-2:]}{last_week:02d}"
        last_s_d, last_e_d, last_start_str, last_end_str = utils.get_sprint_date_range(last_year, last_week)
        last_range_label = utils.format_sprint_range_label(last_year, last_week)

        # Milestones determination for Last Week and Current Week
        all_milestones = self._cache_db.get_milestones() if self._cache_db else []

        def _get_milestones_for_range(start_str, end_str, y, w):
            ms_list = []
            for m in all_milestones:
                m_start = (m.get("target_date") or m.get("start_date") or "").split("T")[0].split(" ")[0].strip()
                m_end = (m.get("end_date") or m_start).split("T")[0].split(" ")[0].strip()
                in_range = False
                if start_str and end_str and m_start and m_end:
                    if m_start <= end_str and m_end >= start_str:
                        in_range = True
                if not in_range and m_start:
                    try:
                        s_obj = datetime.strptime(m_start, "%Y-%m-%d").date()
                        sy, sw, _ = s_obj.isocalendar()
                        e_obj = datetime.strptime(m_end, "%Y-%m-%d").date()
                        ey, ew, _ = e_obj.isocalendar()
                        if (sy, sw) <= (y, w) <= (ey, ew):
                            in_range = True
                    except Exception:
                        pass
                if not in_range and m_start:
                    sy, sw, _ = utils.parse_sprint_week(m_start)
                    ey, ew, _ = utils.parse_sprint_week(m_end)
                    if sy and ey and (sy, sw) <= (y, w) <= (ey, ew):
                        in_range = True
                    elif sy and (sy, sw) == (y, w):
                        in_range = True
                if in_range:
                    ms_list.append(m)
            return ms_list

        last_week_milestones = _get_milestones_for_range(last_start_str, last_end_str, last_year, last_week)
        cur_week_milestones = _get_milestones_for_range(cur_start_str, cur_end_str, cur_year, cur_week)

        def _extract_bracket_tag(title):
            if not title:
                return ""
            m = re.search(r"\[([a-zA-Z0-9]{2,6}_[^\]]+)\]", str(title))
            if m:
                return f"[{m.group(1)}]"
            return ""

        def _wi_priority_rank(w):
            t_low = (w.get("type") or "").lower()
            is_story = t_low in ("user story", "requirement", "story", "product backlog item") or w.get("is_story")
            is_bug = t_low in ("bug", "defect", "problem") or w.get("is_bug")
            is_task = t_low == "task" or w.get("is_task")

            # 1. Type Priority (Stories & Bugs = 0, Tasks = 1, Others = 2)
            if is_story or is_bug:
                type_prio = 0
            elif is_task:
                type_prio = 1
            else:
                type_prio = 2

            # 2. Bracket Notation Priority ([xx_xxx] e.g. OI, MP, SCN, SCEN, SPEC, PA, CS, DOC, PBS)
            title_str = str(w.get("title") or "")
            bracket_tag = _extract_bracket_tag(title_str)
            has_bracket = bool(bracket_tag or w.get("is_prio1") or utils.parse_level3_priority(title_str).get("is_prio1"))
            bracket_prio = 0 if has_bracket else 1

            # 3. Urgency / Status Priority
            urg = w.get("urgency_status")
            if urg in ("overdue", "due_this_week"):
                urg_prio = 0
            elif w.get("state") in ("Active", "In Progress", "In Planning", "Doing", "Committed"):
                urg_prio = 1
            else:
                urg_prio = 2

            return (type_prio, bracket_prio, urg_prio, -(w.get("id") or 0))

        # Last Week Closed/Completed PRs
        last_closed_prs = [
            p for p in sorted_prs
            if p.get("closed_date") and (last_start_str <= p.get("closed_date")[:10] <= last_end_str or (last_start_str <= p.get("closed_date") < cur_start_str))
        ]
        # Last Week Created PRs
        last_created_prs = [
            p for p in sorted_prs
            if p.get("created_date") and (last_start_str <= p.get("created_date")[:10] <= last_end_str or (last_start_str <= p.get("created_date") < cur_start_str))
        ]
        # Last Week Tags
        last_tags = []
        try:
            with self._cache_db._connection() as conn:
                t_rows = conn.execute("""
                    SELECT t.name as tag_name, t.commit_date, t.committer_name, r.name as repo_name
                    FROM tags t
                    JOIN repositories r ON t.repo_id = r.id
                    WHERE t.commit_date >= ? AND t.commit_date < ?
                    ORDER BY t.commit_date DESC
                """, (last_start_str, cur_start_str)).fetchall()
                for tr in t_rows:
                    last_tags.append({
                        "tag_name": tr["tag_name"],
                        "commit_date": tr["commit_date"] or "",
                        "committer": tr["committer_name"] or "",
                        "repo_name": tr["repo_name"] or "",
                    })
        except Exception as e:
            logger.debug(f"Could not query last week tags: {e}")

        # Last Week Completed / Resolved Work Items (excluding ignored items)
        last_completed_wis_all = [
            w for w in sorted_wis
            if not w.get("deleted")
            and not w.get("is_ignored")
            and w.get("state") in ("Closed", "Resolved", "Done", "Completed")
            and (
                (w.get("changed_date") and last_start_str <= w.get("changed_date")[:10] < cur_start_str)
                or w.get("sprint_week_name") == last_sprint_name
            )
        ]
        last_completed_wis = sorted(last_completed_wis_all, key=_wi_priority_rank)
        for w in last_completed_wis:
            w["bracket_tag"] = _extract_bracket_tag(w.get("title"))
            t_low = (w.get("type") or "").lower()
            w["is_story"] = t_low in ("user story", "requirement", "story", "product backlog item") or w.get("is_story", False)
            w["is_bug"] = t_low in ("bug", "defect", "problem") or w.get("is_bug", False)
            w["is_task"] = t_low == "task" or w.get("is_task", False)

        last_week_activity = {
            "sprint_name": last_sprint_name,
            "range_label": last_range_label,
            "start_date": last_start_str,
            "end_date": last_end_str,
            "closed_prs_count": len(last_closed_prs),
            "created_prs_count": len(last_created_prs),
            "tags_count": len(last_tags),
            "completed_wis_count": len(last_completed_wis),
            "milestones": last_week_milestones,
            "milestones_count": len(last_week_milestones),
            "total_count": len(last_closed_prs) + len(last_tags) + len(last_completed_wis),
            "closed_prs": last_closed_prs[:8],
            "tags": last_tags[:8],
            "completed_wis": last_completed_wis[:8],
        }

        # Current Week Planned Work Items (excluding ignored items)
        cur_planned_wis_all = [
            w for w in sorted_wis
            if not w.get("deleted")
            and not w.get("is_ignored")
            and (
                w.get("sprint_week_name") == cur_sprint_name
                or w.get("urgency_status") == "due_this_week"
                or (w.get("target_date") and cur_start_str <= w.get("target_date")[:10] <= cur_end_str)
            )
        ]
        cur_planned_wis = sorted(cur_planned_wis_all, key=_wi_priority_rank)
        for w in cur_planned_wis:
            w["bracket_tag"] = _extract_bracket_tag(w.get("title"))
            t_low = (w.get("type") or "").lower()
            w["is_story"] = t_low in ("user story", "requirement", "story", "product backlog item") or w.get("is_story", False)
            w["is_bug"] = t_low in ("bug", "defect", "problem") or w.get("is_bug", False)
            w["is_task"] = t_low == "task" or w.get("is_task", False)

        cur_active_prs = [p for p in sorted_prs if p.get("status") == "active"]
        due_this_week_count = sum(1 for w in cur_planned_wis if w.get("urgency_status") == "due_this_week")

        current_week_planned = {
            "sprint_name": cur_sprint_name,
            "range_label": cur_range_label,
            "start_date": cur_start_str,
            "end_date": cur_end_str,
            "planned_wis_count": len(cur_planned_wis),
            "due_this_week_count": due_this_week_count,
            "active_prs_count": len(cur_active_prs),
            "pending_releases_count": untagged_prs_repos_count,
            "milestones": cur_week_milestones,
            "milestones_count": len(cur_week_milestones),
            "total_count": len(cur_planned_wis) + len(cur_active_prs),
            "planned_wis": cur_planned_wis[:8],
            "active_prs": cur_active_prs[:8],
        }

        # Team Motivation & Gamification Data
        team_motivation_data = {}
        try:
            import team_motivation
            user_settings = _load_user_settings()
            user_aliases = user_settings.get("user_aliases")
            system_users = user_settings.get("system_users")
            team_motivation_data = team_motivation.compute_team_motivation_data(
                self._cache_db,
                timeframe=self._team_motivation_timeframe,
                custom_sprint=self._team_motivation_custom_sprint,
                work_items=sorted_wis,
                pull_requests=sorted_prs,
                user_aliases=user_aliases,
                score_config=self._team_motivation_score_config,
                system_users=system_users
            )
        except Exception as e:
            logger.debug(f"Could not compute initial team motivation data: {e}")

        # Pre-fetch shifts and milestone categories in background worker
        pre_shifts = []
        pre_shift_metrics = None
        pre_milestone_cats = []
        if self._cache_db:
            try:
                pre_shifts = self._cache_db.get_iteration_shifts(limit=200)
            except Exception:
                pre_shifts = []
            try:
                pre_shift_metrics = self._cache_db.get_shift_metrics()
            except Exception:
                pre_shift_metrics = None
            try:
                pre_milestone_cats = self._cache_db.get_milestone_categories()
            except Exception:
                pre_milestone_cats = []

        return {
            "repositories": sorted_repos,
            "work_items": sorted_wis,
            "work_items_map": all_wis_map,
            "pr_to_wi_map": pr_to_wi_map,
            "pull_requests": sorted_prs,
            "pr_repositories": pr_repositories,
            "tagday_data": tagday_data,
            "storage_data": storage_data,
            "pipelines_data": pipelines_data,
            "stats": stats,
            "shift_summary_map": shift_summary_map,
            "last_week_activity": last_week_activity,
            "current_week_planned": current_week_planned,
            "team_motivation_data": team_motivation_data,
            "iteration_shifts": pre_shifts,
            "shift_impact_metrics": pre_shift_metrics,
            "milestone_categories": pre_milestone_cats,
        }

    def _apply_computed_cache_data(self, data):
        """Applies pre-computed cache datasets and emits all changed signals on the main GUI thread."""
        if not data:
            return
        self._repositories = data.get("repositories", [])
        self._work_items = data.get("work_items", [])
        self._work_items_map = data.get("work_items_map", {w["id"]: w for w in self._work_items})
        if "pr_to_wi_map" in data:
            self._pr_to_wi_map = data["pr_to_wi_map"]
        self._invalidate_work_items_cache()
        self._pull_requests = data.get("pull_requests", [])
        self._pr_repositories = data.get("pr_repositories", [])
        self._tagday_data = data.get("tagday_data", {})
        self._storage_data = data.get("storage_data", {})
        self._pipelines_data = data.get("pipelines_data", {})
        self._shift_summary_map = data.get("shift_summary_map", {})
        self._last_week_activity = data.get("last_week_activity", {})
        self._current_week_planned = data.get("current_week_planned", {})
        self._team_motivation_data = data.get("team_motivation_data", {})
        if "stats" in data:
            self._stats = data["stats"]

        self._cached_milestones = None
        self._cached_coming_milestones = None
        if "iteration_shifts" in data:
            self._cached_iteration_shifts = data["iteration_shifts"]
        if data.get("shift_impact_metrics") is not None:
            self._cached_shift_impact_metrics = data["shift_impact_metrics"]
        if "milestone_categories" in data:
            self._cached_milestone_categories = data["milestone_categories"]

        self._suppress_cache_invalidation = True
        try:
            self.repositoriesChanged.emit()
            self.workItemsChanged.emit()
            self.pullRequestsChanged.emit()
            self.statsChanged.emit()
            self.tagDayDataChanged.emit()
            self.storageDataChanged.emit()
            self.pipelinesDataChanged.emit()
            self.iterationShiftsChanged.emit()
            self.workloadMatrixChanged.emit()
            self.milestonesChanged.emit()
            self.teamMotivationChanged.emit()
        finally:
            self._suppress_cache_invalidation = False

    @Slot()
    def startup_load_async(self):
        """Deferred startup: loads all local cache data in a background thread after the GUI is shown."""
        logger.info("Starting initial data load from local cache...")

        def _work(worker):
            worker.log_message.emit("Loading and analyzing database cache in background...")
            data = self._compute_all_cache_data(worker=worker)
            worker.log_message.emit("Local database cache loaded successfully")
            return data

        self._run_worker(_work, "Loading local cache...")

    @Slot()
    def refresh_all_data(self):
        """Loads all data from local SQLite database."""
        if not self._cache_db:
            return

        self._is_pr_titles_patched = False
        try:
            data = self._compute_all_cache_data()
            self._apply_computed_cache_data(data)
        except Exception as e:
            logger.error(f"Error refreshing cache data: {e}", exc_info=True)
            self.logMessage.emit(f"Error loading database: {e}")

    # Async Operations
    @Slot()
    def sync_work_items_async(self):
        """Triggers direct TFS API WIQL sync for work items with real-time progress logging."""
        if self._is_busy:
            return
        self._ensure_file_cache_db()

        def _work(worker):
            worker.log_message.emit("Connecting to TFS API...")
            azHandler = devops_helper._getHandler()
            if not azHandler:
                raise RuntimeError("Failed to create Azure/TFS client. Check .env variables.")

            def _progress_cb(msg, current=0, total=0):
                worker.log_message.emit(msg)
                if total > 0:
                    worker.report_progress(int((current / total) * 100), msg)

            summary = azHandler.sync_work_items(
                self._cache_db,
                project_id=devops_helper.AZURE_PROJECT_ID,
                progress_callback=_progress_cb
            )
            return summary

        self._run_worker(_work, "Syncing work items...")

    @Slot()
    def sync_pull_requests_async(self):
        """Directly reconciles pull request statuses with TFS API (updates closed/abandoned PRs)."""
        if self._is_busy:
            return
        self._ensure_file_cache_db()

        def _work(worker):
            worker.log_message.emit("Connecting to TFS API for Pull Request reconciliation...")
            azHandler = devops_helper._getHandler()
            if not azHandler:
                raise RuntimeError("Failed to create Azure/TFS client. Check .env variables.")

            worker.log_message.emit("Reconciling active and new pull requests with TFS...")

            def _progress_cb(pct_or_msg, msg=""):
                if isinstance(pct_or_msg, int):
                    worker.report_progress(pct_or_msg, msg)
                    if msg:
                        worker.log_message.emit(msg)
                else:
                    worker.log_message.emit(str(pct_or_msg))

            summary = azHandler.sync_pull_requests(
                self._cache_db,
                project_id=devops_helper.AZURE_PROJECT_ID,
                progress_callback=_progress_cb,
                cancel_token=worker.is_cancelled
            )
            tags_synced = summary.get('tags_synced', 0)
            tag_msg = f", {tags_synced} tag references updated" if tags_synced > 0 else ""
            worker.log_message.emit(
                f"PR sync complete: {summary.get('synced', 0)} verified, "
                f"{summary.get('updated', 0)} status updated, {summary.get('new', 0)} new{tag_msg}, {summary.get('errors', 0)} errors"
            )
            return summary

        self._run_worker(_work, "Syncing pull requests...")

    @Slot()
    def sync_pipelines_async(self):
        """Directly synchronizes build pipeline definitions, recent build runs, and failure timelines with TFS."""
        if self._is_busy:
            return
        self._ensure_file_cache_db()

        def _work(worker):
            worker.log_message.emit("Connecting to TFS API for Build Pipelines synchronization...")
            azHandler = getattr(self, "_info_handler", None) or devops_helper._getHandler()
            if not azHandler:
                raise RuntimeError("Failed to create Azure/TFS client. Check .env variables or Settings.")

            project_id = devops_helper.AZURE_PROJECT_ID or getattr(self, "_project_id", "") or "default"
            worker.log_message.emit(f"Syncing build pipelines and recent executions for project '{project_id}'...")

            def _prog(msg, cur=0, tot=0):
                worker.log_message.emit(msg)
                if tot > 0:
                    worker.report_progress(int((cur / tot) * 100), msg)

            if hasattr(azHandler, "sync_pipelines_and_builds"):
                summary = azHandler.sync_pipelines_and_builds(
                    project_id,
                    cache_db=self._cache_db,
                    progress_callback=_prog,
                )
            else:
                pipes = azHandler.GetTFSPipelines(project_id)
                if pipes and self._cache_db:
                    self._cache_db.save_pipelines(project_id, pipes)
                summary = {"pipelines": pipes or [], "builds": [], "failed_builds": 0}

            p_cnt = len(summary.get("pipelines", []))
            b_cnt = len(summary.get("builds", []))
            f_cnt = summary.get("failed_builds", 0)
            worker.log_message.emit(
                f"Pipeline sync complete: {p_cnt} pipelines, {b_cnt} build runs ({f_cnt} problem builds analyzed)."
            )
            return summary

        self._run_worker(_work, "Syncing build pipelines...")

    @Slot()
    def sync_all_async(self):
        """Triggers full sync of repos, work items, and pull requests with live progress reporting."""
        if self._is_busy:
            return
        self._ensure_file_cache_db()

        def _work(worker):
            worker.log_message.emit("Checking Azure DevOps / TFS credentials...")
            azHandler = devops_helper._getHandler()
            if not azHandler:
                raise RuntimeError(
                    "Azure DevOps client could not be initialized: missing Server URL, PAT, or Project ID. "
                    "Please check your .env file or Settings view."
                )
            worker.log_message.emit("Starting full Azure DevOps sync (repositories, work items, pull requests)...")

            def _progress_cb(pct_or_msg, msg=""):
                if isinstance(pct_or_msg, int):
                    worker.report_progress(pct_or_msg, msg)
                    if msg:
                        worker.log_message.emit(msg)
                else:
                    worker.log_message.emit(str(pct_or_msg))

            devops_helper.sync(
                force_sync=True,
                progress_callback=_progress_cb,
                cancel_token=worker.is_cancelled,
                db_path=self._db_path,
                cache_db=self._cache_db,
            )
            return "Full synchronization finished successfully"

        self._run_worker(_work, "Running full sync...")


    def _build_storage_payload(self, artifacts):
        """Helper to build storage data metrics and group artifacts by repository with counts and sizes."""
        if not artifacts:
            return {
                "total_builds": 0, "total_artifacts": 0,
                "active_artifacts_count": 0, "deleted_artifacts_count": 0,
                "total_size_gb": "0.00", "active_size_gb": "0.00", "deleted_size_gb": "0.00",
                "artifacts_list": [],
                "artifacts_by_repo": []
            }

        import generate_artifacts_report
        metrics = generate_artifacts_report.calculate_metrics(artifacts)

        # Group artifacts by repository
        by_repo = {}
        for a in artifacts:
            # Format build date nicely (e.g. YYYY-MM-DD HH:MM)
            raw_date = a.get("finish_time") or a.get("start_time") or a.get("queue_time") or ""
            date_str = ""
            if raw_date:
                s = str(raw_date).replace("T", " ").replace("Z", "").strip()
                if "." in s:
                    s = s.split(".")[0]
                date_str = s[:16]  # e.g. "2026-09-25 14:30"
            a["build_date"] = date_str or "-"

            # Format requested_by / owner
            owner = a.get("requested_by") or ""
            a["owner"] = owner if owner else "System"

            # Clean branch name
            branch = a.get("source_branch") or ""
            a["branch_clean"] = branch.replace("refs/heads/", "") if branch else "-"

            # Size formatting
            s_mb = a.get("size_mb", 0.0) or 0.0
            a["size_mb_str"] = f"{s_mb:.2f} MB" if s_mb < 1024 else f"{s_mb / 1024:.2f} GB"

            rname = a.get("repo_name") or "Unknown Repo"
            if rname not in by_repo:
                by_repo[rname] = {
                    "repo_name": rname,
                    "builds": set(),
                    "artifacts_count": 0,
                    "active_count": 0,
                    "deleted_count": 0,
                    "total_size_bytes": 0,
                    "active_size_bytes": 0,
                    "deleted_size_bytes": 0,
                    "artifacts": []
                }
            grp = by_repo[rname]
            grp["builds"].add(a.get("build_id"))
            grp["artifacts_count"] += 1
            s_bytes = a.get("size_bytes", 0) or 0
            grp["total_size_bytes"] += s_bytes
            if a.get("is_deleted"):
                grp["deleted_count"] += 1
                grp["deleted_size_bytes"] += s_bytes
            else:
                grp["active_count"] += 1
                grp["active_size_bytes"] += s_bytes
            grp["artifacts"].append(a)

        repo_groups = []
        for r in by_repo.values():
            t_mb = round(r["total_size_bytes"] / (1024 * 1024), 2)
            act_mb = round(r["active_size_bytes"] / (1024 * 1024), 2)
            del_mb = round(r["deleted_size_bytes"] / (1024 * 1024), 2)
            if t_mb >= 1024:
                size_str = f"{t_mb / 1024:.2f} GB"
            else:
                size_str = f"{t_mb:.2f} MB"
            repo_groups.append({
                "repo_name": r["repo_name"],
                "builds_count": len(r["builds"]),
                "artifacts_count": r["artifacts_count"],
                "active_count": r["active_count"],
                "deleted_count": r["deleted_count"],
                "total_size_mb": t_mb,
                "active_size_mb": act_mb,
                "deleted_size_mb": del_mb,
                "total_size_str": size_str,
                "artifacts": r["artifacts"]
            })
        repo_groups.sort(key=lambda x: x["total_size_mb"], reverse=True)

        return {
            "total_builds": metrics.get("total_builds", 0),
            "total_artifacts": metrics.get("total_artifacts", 0),
            "active_artifacts_count": metrics.get("active_artifacts_count", 0),
            "deleted_artifacts_count": metrics.get("deleted_artifacts_count", 0),
            "total_size_gb": f"{metrics.get('total_size_gb', 0.0):.2f}",
            "active_size_gb": f"{metrics.get('active_size_gb', 0.0):.2f}",
            "deleted_size_gb": f"{metrics.get('deleted_size_gb', 0.0):.2f}",
            "artifacts_list": artifacts[:100],
            "artifacts_by_repo": repo_groups
        }

    @Slot()
    def load_interactive_reports(self, td_raw=None):
        """Loads and parses interactive report metrics and timelines directly from the SQLite database."""
        if not self._cache_db:
            return

        try:
            # 1. Tag Day Interactive Data
            self._pr_to_wi_map = utils.build_pr_to_work_items_map(self._cache_db)
            if td_raw is None:
                import generate_tagday_report
                td_raw = generate_tagday_report.load_tagday_data(self._cache_db, project_id=devops_helper.AZURE_PROJECT_ID)
            self._populate_tagday_data(td_raw)

            # 2. Build Artifacts & Storage Interactive Data
            import generate_artifacts_report
            artifacts = generate_artifacts_report.load_artifacts_data(self._cache_db)
            self._storage_data = self._build_storage_payload(artifacts)
            self.storageDataChanged.emit()

            # 3. Jenkins Build Pipelines Interactive Data
            try:
                import generate_pipelines_report
                self._pipelines_data = generate_pipelines_report.analyze_pipelines_health(
                    self._cache_db,
                    favorite_pipelines=getattr(self, "_favorite_pipelines", None),
                )
                pipe_sum = self._pipelines_data.get("summary", {})
                self._stats["pipelines_count"] = pipe_sum.get("total_pipelines", 0)
                self._stats["pipelines_healthy_count"] = pipe_sum.get("healthy_count", 0)
                self._stats["pipelines_failed_count"] = pipe_sum.get("failed_count", 0)
                self._stats["pipelines_unstable_count"] = pipe_sum.get("unstable_count", 0)
                self._stats["pipelines_problem_count"] = pipe_sum.get("problem_count", 0)
                self._stats["pipelines_health_pct"] = pipe_sum.get("overall_health_pct", 100)
                self._stats["pipelines_weather_icon"] = pipe_sum.get("overall_weather_icon", "☀️")
                self.pipelinesDataChanged.emit()
                self.statsChanged.emit()
            except Exception as pe:
                logger.debug(f"Could not load pipelines interactive data: {pe}")

            self.iterationShiftsChanged.emit()

        except Exception as e:
            logger.error(f"Error loading interactive reports data: {e}", exc_info=True)
            self.logMessage.emit(f"Error loading report metrics: {e}")

    def get_effective_reports_dir(self):
        """Returns the configured reports target folder, or reports folder by default."""
        if self._reports_dir and str(self._reports_dir).strip():
            return os.path.normpath(str(self._reports_dir).strip())
        if devops_helper.BASE_FOLDER and os.path.isabs(devops_helper.BASE_FOLDER) and devops_helper.BASE_FOLDER != os.getcwd():
            return os.path.normpath(devops_helper.BASE_FOLDER)
        return utils.get_reports_dir()

    @Slot(str)
    def setReportsDir(self, path):
        """Sets the configured target directory for reports and persists it per project."""
        clean_path = (path or "").strip()
        if clean_path:
            clean_path = os.path.normpath(clean_path)

        if self._cache_db:
            try:
                self._cache_db.set_config("REPORTS_DIR", clean_path)
                self._cache_db.set_config("reports_dir", clean_path)
            except Exception as e:
                logger.warning(f"Could not persist REPORTS_DIR to SQLite project_config: {e}")

        cfg = _load_user_settings() or {}
        proj_key = self._get_migration_project_key()
        if proj_key:
            by_proj = dict(cfg.get("reports_dir_by_project") or {}) if isinstance(cfg.get("reports_dir_by_project"), dict) else {}
            by_proj[proj_key] = clean_path
            cfg["reports_dir_by_project"] = by_proj
        else:
            cfg["reports_dir"] = clean_path
        _save_user_settings(cfg)

        self._reports_dir = clean_path
        devops_helper.BASE_FOLDER = clean_path if clean_path else utils.get_reports_dir()

        self.reportsDirChanged.emit()
        self.settingsChanged.emit()
        self.statsChanged.emit()

    @Slot(str)
    def set_reports_dir(self, path):
        """Snake_case alias for setReportsDir."""
        self.setReportsDir(path)

    @Slot(result=str)
    def browse_reports_dir(self):
        """Opens native directory picker dialog to select reports target directory."""
        try:
            from PySide6.QtWidgets import QFileDialog
            initial_dir = self.get_effective_reports_dir()
            chosen = QFileDialog.getExistingDirectory(
                None,
                "Select Reports Target & Baseline Directory",
                initial_dir
            )
            if chosen:
                norm = os.path.normpath(chosen)
                self.setReportsDir(norm)
                return norm
            return ""
        except Exception as e:
            logger.error(f"Error opening directory picker: {e}")
            return ""

    @Slot(result=str)
    def browseReportsDir(self):
        """CamelCase alias for browse_reports_dir."""
        return self.browse_reports_dir()

    @Slot()
    def open_reports_folder(self):
        """Opens the configured reports folder in Windows File Explorer."""
        folder = self.get_effective_reports_dir()
        if not os.path.exists(folder):
            try:
                os.makedirs(folder, exist_ok=True)
            except Exception:
                pass
        self.open_path_in_explorer(folder)

    @Slot()
    def open_db_folder(self):
        """Opens the folder containing the active database or current project in Windows File Explorer."""
        folder = os.path.dirname(os.path.abspath(self._db_path)) if self._db_path else self.get_effective_reports_dir()
        self.open_path_in_explorer(folder)

    @Slot()
    def generate_tagday_report_async(self):
        """Generates the Tag Day release report in background using a dedicated worker."""
        def _work(worker):
            worker.log_message.emit("Generating Tag Day release notes report...")
            reports_dir = self.get_effective_reports_dir()
            success = devops_helper.generate_tagday_report(
                db_path=self._db_path,
                output_path=os.path.join(reports_dir, devops_helper.TAGDAY_FILE_MD),
                project_id=devops_helper.AZURE_PROJECT_ID,
                reports_dir=reports_dir
            )
            if not success:
                raise RuntimeError("Tag Day report generation returned failure")
            worker.log_message.emit(f"Tag Day report generated successfully: {os.path.join(reports_dir, devops_helper.TAGDAY_FILE_MD)}")
            return "Tag Day report generated"

        return self._run_release_doc_worker(_work, "Generating Tag Day report...")

    @Slot()
    def generate_storage_report_async(self):
        """Generates the Build Artifact Storage report in background, syncing live data from TFS if connected."""
        if self._is_busy:
            return

        def _work(worker):
            # 1. Check if active TFS handler is available and sync live builds/artifacts
            azHandler = getattr(self, "_info_handler", None) or devops_helper._getHandler()
            project_id = devops_helper.AZURE_PROJECT_ID or getattr(self, "_project_id", "") or "default"

            if azHandler:
                worker.report_progress(5, f"Connecting to TFS ({devops_helper.AZURE_BASE_URL})...")
                worker.log_message.emit(f"Checking live build definitions and artifacts for project '{project_id}'...")
                try:
                    def _prog(msg, cur=0, tot=0):
                        worker.log_message.emit(msg)
                        if tot > 0:
                            pct = 5 + int((cur / tot) * 75)
                            worker.report_progress(pct, msg)

                    builds = azHandler.get_all_build_artifacts(
                        project_id,
                        cache_db=self._cache_db,
                        progress_callback=_prog
                    )
                    worker.log_message.emit(f"Successfully processed and cached {len(builds)} builds with artifacts from TFS.")
                except Exception as he:
                    logger.warning(f"Could not sync live builds/artifacts from TFS: {he}")
                    worker.log_message.emit(f"TFS sync notice: {he}. Proceeding with local cache...")

            # 2. Analyze storage & generate Markdown + CSV reports
            worker.report_progress(85, "Analyzing build artifacts and storage usage...")
            worker.log_message.emit("Analyzing build artifacts and storage usage footprint...")
            reports_dir = self.get_effective_reports_dir()
            md_path = os.path.join(reports_dir, devops_helper.BUILD_ARTIFACTS_MD)
            csv_path = os.path.join(reports_dir, devops_helper.BUILD_ARTIFACTS_CSV)
            success = devops_helper.generate_artifacts_report(
                db_path=self._db_path,
                md_path=md_path,
                csv_path=csv_path,
                reports_dir=reports_dir
            )
            if not success:
                raise RuntimeError("Storage report generation returned failure")

            worker.report_progress(100, "Storage report generated successfully")
            worker.log_message.emit(f"Storage report generated successfully: {md_path}")
            return "Storage report generated successfully"

        self._run_worker(_work, "Generating Storage report...")

    @Slot()
    def generate_revision_report_async(self):
        """Generates the Release Notes / REVISION.md report in background using a dedicated worker."""
        def _work(worker):
            worker.log_message.emit("Generating Release Notes (REVISION.md)...")
            reports_dir = self.get_effective_reports_dir()
            revision_md_path = os.path.join(reports_dir, devops_helper.REVISION_FILE_MD)
            success = devops_helper.generate_revision_report(
                db_path=self._db_path,
                revision_md_path=revision_md_path,
                reports_dir=reports_dir
            )
            if not success:
                raise RuntimeError("Revision report generation returned failure")
            worker.log_message.emit(f"Release Notes updated successfully: {revision_md_path}")
            return "Release Notes generated successfully"

        return self._run_release_doc_worker(_work, "Generating Release Notes...")

    @Slot()
    def open_revision_file(self):
        """Opens REVISION.md in default editor or viewer."""
        reports_dir = self.get_effective_reports_dir()
        path = os.path.join(reports_dir, devops_helper.REVISION_FILE_MD)
        if not os.path.exists(path):
            path = os.path.join(reports_dir, "doc", "04_Development", "REVISION.md")
        if not os.path.exists(path):
            path = os.path.join(os.getcwd(), "doc", "04_Development", "REVISION.md")
        if not os.path.exists(path):
            path = os.path.join(os.getcwd(), "REVISION.md")

        if os.path.exists(path):
            self.open_path_in_explorer(path)
        else:
            self.logMessage.emit(f"File does not exist: {path}. Please click 'Generate Release Notes' first.")

    @Slot()
    def open_revision_docx(self):
        """Opens REVISION.docx in Microsoft Word or default viewer."""
        reports_dir = self.get_effective_reports_dir()
        md_path = os.path.join(reports_dir, devops_helper.REVISION_FILE_MD)
        docx_path = os.path.splitext(md_path)[0] + ".docx"
        if not os.path.exists(docx_path):
            docx_path = os.path.join(os.getcwd(), "doc", "04_Development", "REVISION.docx")
        if not os.path.exists(docx_path):
            docx_path = os.path.join(os.getcwd(), "REVISION.docx")

        if os.path.exists(docx_path):
            self.open_path_in_explorer(docx_path)
        else:
            self.logMessage.emit(f"File does not exist: {docx_path}. Please click 'Generate Release Notes' first.")


    @Slot()
    def open_tagday_file(self):
        """Opens TAGDAY.md in default editor."""
        reports_dir = self.get_effective_reports_dir()
        path = os.path.join(reports_dir, devops_helper.TAGDAY_FILE_MD)
        if not os.path.exists(path):
            path = os.path.join(os.getcwd(), devops_helper.TAGDAY_FILE_MD)
        if os.path.exists(path):
            self.open_path_in_explorer(path)
        else:
            self.logMessage.emit(f"File does not exist: {path}")

    @Slot()
    def open_storage_report_file(self):
        """Opens generated storage report markdown in default editor."""
        reports_dir = self.get_effective_reports_dir()
        path = os.path.join(reports_dir, devops_helper.BUILD_ARTIFACTS_MD)
        if not os.path.exists(path):
            path = os.path.join(reports_dir, "doc", "04_Development", "test_report.md")
        if not os.path.exists(path):
            path = os.path.join(reports_dir, "test_report.md")
        if not os.path.exists(path):
            path = os.path.join(os.getcwd(), devops_helper.BUILD_ARTIFACTS_MD)
        if os.path.exists(path):
            self.open_path_in_explorer(path)
        else:
            self.logMessage.emit(f"File does not exist: {path}")

    @Slot()
    def generate_pipelines_report_async(self):
        """Generates the Jenkins-style Build Pipelines Health & Culprit report in background, syncing live builds from TFS if connected."""
        if self._is_busy:
            return

        def _work(worker):
            azHandler = getattr(self, "_info_handler", None) or devops_helper._getHandler()
            project_id = devops_helper.AZURE_PROJECT_ID or getattr(self, "_project_id", "") or "default"

            if azHandler and hasattr(azHandler, "sync_pipelines_and_builds"):
                worker.report_progress(10, f"Connecting to TFS ({devops_helper.AZURE_BASE_URL})...")
                worker.log_message.emit(f"Syncing build pipelines and recent executions for project '{project_id}'...")
                try:
                    def _prog(msg, cur=0, tot=0):
                        worker.log_message.emit(msg)
                        if tot > 0:
                            pct = 10 + int((cur / tot) * 65)
                            worker.report_progress(pct, msg)

                    sync_res = azHandler.sync_pipelines_and_builds(
                        project_id,
                        cache_db=self._cache_db,
                        progress_callback=_prog
                    )
                    worker.log_message.emit(
                        f"Synced {len(sync_res.get('pipelines', []))} pipelines and {len(sync_res.get('builds', []))} builds from TFS."
                    )
                except Exception as he:
                    logger.warning(f"Could not sync live pipelines/builds from TFS: {he}")
                    worker.log_message.emit(f"TFS sync notice: {he}. Proceeding with local cache...")

            worker.report_progress(80, "Analyzing pipeline stability (Jenkins Weather) & culprits...")
            worker.log_message.emit("Analyzing pipeline stability, Jenkins weather scores, and culprit hints...")
            reports_dir = self.get_effective_reports_dir()
            md_path = os.path.join(reports_dir, devops_helper.BUILD_PIPELINES_MD)
            csv_path = os.path.join(reports_dir, devops_helper.BUILD_PIPELINES_CSV)
            report_data = devops_helper.generate_pipelines_report(
                db_path=self._db_path,
                md_path=md_path,
                csv_path=csv_path,
                reports_dir=reports_dir
            )
            if not report_data:
                raise RuntimeError("Build Pipelines report generation returned empty result")

            worker.report_progress(100, "Build Pipelines report generated successfully")
            worker.log_message.emit(f"Build Pipelines report generated successfully: {md_path}")
            return "Build Pipelines report generated successfully"

        self._run_worker(_work, "Generating Build Pipelines report...")

    @Slot()
    def open_pipelines_report_file(self):
        """Opens generated BUILD_PIPELINES.md report in default editor."""
        reports_dir = self.get_effective_reports_dir()
        path = os.path.join(reports_dir, devops_helper.BUILD_PIPELINES_MD)
        if not os.path.exists(path):
            path = os.path.join(os.getcwd(), devops_helper.BUILD_PIPELINES_MD)
        if os.path.exists(path):
            self.open_path_in_explorer(path)
        else:
            self.logMessage.emit(f"File does not exist: {path}. Please click 'Generate Pipelines Report' first.")

    @Slot()
    def open_pipelines_csv_file(self):
        """Opens generated BUILD_PIPELINES.csv report in default spreadsheet viewer."""
        reports_dir = self.get_effective_reports_dir()
        path = os.path.join(reports_dir, devops_helper.BUILD_PIPELINES_CSV)
        if not os.path.exists(path):
            path = os.path.join(os.getcwd(), devops_helper.BUILD_PIPELINES_CSV)
        if os.path.exists(path):
            self.open_path_in_explorer(path)
        else:
            self.logMessage.emit(f"File does not exist: {path}. Please click 'Generate Pipelines Report' first.")

    @Slot(str, result=str)
    @Slot(str, str, result=str)
    def propose_next_tag(self, latest_tag, bump="patch"):
        """Calculates and returns the proposed next release tag string using weekly <YYWW> format."""
        try:
            return utils.propose_next_tag(latest_tag, bump=bump)
        except Exception as e:
            logger.warning(f"Error calculating proposed tag for {latest_tag}: {e}")
            return "v01.00.0000"

    @Slot(str, result=str)
    @Slot(str, str, result=str)
    def propose_repo_tag(self, repo_name, bump="patch"):
        """Finds latest tag for a repository and returns its proposed next tag."""
        latest_tag = "-"
        if self._tagday_data and "repos_summary" in self._tagday_data:
            for r in self._tagday_data["repos_summary"]:
                if r.get("name") == repo_name or r.get("id") == repo_name:
                    latest_tag = r.get("latest_tag") or "-"
                    break
        if latest_tag == "-":
            for r in self._repositories:
                if r.get("name") == repo_name or r.get("id") == repo_name:
                    latest_tag = r.get("latest_stable_tag") or r.get("latest_unstable_tag") or "-"
                    break
        return utils.propose_next_tag(latest_tag, bump=bump)

    @Slot(str, result=list)
    def get_repo_branches(self, repo_name):
        """Returns list of branch names for a repository, prioritizing 'dev' and default branches."""
        branches = []
        if self._cache_db:
            try:
                with self._cache_db._connection() as conn:
                    r_row = conn.execute("SELECT id, default_branch FROM repositories WHERE name = ? OR id = ?", (repo_name, repo_name)).fetchone()
                    if r_row:
                        repo_id = r_row["id"]
                        b_rows = conn.execute("SELECT name FROM branches WHERE repo_id = ? ORDER BY name ASC", (repo_id,)).fetchall()
                        for b in b_rows:
                            b_clean = b["name"].replace("refs/heads/", "")
                            if b_clean not in branches:
                                branches.append(b_clean)
            except Exception as e:
                logger.debug(f"Error querying branches for {repo_name}: {e}")

        if not branches:
            branches = ["dev", "main", "master", "develop"]
        else:
            dev_variants = [b for b in branches if b.lower() in ("dev", "develop", "development")]
            other_branches = [b for b in branches if b not in dev_variants]
            if not dev_variants:
                dev_variants = ["dev"]
            branches = dev_variants + other_branches

        return branches

    @Slot(str, str)
    @Slot(str, str, str)
    @Slot(str, str, str, str)
    def create_tag_async(self, repo_name_or_id, tag_name, branch_name="dev", message=""):
        """
        Creates a Git tag on the specified branch (default 'dev') in TFS / Azure DevOps in background
        using a dedicated worker independent of the main busy/sync worker.
        """
        if getattr(self, "_is_tagging", False):
            return

        def _work(worker):
            target_branch = branch_name or "dev"
            worker.log_message.emit(
                f"Connecting to Azure DevOps to tag branch '{target_branch}' on repository '{repo_name_or_id}' with tag '{tag_name}'..."
            )
            azHandler = getattr(self, "_info_handler", None) or devops_helper._getHandler()
            if not azHandler:
                raise RuntimeError(
                    "Azure DevOps client could not be initialized: missing Server URL, PAT, or Project ID."
                )

            project_id = getattr(self, "_project_id", None) or devops_helper.AZURE_PROJECT_ID or getattr(self, "selectedProject", "")
            res = azHandler.create_repository_tag(
                project_id=project_id,
                repo_id_or_name=repo_name_or_id,
                tag_name=tag_name,
                branch_name=target_branch,
                message=message,
                cache_db=self._cache_db,
                fast_cache_update=True,
            )

            actual_repo = res.get("repo_name", repo_name_or_id)
            actual_tag = res.get("tag_name", tag_name)
            cid = res.get("commit_id", "")[:8]
            success_msg = f"Successfully created tag '{actual_tag}' on repository '{actual_repo}' (branch '{res.get('branch_name', target_branch)}', commit {cid})"
            worker.log_message.emit(success_msg)
            logger.info(success_msg)

            td_raw = None
            if self._cache_db:
                try:
                    import generate_tagday_report
                    td_raw = generate_tagday_report.load_tagday_data(self._cache_db, project_id=project_id)
                except Exception as td_err:
                    logger.debug("Could not precompute TagDay data after tag creation: %s", td_err)

            return {
                "_skip_full_refresh": True,
                "message": success_msg,
                "repo_id": res.get("repo_id", ""),
                "repo_name": actual_repo,
                "tag_name": actual_tag,
                "branch_name": res.get("branch_name", target_branch),
                "commit_id": res.get("commit_id", ""),
                "td_raw": td_raw,
            }

        def _on_success(result):
            result_msg = result.get("message", "") if isinstance(result, dict) else str(result)
            if isinstance(result, dict):
                if result.get("td_raw"):
                    self._populate_tagday_data(result["td_raw"])

                actual_repo = result.get("repo_name") or repo_name_or_id
                actual_repo_id = result.get("repo_id") or ""
                actual_tag = result.get("tag_name") or tag_name
                if actual_tag and self._repositories:
                    sem = utils.parse_semver_tuple(actual_tag)
                    is_unstable = (sem != (0, 0, 0)) and bool(sem[1] % 2)
                    target_keys = {
                        str(k).strip().lower()
                        for k in (repo_name_or_id, actual_repo, actual_repo_id)
                        if k
                    }
                    updated_repos = False
                    for repo_entry in self._repositories:
                        entry_name = str(repo_entry.get("name") or "").strip().lower()
                        entry_id = str(repo_entry.get("id") or "").strip().lower()
                        if entry_name in target_keys or entry_id in target_keys:
                            repo_entry["latest_tag"] = actual_tag
                            if is_unstable:
                                repo_entry["latest_unstable_tag"] = actual_tag
                                repo_entry["unstable_tag"] = actual_tag
                            else:
                                repo_entry["latest_stable_tag"] = actual_tag
                                repo_entry["stable_tag"] = actual_tag
                            updated_repos = True
                            break
                    if updated_repos:
                        self.repositoriesChanged.emit()

            self.logMessage.emit(f"✅ {result_msg}")
            self.tagCreated.emit(str(repo_name_or_id), str(tag_name), True, str(result_msg))

        def _on_error(err_msg):
            self.logMessage.emit(f"❌ Failed to create tag '{tag_name}' on '{repo_name_or_id}': {err_msg}")
            self.tagCreated.emit(str(repo_name_or_id), str(tag_name), False, str(err_msg))

        def _on_tag_finished(success, result):
            self._is_tagging = False
            self._tag_worker = None
            self.isTaggingChanged.emit()
            if success:
                try:
                    _on_success(result)
                except Exception as exc:
                    logger.error(f"Error in create_tag_async on_success callback: {exc}")
            else:
                err_msg = str(result or "Unknown error")
                logger.error(f"[FAILED] Tagging failed: {err_msg}")
                try:
                    _on_error(err_msg)
                except Exception as exc:
                    logger.error(f"Error in create_tag_async on_error callback: {exc}")

        self._is_tagging = True
        self.isTaggingChanged.emit()

        worker = TaskWorker(_work)
        self._tag_worker = worker
        worker.log_message.connect(self._on_worker_log)
        worker.finished_task.connect(_on_tag_finished)
        worker.start()
        return worker

    @Slot(int, result=dict)
    @Slot(int, str, str, bool, bool, bool, str, int, str, bool, result="QVariantMap")
    @Slot(int, str, str, bool, bool, bool, str, int, str, result="QVariantMap")
    @Slot(result="QVariantMap")
    def getCurrentDateInfo(self):
        """
        Returns current calendar date, ISO week, and formatted sprint name metadata.
        """
        today_obj = date.today()
        curr_y, curr_w, curr_wd = today_obj.isocalendar()
        curr_date_str = today_obj.strftime("%Y-%m-%d")
        curr_date_label = today_obj.strftime("%a, %b %d, %Y")
        curr_date_full = today_obj.strftime("%A, %B %d, %Y")
        curr_sprint_name = f"week-{str(curr_y)[-2:]}{curr_w:02d}"
        curr_sprint_label = utils.format_sprint_range_label(curr_y, curr_w)
        return {
            "current_date": curr_date_str,
            "current_date_label": curr_date_label,
            "current_date_full": curr_date_full,
            "current_year": curr_y,
            "current_week": curr_w,
            "current_weekday": curr_wd,
            "current_sprint_name": curr_sprint_name,
            "current_sprint_label": curr_sprint_label,
        }

    @Slot(int, str, str, bool, bool, bool, str, int, str, bool, result="QVariantMap")
    @Slot(int, str, str, bool, bool, bool, str, int, str, result="QVariantMap")
    @Slot(int, str, str, bool, bool, bool, str, int, result="QVariantMap")
    @Slot(int, str, str, bool, bool, bool, str, result="QVariantMap")
    @Slot(int, str, str, bool, bool, bool, result="QVariantMap")
    @Slot(int, str, str, bool, bool, bool, str, int, str, bool, bool, result="QVariantMap")
    @Slot(int, str, str, bool, bool, bool, str, int, str, bool, result="QVariantMap")
    @Slot(int, str, str, bool, bool, bool, str, int, str, result="QVariantMap")
    @Slot(int, str, str, bool, bool, bool, str, int, result="QVariantMap")
    @Slot(int, str, str, bool, bool, bool, str, result="QVariantMap")
    @Slot(int, str, str, bool, bool, bool, result="QVariantMap")
    @Slot(int, str, str, bool, bool, result="QVariantMap")
    @Slot(int, str, str, result="QVariantMap")
    @Slot(int, str, result="QVariantMap")
    @Slot(int, result="QVariantMap")
    @Slot(result="QVariantMap")
    def getWorkloadMatrix(
        self,
        horizon_weeks: int = 8,
        filter_level1: str = "ALL",
        filter_level2: str = "ALL",
        prio1_only: bool = False,
        grouped_only: bool = False,
        hide_closed: bool = False,
        search_query: str = "",
        lookback_weeks: int = 0,
        filter_milestone: str = "ALL",
        overdue_only: bool = False,
        waiting_tasks_only: bool = False,
    ):
        """
        Computes the interactive capacity and workload matrix for team members across
        the given horizon of weekly iterations (4, 8, or 12 weeks), filtered by
        Level 1, Level 2, priority, grouping, completion status, search query, milestone,
        or waiting on unfinished subtasks.
        lookback_weeks > 0 shifts the window into the past so historic sprints are shown.
        """
        # Current date and ISO week determination
        today_obj = date.today()
        curr_y, curr_w, curr_wd = today_obj.isocalendar()
        curr_date_str = today_obj.strftime("%Y-%m-%d")
        curr_date_label = today_obj.strftime("%a, %b %d, %Y")
        curr_date_full = today_obj.strftime("%A, %B %d, %Y")
        curr_sprint_name = f"week-{str(curr_y)[-2:]}{curr_w:02d}"
        curr_sprint_label = utils.format_sprint_range_label(curr_y, curr_w)

        if horizon_weeks <= 0:
            horizon_weeks = 8
        lookback_weeks = max(0, int(lookback_weeks or 0))

        # Anchor window: Default view (lookback_weeks=0) starts with the previous week (curr_w - 1)
        # and contains the current week (curr_w).
        # Shifting lookback_weeks > 0 navigates further back into history.
        curr_monday = date.fromisocalendar(curr_y, curr_w, 1)
        base_start_monday = curr_monday - timedelta(weeks=1)
        start_monday = base_start_monday - timedelta(weeks=lookback_weeks)

        # Collect project sprint metadata to assist navigation
        all_sprint_weeks = {}
        total_all_sprint_items = 0
        for wi in self._work_items:
            if wi.get("deleted"):
                continue
            t_low = (wi.get("type") or "").lower()
            if t_low in ("epic", "feature"):
                continue
            s_name = wi.get("sprint_week_name")
            if not s_name:
                _, _, s_name = utils.parse_sprint_week(wi.get("iteration_name") or wi.get("iteration_path") or "")
            if s_name:
                sy, sw, _ = utils.parse_sprint_week(s_name)
                if sy and sw:
                    all_sprint_weeks[(sy, sw)] = all_sprint_weeks.get((sy, sw), 0) + 1
                    total_all_sprint_items += 1

        latest_active_sprint_name = ""
        latest_active_sprint_label = ""
        suggested_lookback_offset = 0
        if all_sprint_weeks:
            max_s_key = max(all_sprint_weeks.keys())
            max_y, max_w = max_s_key
            latest_active_sprint_name = f"week-{str(max_y)[-2:]}{max_w:02d}"
            latest_active_sprint_label = f"W{max_w:02d}"
            latest_monday = date.fromisocalendar(max_y, max_w, 1)
            target_start = latest_monday - timedelta(weeks=max(0, horizon_weeks - 2))
            diff_w = int(round((base_start_monday - target_start).days / 7.0))
            suggested_lookback_offset = max(0, diff_w)

        adv_iters = utils.generate_weekly_iterations_advance(
            start_date_or_week=start_monday,
            weeks_count=horizon_weeks
        )
        target_sprints = [(it["year"], it["week"], it["sprint_name"]) for it in adv_iters]

        # Load configured milestones for sprint header and work item alignment
        all_milestones = self.get_milestones()
        milestones_by_date = {m.get("target_date"): m for m in all_milestones if m.get("target_date")}

        sprint_columns = []
        for y, w, s_name in target_sprints:
            s_d, e_d, start_str, end_str = utils.get_sprint_date_range(y, w)
            lbl = utils.format_sprint_range_label(y, w)
            is_cur = (y, w) == (curr_y, curr_w)
            is_past = (y, w) < (curr_y, curr_w)
            is_future = (y, w) > (curr_y, curr_w)
            day_prog = round(min(1.0, max(0.0, curr_wd / 5.0)), 2) if is_cur else (1.0 if is_past else 0.0)

            col_milestones = []
            for m in all_milestones:
                m_start = (m.get("target_date") or m.get("start_date") or "").split("T")[0].split(" ")[0].strip()
                m_end = (m.get("end_date") or m_start).split("T")[0].split(" ")[0].strip()
                in_col = False
                if start_str and end_str and m_start and m_end:
                    if m_start <= end_str and m_end >= start_str:
                        in_col = True
                if not in_col and m_start:
                    try:
                        s_obj = datetime.strptime(m_start, "%Y-%m-%d").date()
                        sy, sw, _ = s_obj.isocalendar()
                        e_obj = datetime.strptime(m_end, "%Y-%m-%d").date()
                        ey, ew, _ = e_obj.isocalendar()
                        if (sy, sw) <= (y, w) <= (ey, ew):
                            in_col = True
                    except Exception:
                        pass
                if not in_col and m_start:
                    sy, sw, _ = utils.parse_sprint_week(m_start)
                    ey, ew, _ = utils.parse_sprint_week(m_end)
                    if sy and ey and (sy, sw) <= (y, w) <= (ey, ew):
                        in_col = True
                    elif sy and (sy, sw) == (y, w):
                        in_col = True
                if in_col:
                    col_milestones.append(m)

            sprint_columns.append({
                "sprint_name": s_name,
                "label": lbl,
                "short_label": f"W{w:02d}",
                "start_date": start_str,
                "end_date": end_str,
                "year": y,
                "week": w,
                "is_current": is_cur,
                "is_past": is_past,
                "is_future": is_future,
                "day_progress": day_prog,
                "milestones": col_milestones,
                "milestone_count": len(col_milestones),
            })

        target_sprint_names = [col["sprint_name"] for col in sprint_columns]

        # Group work items by assignee and sprint
        assignees_data = {}
        assignee_stats = {}

        total_matrix_items = 0
        total_matrix_stories = 0
        total_matrix_bugs = 0
        total_matrix_tasks = 0
        total_matrix_overdue = 0
        total_tasks_not_started = 0
        total_tasks_active = 0
        total_tasks_closed = 0
        total_not_started = 0
        total_active = 0
        total_completed = 0

        f_l1_raw = (filter_level1 or "ALL").strip()
        f_l2_raw = (filter_level2 or "ALL").strip()
        f_m_raw = (filter_milestone or "ALL").strip()
        sq_raw = (search_query or "").strip().lower()

        for wi in self._work_items:
            if wi.get("deleted"):
                continue
            t_lower = (wi.get("type") or "").lower()
            if t_lower in ("epic", "feature"):
                continue

            wi_sprint = wi.get("sprint_week_name")
            if not wi_sprint:
                _, _, wi_sprint = utils.parse_sprint_week(wi.get("iteration_name") or wi.get("iteration_path") or "")

            if not wi_sprint or wi_sprint not in target_sprint_names:
                continue

            is_story = t_lower in ("requirement", "user story", "story", "product backlog item")
            is_bug = t_lower in ("bug", "defect", "problem")
            is_task = t_lower in ("task",)
            is_done = wi.get("state", "").lower() in ("closed", "done", "resolved", "completed", "cut")
            wi_urgency = wi.get("urgency_status")
            if not wi_urgency:
                deadline_val = wi.get("deadline_str") or wi.get("target_date")
                urg_calc = utils.calculate_deadline_urgency(deadline_val, is_done)
                wi_urgency = urg_calc.get("status")
            is_overdue = (wi_urgency == "overdue")

            # --- Filter Criteria Evaluation ---
            # 0. Overdue Deadlines Filter
            if overdue_only and not is_overdue:
                continue
            # 1. Level 1 Filter (Exact, Substring, or Ungrouped / Without [<NR>] Syntax)
            if f_l1_raw and f_l1_raw.upper() != "ALL":
                f1_upper = f_l1_raw.upper()
                if (
                    f1_upper in ("UNGROUPED", "[ UNGROUPED ]", "WITHOUT [<NR>] SYNTAX", "[ WITHOUT [<NR>] SYNTAX ]", "NO_PBS", "WITHOUT_SYNTAX", "NO PBS", "!PBS", "NO [<NR>]", "!SYNTAX", "NON_PBS")
                    or "WITHOUT" in f1_upper
                    or "NO PBS" in f1_upper
                    or "NO_PBS" in f1_upper
                    or "!PBS" in f1_upper
                    or "UNGROUPED" in f1_upper
                ):
                    if wi.get("level1_pbs"):
                        continue
                else:
                    l1_target = f_l1_raw.lower()
                    l1_disp = (wi.get("level1_display") or "").lower()
                    l1_title = (wi.get("level1_title") or "").lower()
                    l1_pbs = (wi.get("level1_pbs") or "").lower()
                    l1_name = (wi.get("level1_name") or "").lower()
                    if (l1_target not in l1_disp) and (l1_target not in l1_title) and (l1_target not in l1_pbs) and (l1_target not in l1_name):
                        continue

            # 2. Level 2 Filter (Exact, Substring, or Ungrouped / Without [<NR>] Syntax)
            if f_l2_raw and f_l2_raw.upper() != "ALL":
                f2_upper = f_l2_raw.upper()
                if (
                    f2_upper in ("UNGROUPED", "[ UNGROUPED ]", "WITHOUT [<NR>] SYNTAX", "[ WITHOUT [<NR>] SYNTAX ]", "NO_PBS", "WITHOUT_SYNTAX", "NO PBS", "!PBS", "NO [<NR>]", "!SYNTAX", "NON_PBS")
                    or "WITHOUT" in f2_upper
                    or "NO PBS" in f2_upper
                    or "NO_PBS" in f2_upper
                    or "!PBS" in f2_upper
                    or "UNGROUPED" in f2_upper
                ):
                    if wi.get("level2_pbs"):
                        continue
                else:
                    l2_target = f_l2_raw.lower()
                    l2_disp = (wi.get("level2_display") or "").lower()
                    l2_title = (wi.get("level2_title") or "").lower()
                    l2_pbs = (wi.get("level2_pbs") or "").lower()
                    l2_name = (wi.get("level2_name") or "").lower()
                    if (l2_target not in l2_disp) and (l2_target not in l2_title) and (l2_target not in l2_pbs) and (l2_target not in l2_name):
                        continue

            # 3. Prio 1 Focus Filter
            if prio1_only and not wi.get("is_prio1"):
                continue

            # 4. PBS Grouped Only Filter
            if grouped_only and not wi.get("is_grouped"):
                continue

            # 5. Hide Closed Tasks Filter
            if hide_closed and is_done:
                continue

            matched_m = utils.match_work_item_to_milestone(wi, all_milestones, milestones_by_date)
            has_ms = bool(wi.get("has_milestone") or matched_m)
            m_name = (wi.get("milestone_name") or wi.get("effective_milestone_name") or (matched_m.get("name") if matched_m else "")).strip()
            m_cat = (wi.get("milestone_category") or (matched_m.get("category_name") if matched_m else "")).strip()

            # 6. Milestone Filter
            if f_m_raw and f_m_raw.upper() != "ALL":
                f_m_upper = f_m_raw.upper()
                if f_m_upper in ("PLANNED", "WITH_MILESTONE", "HAS_MILESTONE"):
                    if not has_ms:
                        continue
                elif f_m_upper in ("UNPLANNED", "NO_MILESTONE", "WITHOUT_MILESTONE"):
                    if has_ms:
                        continue
                else:
                    target_m = f_m_raw.lower()
                    target_tags_lower = [t.lower() for t in (wi.get("target_tags") or [])]
                    raw_tags_lower = (wi.get("tags") or "").lower()
                    matches_m = (
                        (target_m in m_name.lower())
                        or (target_m in m_cat.lower())
                        or any(target_m in tt for tt in target_tags_lower)
                        or (f"target:{target_m}" in raw_tags_lower)
                        or (target_m in raw_tags_lower)
                    )
                    if not matches_m:
                        continue

            assignee = (wi.get("assigned_to") or "Unassigned").strip()

            # 7. Search Query Filter
            if sq_raw:
                stext = wi.get("_search_text")
                if stext is not None:
                    matches_search = sq_raw in stext
                else:
                    matches_search = (
                        sq_raw in assignee.lower()
                        or sq_raw in (wi.get("title") or "").lower()
                        or sq_raw in str(wi.get("id") or "")
                        or sq_raw in (wi.get("type") or "").lower()
                        or sq_raw in (wi.get("prio_tag") or "").lower()
                        or sq_raw in (wi.get("tags") or "").lower()
                        or sq_raw in m_name.lower()
                        or sq_raw in m_cat.lower()
                    )
                if not matches_search:
                    continue

            def _categorize_state(st_str):
                s = (st_str or "").lower().strip()
                if s in ("closed", "done", "resolved", "completed", "cut", "removed"):
                    return "closed"
                elif s in ("active", "in progress", "in_progress", "doing", "committed", "in development", "in review", "investigating", "testing"):
                    return "active"
                else:
                    return "not_started"

            state_cat = _categorize_state(wi.get("state"))

            if assignee not in assignees_data:
                assignees_data[assignee] = {s_name: [] for s_name in target_sprint_names}
                assignee_stats[assignee] = {
                    "total": 0, "stories": 0, "bugs": 0, "tasks": 0, "overdue": 0, "completed": 0,
                    "tasks_not_started": 0, "tasks_active": 0, "tasks_closed": 0,
                    "total_not_started": 0, "total_active": 0, "total_closed": 0
                }

            item_info = {
                "id": wi.get("id"),
                "title": wi.get("title") or f"#{wi.get('id')}",
                "type": wi.get("type") or "Task",
                "state": wi.get("state") or "Active",
                "state_category": state_cat,
                "assigned_to": assignee,
                "parent_id": wi.get("parent_id"),
                "sprint_name": wi_sprint,
                "deadline_str": wi.get("deadline_str") or wi.get("target_date") or "",
                "milestone_name": matched_m.get("name", "") if matched_m else "",
                "milestone_icon": matched_m.get("category_icon", "") if matched_m else "",
                "milestone_color": matched_m.get("category_color", "") if matched_m else "",
                "milestone_bg": matched_m.get("category_bg_color", "") if matched_m else "",
                "milestone_category": matched_m.get("category_name", "") if matched_m else "",
                "tags": wi.get("tags", ""),
                "tag_list": wi.get("tag_list", []),
                "target_tags": wi.get("target_tags", []),
                "urgency_status": wi.get("urgency_status", "none"),
                "urgency_badge": wi.get("urgency_badge", "—"),
                "urgency_color": wi.get("urgency_color", "#8b949e"),
                "tfs_url": wi.get("tfs_url", ""),
                "iteration_path": wi.get("iteration_path", ""),
                "shift_count": wi.get("shift_count", 0),
                "total_delayed_weeks": wi.get("total_delayed_weeks", 0),
                "shift_badge": wi.get("shift_badge", ""),
                "level": wi.get("level", 4),
                "level1_id": wi.get("level1_id"),
                "level1_title": wi.get("level1_title", ""),
                "level1_pbs": wi.get("level1_pbs", ""),
                "level1_name": wi.get("level1_name", ""),
                "level1_display": wi.get("level1_display", ""),
                "level2_id": wi.get("level2_id"),
                "level2_title": wi.get("level2_title", ""),
                "level2_pbs": wi.get("level2_pbs", ""),
                "level2_name": wi.get("level2_name", ""),
                "level2_display": wi.get("level2_display", ""),
                "is_grouped": wi.get("is_grouped", False),
                "grouping_status": wi.get("grouping_status", "ungrouped"),
                "is_prio1": wi.get("is_prio1", False),
                "prio_category": wi.get("prio_category", "standard"),
                "prio_type": wi.get("prio_type", ""),
                "prio_number": wi.get("prio_number", ""),
                "prio_tag": wi.get("prio_tag", ""),
                "prio_badge": wi.get("prio_badge", ""),
                "is_done": is_done,
                "is_story": is_story,
                "is_bug": is_bug,
                "is_task": is_task,
            }

            assignees_data[assignee][wi_sprint].append(item_info)

            # Update stats
            st = assignee_stats[assignee]
            st["total"] += 1
            if is_story:
                st["stories"] += 1
            elif is_bug:
                st["bugs"] += 1
            elif is_task:
                st["tasks"] += 1
                if state_cat == "not_started":
                    st["tasks_not_started"] += 1
                elif state_cat == "active":
                    st["tasks_active"] += 1
                elif state_cat == "closed":
                    st["tasks_closed"] += 1

            if state_cat == "not_started":
                st["total_not_started"] += 1
            elif state_cat == "active":
                st["total_active"] += 1
            elif state_cat == "closed":
                st["total_closed"] += 1

            if is_overdue:
                st["overdue"] += 1
            if is_done:
                st["completed"] += 1

            total_matrix_items += 1
            if is_story:
                total_matrix_stories += 1
            elif is_bug:
                total_matrix_bugs += 1
            elif is_task:
                total_matrix_tasks += 1
                if state_cat == "not_started":
                    total_tasks_not_started += 1
                elif state_cat == "active":
                    total_tasks_active += 1
                elif state_cat == "closed":
                    total_tasks_closed += 1

            if state_cat == "not_started":
                total_not_started += 1
            elif state_cat == "active":
                total_active += 1
            elif state_cat == "closed":
                total_completed += 1

            if is_overdue:
                total_matrix_overdue += 1

        all_wis_by_id = {wi["id"]: wi for wi in self._work_items if not wi.get("deleted")}

        # Index children by parent_id
        children_by_parent = {}
        for wi in self._work_items:
            if wi.get("deleted"):
                continue
            p_id = wi.get("parent_id")
            if p_id:
                if p_id not in children_by_parent:
                    children_by_parent[p_id] = []
                children_by_parent[p_id].append(wi)

        assignee_rows = []
        for assignee, sprints_map in sorted(assignees_data.items(), key=lambda x: assignee_stats[x[0]]["total"], reverse=True):
            cells = []
            for col in sprint_columns:
                s_name = col["sprint_name"]
                items = sprints_map.get(s_name, [])
                st_count = sum(1 for it in items if it["is_story"])
                bg_count = sum(1 for it in items if it["is_bug"])
                tk_count = sum(1 for it in items if it["is_task"])
                od_count = sum(1 for it in items if it["urgency_status"] == "overdue")
                cp_count = sum(1 for it in items if it["is_done"])

                tk_not_started = sum(1 for it in items if it["is_task"] and it.get("state_category") == "not_started")
                tk_active = sum(1 for it in items if it["is_task"] and it.get("state_category") == "active")
                tk_closed = sum(1 for it in items if it["is_task"] and it.get("state_category") == "closed")

                all_not_started = sum(1 for it in items if it.get("state_category") == "not_started")
                all_active = sum(1 for it in items if it.get("state_category") == "active")

                # Group items by parent containers
                grouped = self._group_items_into_containers(
                    items, all_wis_by_id, bug_mode=self._bug_hierarchy_mode,
                    milestones_by_date=milestones_by_date, all_milestones=all_milestones,
                    children_by_parent=children_by_parent, cell_assignee=assignee, sprint_name=s_name,
                    waiting_tasks_only=waiting_tasks_only
                )

                if waiting_tasks_only:
                    cell_grouped_items = []
                    for c in grouped:
                        if c.get("id") != 0:
                            cell_grouped_items.append(c)
                        cell_grouped_items.extend(c.get("tasks", []))
                    st_count = sum(1 for it in cell_grouped_items if it.get("is_story", False) or (it.get("type", "").lower() in ("requirement", "user story", "story", "product backlog item")))
                    bg_count = sum(1 for it in cell_grouped_items if it.get("is_bug", False) or (it.get("type", "").lower() in ("bug", "defect", "problem")))
                    tk_count = sum(1 for it in cell_grouped_items if it.get("is_task", False) or (it.get("type", "").lower() in ("task", "subtask")))
                    cell_total = len(grouped)
                else:
                    cell_total = len(items)

                tk_closed_percent = round((tk_closed / max(1, tk_count)) * 100) if tk_count > 0 else 0

                cells.append({
                    "assignee": assignee,
                    "sprint_name": s_name,
                    "is_current": col.get("is_current", False),
                    "is_past": col.get("is_past", False),
                    "is_future": col.get("is_future", False),
                    "total_count": cell_total,
                    "stories_count": st_count,
                    "bugs_count": bg_count,
                    "tasks_count": tk_count,
                    "tasks_not_started_count": tk_not_started,
                    "tasks_active_count": tk_active,
                    "tasks_closed_count": tk_closed,
                    "tasks_closed_percent": tk_closed_percent,
                    "not_started_count": all_not_started,
                    "active_count": all_active,
                    "overdue_count": od_count,
                    "completed_count": cp_count,
                    "items": sorted(items, key=lambda x: x["id"], reverse=True),
                    "grouped_containers": grouped,
                    "container_count": len(grouped),
                })

            parts = [p for p in assignee.replace(".", " ").replace("_", " ").split() if p]
            initials = "".join([p[0].upper() for p in parts[:2]]) if parts else "U"

            st = assignee_stats[assignee]
            st["tasks_closed_percent"] = round((st["tasks_closed"] / max(1, st["tasks"])) * 100) if st["tasks"] > 0 else 0

            assignee_rows.append({
                "assignee": assignee,
                "initials": initials,
                "stats": st,
                "cells": cells,
            })

        column_totals = []
        for col in sprint_columns:
            s_name = col["sprint_name"]
            c_items = []
            for a_name, s_map in assignees_data.items():
                c_items.extend(s_map.get(s_name, []))
            c_tk_count = sum(1 for it in c_items if it["is_task"])
            c_tk_closed = sum(1 for it in c_items if it["is_task"] and it.get("state_category") == "closed")
            c_tk_closed_pct = round((c_tk_closed / max(1, c_tk_count)) * 100) if c_tk_count > 0 else 0
            column_totals.append({
                "sprint_name": s_name,
                "is_current": col.get("is_current", False),
                "is_past": col.get("is_past", False),
                "is_future": col.get("is_future", False),
                "total_count": len(c_items),
                "stories_count": sum(1 for it in c_items if it["is_story"]),
                "bugs_count": sum(1 for it in c_items if it["is_bug"]),
                "tasks_count": c_tk_count,
                "tasks_not_started_count": sum(1 for it in c_items if it["is_task"] and it.get("state_category") == "not_started"),
                "tasks_active_count": sum(1 for it in c_items if it["is_task"] and it.get("state_category") == "active"),
                "tasks_closed_count": c_tk_closed,
                "tasks_closed_percent": c_tk_closed_pct,
                "not_started_count": sum(1 for it in c_items if it.get("state_category") == "not_started"),
                "active_count": sum(1 for it in c_items if it.get("state_category") == "active"),
                "overdue_count": sum(1 for it in c_items if it["urgency_status"] == "overdue"),
                "completed_count": sum(1 for it in c_items if it["is_done"]),
            })

        total_tasks_closed_pct = round((total_tasks_closed / max(1, total_matrix_tasks)) * 100) if total_matrix_tasks > 0 else 0

        current_sprint_idx = -1
        for idx, col in enumerate(sprint_columns):
            if col.get("is_current"):
                current_sprint_idx = idx
                break

        return {
            "horizon_weeks": horizon_weeks,
            "sprint_columns": sprint_columns,
            "column_totals": column_totals,
            "assignee_rows": assignee_rows,
            "current_date": curr_date_str,
            "current_date_label": curr_date_label,
            "current_date_full": curr_date_full,
            "current_year": curr_y,
            "current_week": curr_w,
            "current_weekday": curr_wd,
            "current_sprint_name": curr_sprint_name,
            "current_sprint_label": curr_sprint_label,
            "has_current_sprint_in_view": (current_sprint_idx >= 0),
            "current_sprint_index": current_sprint_idx,
            "total_items": total_matrix_items,
            "total_stories": total_matrix_stories,
            "total_bugs": total_matrix_bugs,
            "total_tasks": total_matrix_tasks,
            "total_tasks_not_started": total_tasks_not_started,
            "total_tasks_active": total_tasks_active,
            "total_tasks_closed": total_tasks_closed,
            "total_tasks_closed_percent": total_tasks_closed_pct,
            "total_not_started": total_not_started,
            "total_active": total_active,
            "total_completed": total_completed,
            "total_overdue": total_matrix_overdue,
            "assignees_count": len(assignee_rows),
            "bug_hierarchy_mode": self._bug_hierarchy_mode,
            "lookback_weeks": lookback_weeks,
            "total_all_sprint_items": total_all_sprint_items,
            "latest_active_sprint_name": latest_active_sprint_name,
            "latest_active_sprint_label": latest_active_sprint_label,
            "suggested_lookback_offset": suggested_lookback_offset,
        }

    def _group_items_into_containers(self, items_in_cell, all_wis_by_id, bug_mode="like_user_story", milestones_by_date=None, all_milestones=None, children_by_parent=None, cell_assignee=None, sprint_name=None, waiting_tasks_only=False):
        """
        Groups work items in a sprint cell by parent container.
        - If bug_mode == 'like_user_story': Bugs are top-level containers that can contain tasks.
        - If bug_mode == 'like_task': Bugs are child tasks grouped under parent User Stories / Requirements.
        - If a user owns a group item (Bug / Story): All subtasks (even owned by other users) are visible under the container,
          especially the open subtasks keeping the group item from being closed.
        - If a user only contributed to a group item owned by someone else: Marked as is_external_parent / is_contributor_only,
          so the open parent item is not counted with the contributing user when their own tasks are closed.
        - If waiting_tasks_only is True: Only containers waiting on unfinished subtasks (especially external tasks) are included.
        """
        story_types = {"requirement", "user story", "story", "product backlog item"}
        done_states = {"closed", "done", "resolved", "completed", "cut"}
        m_map = milestones_by_date or {}
        p_children_map = children_by_parent if children_by_parent is not None else {}

        def _is_container_type(t_str):
            t = (t_str or "").lower()
            if t in story_types:
                return True
            if bug_mode == "like_user_story" and t in ("bug", "defect", "problem"):
                return True
            return False

        def _is_item_done(item_dict):
            if "is_done" in item_dict:
                return bool(item_dict["is_done"])
            st = (item_dict.get("state") or "").lower()
            return st in done_states

        def _get_state_category(st_str):
            s = (st_str or "").lower().strip()
            if s in ("closed", "done", "resolved", "completed", "cut", "removed"):
                return "closed"
            elif s in ("active", "in progress", "in_progress", "doing", "committed", "in development", "in review", "investigating", "testing"):
                return "active"
            else:
                return "not_started"

        cell_containers = []
        cell_children = []
        for it in items_in_cell:
            if _is_container_type(it.get("type")):
                cell_containers.append(it)
            else:
                cell_children.append(it)

        container_map = {}
        for c in cell_containers:
            cid = c["id"]
            c_done = _is_item_done(c)
            matched_c_m = utils.match_work_item_to_milestone(c, all_milestones, m_map)
            c_owner = (c.get("assigned_to") or cell_assignee or "Unassigned").strip()
            container_map[cid] = {
                "id": cid,
                "title": c.get("title") or f"#{cid}",
                "type": c.get("type") or "Story",
                "state": c.get("state") or "Active",
                "assigned_to": c_owner,
                "is_parent_in_cell": True,
                "is_external_parent": False,
                "is_contributor_only": False,
                "tfs_url": c.get("tfs_url", ""),
                "deadline_str": c.get("deadline_str", ""),
                "milestone_name": matched_c_m.get("name", "") if matched_c_m else "",
                "milestone_icon": matched_c_m.get("category_icon", "") if matched_c_m else "",
                "milestone_color": matched_c_m.get("category_color", "") if matched_c_m else "",
                "milestone_bg": matched_c_m.get("category_bg_color", "") if matched_c_m else "",
                "milestone_category": matched_c_m.get("category_name", "") if matched_c_m else "",
                "urgency_status": c.get("urgency_status", "none"),
                "urgency_badge": c.get("urgency_badge", "—"),
                "urgency_color": c.get("urgency_color", "#8b949e"),
                "iteration_path": c.get("iteration_path", ""),
                "is_done": c_done,
                "shift_count": c.get("shift_count", 0),
                "total_delayed_weeks": c.get("total_delayed_weeks", 0),
                "shift_badge": c.get("shift_badge", ""),
                "level": c.get("level", 3),
                "level1_id": c.get("level1_id"),
                "level1_title": c.get("level1_title", ""),
                "level1_pbs": c.get("level1_pbs", ""),
                "level1_name": c.get("level1_name", ""),
                "level1_display": c.get("level1_display", ""),
                "level2_id": c.get("level2_id"),
                "level2_title": c.get("level2_title", ""),
                "level2_pbs": c.get("level2_pbs", ""),
                "level2_name": c.get("level2_name", ""),
                "level2_display": c.get("level2_display", ""),
                "is_grouped": c.get("is_grouped", False),
                "grouping_status": c.get("grouping_status", "ungrouped"),
                "is_prio1": c.get("is_prio1", False),
                "prio_category": c.get("prio_category", "standard"),
                "prio_type": c.get("prio_type", ""),
                "prio_number": c.get("prio_number", ""),
                "prio_tag": c.get("prio_tag", ""),
                "prio_badge": c.get("prio_badge", ""),
                "tasks": [],
            }

        unparented_children = []
        for ch in cell_children:
            pid = ch.get("parent_id")
            if pid and pid in container_map:
                container_map[pid]["tasks"].append(ch)
            elif pid:
                p_wi = all_wis_by_id.get(pid)
                if not p_wi and self._cache_db:
                    try:
                        db_row = self._cache_db.get_work_item(pid)
                        if db_row:
                            p_wi = {
                                "id": pid,
                                "title": db_row.get("title") or f"Parent #{pid}",
                                "type": db_row.get("type") or "User Story",
                                "state": db_row.get("state") or "Active",
                                "assigned_to": db_row.get("assigned_to") or "Unassigned",
                                "tfs_url": getattr(self, "_tfs_wi_url_base", "") + str(pid) if getattr(self, "_tfs_wi_url_base", "") else "",
                                "iteration_path": "",
                                "is_done": _is_item_done(db_row),
                            }
                    except Exception:
                        p_wi = None

                if not p_wi:
                    # Synthetic parent container so child tasks are not lost from their parent
                    p_wi = {
                        "id": pid,
                        "title": f"Parent Work Item #{pid}",
                        "type": "User Story",
                        "state": "Active",
                        "assigned_to": "External / Unassigned",
                        "tfs_url": getattr(self, "_tfs_wi_url_base", "") + str(pid) if getattr(self, "_tfs_wi_url_base", "") else "",
                        "iteration_path": "",
                        "is_done": False,
                    }

                # Ensure hierarchy info on parent
                if "level1_display" not in p_wi:
                    p_h = utils.resolve_work_item_hierarchy(p_wi, all_wis_by_id, bug_hierarchy_mode=bug_mode)
                    p_wi.update(p_h)

                if pid not in container_map:
                    p_done = _is_item_done(p_wi)
                    matched_p_m = utils.match_work_item_to_milestone(p_wi, all_milestones, m_map)
                    is_p_epic_or_feature = (p_wi.get("type") or "").lower() in ("epic", "feature")
                    container_map[pid] = {
                        "id": pid,
                        "title": p_wi.get("title") or f"#{pid}",
                        "type": p_wi.get("type") or "User Story",
                        "state": p_wi.get("state") or "Active",
                        "assigned_to": p_wi.get("assigned_to") or "Unassigned",
                        "is_parent_in_cell": False,
                        "is_external_parent": True,
                        "is_contributor_only": True,
                        "tfs_url": p_wi.get("tfs_url", ""),
                        "deadline_str": "" if is_p_epic_or_feature else p_wi.get("deadline_str", ""),
                        "milestone_name": matched_p_m.get("name", "") if matched_p_m else "",
                        "milestone_icon": matched_p_m.get("category_icon", "") if matched_p_m else "",
                        "milestone_color": matched_p_m.get("category_color", "") if matched_p_m else "",
                        "milestone_bg": matched_p_m.get("category_bg_color", "") if matched_p_m else "",
                        "milestone_category": matched_p_m.get("category_name", "") if matched_p_m else "",
                        "urgency_status": "none" if is_p_epic_or_feature else p_wi.get("urgency_status", "none"),
                        "urgency_badge": "—" if is_p_epic_or_feature else p_wi.get("urgency_badge", "—"),
                        "urgency_color": "#8b949e" if is_p_epic_or_feature else p_wi.get("urgency_color", "#8b949e"),
                        "iteration_path": p_wi.get("iteration_path", ""),
                        "is_done": p_done,
                        "shift_count": p_wi.get("shift_count", 0),
                        "total_delayed_weeks": p_wi.get("total_delayed_weeks", 0),
                        "shift_badge": p_wi.get("shift_badge", ""),
                        "level": p_wi.get("level", 3),
                        "level1_id": p_wi.get("level1_id"),
                        "level1_title": p_wi.get("level1_title", ""),
                        "level1_pbs": p_wi.get("level1_pbs", ""),
                        "level1_name": p_wi.get("level1_name", ""),
                        "level1_display": p_wi.get("level1_display", ""),
                        "level2_id": p_wi.get("level2_id"),
                        "level2_title": p_wi.get("level2_title", ""),
                        "level2_pbs": p_wi.get("level2_pbs", ""),
                        "level2_name": p_wi.get("level2_name", ""),
                        "level2_display": p_wi.get("level2_display", ""),
                        "is_grouped": p_wi.get("is_grouped", False),
                        "grouping_status": p_wi.get("grouping_status", "ungrouped"),
                        "is_prio1": p_wi.get("is_prio1", False),
                        "prio_category": p_wi.get("prio_category", "standard"),
                        "prio_type": p_wi.get("prio_type", ""),
                        "prio_number": p_wi.get("prio_number", ""),
                        "prio_tag": p_wi.get("prio_tag", ""),
                        "prio_badge": p_wi.get("prio_badge", ""),
                        "tasks": [],
                    }
                container_map[pid]["tasks"].append(ch)
            else:
                unparented_children.append(ch)

        # For containers owned by the cell assignee (not external parents),
        # pull in all subtasks (including those assigned to other users)
        for cid, c_obj in list(container_map.items()):
            if not c_obj.get("is_external_parent"):
                existing_task_ids = {t["id"] for t in c_obj["tasks"] if "id" in t}
                # Check children from p_children_map or all_wis_by_id
                all_children = p_children_map.get(cid, [])
                if not all_children and all_wis_by_id:
                    all_children = [w for w in all_wis_by_id.values() if w.get("parent_id") == cid]

                for raw_child in all_children:
                    r_id = raw_child.get("id")
                    if r_id and r_id not in existing_task_ids:
                        existing_task_ids.add(r_id)
                        child_assignee = (raw_child.get("assigned_to") or "Unassigned").strip()
                        child_done = _is_item_done(raw_child)
                        child_m = utils.match_work_item_to_milestone(raw_child, all_milestones, m_map)
                        child_cat = _get_state_category(raw_child.get("state"))
                        task_entry = {
                            "id": r_id,
                            "title": raw_child.get("title") or f"#{r_id}",
                            "type": raw_child.get("type") or "Task",
                            "state": raw_child.get("state") or "Active",
                            "state_category": child_cat,
                            "assigned_to": child_assignee,
                            "parent_id": cid,
                            "sprint_name": raw_child.get("sprint_week_name") or raw_child.get("iteration_path") or sprint_name or "",
                            "deadline_str": raw_child.get("deadline_str") or raw_child.get("target_date") or "",
                            "milestone_name": child_m.get("name", "") if child_m else "",
                            "milestone_icon": child_m.get("category_icon", "") if child_m else "",
                            "milestone_color": child_m.get("category_color", "") if child_m else "",
                            "milestone_bg": child_m.get("category_bg_color", "") if child_m else "",
                            "milestone_category": child_m.get("category_name", "") if child_m else "",
                            "urgency_status": raw_child.get("urgency_status", "none"),
                            "urgency_badge": raw_child.get("urgency_badge", "—"),
                            "urgency_color": raw_child.get("urgency_color", "#8b949e"),
                            "tfs_url": raw_child.get("tfs_url", ""),
                            "iteration_path": raw_child.get("iteration_path", ""),
                            "is_done": child_done,
                            "is_external_assignee": (child_assignee != c_obj.get("assigned_to")),
                            "is_blocking": not child_done,
                            "is_task": (raw_child.get("type") or "").lower() in ("task", "subtask"),
                            "is_bug": (raw_child.get("type") or "").lower() in ("bug", "defect", "problem"),
                            "is_story": (raw_child.get("type") or "").lower() in story_types,
                        }
                        c_obj["tasks"].append(task_entry)

        containers_list = []
        for cid, c_obj in container_map.items():
            tsks = c_obj["tasks"]
            # Sort tasks: open blocking tasks first, external tasks first, then by ID
            tsks.sort(key=lambda t: (1 if _is_item_done(t) else 0, 0 if t.get("is_external_assignee") else 1, -t.get("id", 0)))
            tot = len(tsks)
            comp = sum(1 for t in tsks if _is_item_done(t))
            pct = round((comp / tot * 100)) if tot > 0 else (100 if c_obj["is_done"] else 0)
            open_tasks = [t for t in tsks if not _is_item_done(t)]
            blocking_assignees = list(dict.fromkeys([t.get("assigned_to") for t in open_tasks if t.get("assigned_to") and t.get("assigned_to") != c_obj.get("assigned_to")]))
            external_tasks = [t for t in tsks if t.get("assigned_to") != c_obj.get("assigned_to")]

            c_obj["total_tasks_count"] = tot
            c_obj["completed_tasks_count"] = comp
            c_obj["tasks_not_started_count"] = sum(1 for t in tsks if _get_state_category(t.get("state")) == "not_started")
            c_obj["tasks_active_count"] = sum(1 for t in tsks if _get_state_category(t.get("state")) == "active")
            c_obj["tasks_closed_count"] = comp
            c_obj["open_tasks_count"] = len(open_tasks)
            c_obj["blocking_tasks_count"] = len(open_tasks)
            c_obj["blocking_assignees"] = blocking_assignees
            c_obj["blocking_assignees_str"] = ", ".join(blocking_assignees)
            c_obj["has_blocking_external_tasks"] = bool(blocking_assignees)
            c_obj["external_tasks_count"] = len(external_tasks)
            c_obj["has_external_subtasks"] = bool(external_tasks)
            c_obj["state_category"] = _get_state_category(c_obj.get("state"))
            c_obj["progress_percent"] = pct
            c_obj["progress_pct"] = pct
            c_obj["is_contributor_only"] = bool(c_obj.get("is_external_parent"))
            c_obj["user_contributions_done"] = (comp == tot and tot > 0)
            containers_list.append(c_obj)

        # Prioritize complying [<NR>] <Name> containers first, then Prio 1 focus items, then cell parents, then ID
        containers_list.sort(key=lambda x: (
            0 if x.get("is_grouped") else 1,
            0 if x.get("is_prio1") else 1,
            not x.get("is_parent_in_cell", False),
            -x.get("id", 0)
        ))

        if unparented_children:
            tot_un = len(unparented_children)
            comp_un = sum(1 for t in unparented_children if _is_item_done(t))
            pct_un = round((comp_un / tot_un * 100)) if tot_un > 0 else 0
            un_not_started = sum(1 for t in unparented_children if _get_state_category(t.get("state")) == "not_started")
            un_active = sum(1 for t in unparented_children if _get_state_category(t.get("state")) == "active")

            containers_list.append({
                "id": 0,
                "title": "Direct Tasks / Standalone Items",
                "type": "Standalone",
                "state": "Active",
                "state_category": "active",
                "assigned_to": items_in_cell[0]["assigned_to"] if items_in_cell else "Unassigned",
                "is_parent_in_cell": True,
                "is_external_parent": False,
                "tfs_url": "",
                "deadline_str": "",
                "urgency_status": "none",
                "urgency_badge": "—",
                "urgency_color": "#8b949e",
                "iteration_path": "",
                "is_done": False,
                "shift_count": 0,
                "total_delayed_weeks": 0,
                "shift_badge": "",
                "total_tasks_count": tot_un,
                "completed_tasks_count": comp_un,
                "tasks_not_started_count": un_not_started,
                "tasks_active_count": un_active,
                "tasks_closed_count": comp_un,
                "progress_percent": pct_un,
                "progress_pct": pct_un,
                "shift_badge": "",
                "level": 4,
                "level1_id": None,
                "level1_title": "",
                "level1_pbs": "",
                "level1_name": "",
                "level1_display": "Ungrouped Sub-System",
                "level2_id": None,
                "level2_title": "",
                "level2_pbs": "",
                "level2_name": "",
                "level2_display": "Ungrouped Component",
                "is_grouped": False,
                "grouping_status": "ungrouped",
                "is_prio1": False,
                "prio_category": "standard",
                "prio_type": "",
                "prio_number": "",
                "prio_tag": "",
                "prio_badge": "",
                "tasks": unparented_children,
                "total_tasks_count": tot_un,
                "completed_tasks_count": comp_un,
                "progress_percent": pct_un,
                "progress_pct": pct_un,
            })

        if waiting_tasks_only:
            def _is_waiting_container(c):
                if c.get("is_done"):
                    return False
                ts = c.get("tasks", [])
                has_open_tasks = any(not _is_item_done(t) for t in ts)
                has_external_blockers = bool(c.get("has_blocking_external_tasks") or c.get("blocking_assignees")) or any(
                    not _is_item_done(t) and (t.get("is_external_assignee") or t.get("assigned_to") != c.get("assigned_to")) for t in ts
                )
                return has_open_tasks or has_external_blockers
            containers_list = [c for c in containers_list if _is_waiting_container(c)]

        return containers_list

    @Slot()
    @Slot(str, result=dict)
    def get_sprint_report_data(self, sprint_name=""):
        """Returns structured sprint analysis dictionary for real-time GUI preview."""
        if not self._cache_db:
            return {}
        try:
            import generate_sprint_report
            clean_sprint = self._get_default_sprint_name(sprint_name)
            work_items = self._work_items if self._work_items else None
            return generate_sprint_report.generate_sprint_report_data(
                self._cache_db, sprint_name=clean_sprint, work_items=work_items
            )
        except Exception as e:
            logger.error(f"Error generating sprint report data: {e}", exc_info=True)
            return {"error": str(e)}

    @Slot()
    @Slot(str)
    @Slot(str, str)
    @Slot(str, str, str)
    def generate_sprint_report_async(self, sprint_name="", md_path="", csv_path=""):
        """Generates Sprint Markdown and CSV report in the background."""
        if self._is_busy:
            return

        clean_sprint = self._get_default_sprint_name(sprint_name)

        reports_dir = self.get_effective_reports_dir()
        if not md_path:
            md_path = os.path.join(reports_dir, f"SPRINT_REPORT_{clean_sprint}.md")
        if not csv_path:
            csv_path = os.path.join(reports_dir, f"SPRINT_REPORT_{clean_sprint}.csv")

        def _work(worker):
            worker.log_message.emit(f"Generating Sprint Report for '{clean_sprint}'...")
            import generate_sprint_report
            work_items = self._work_items if self._work_items else None
            data, md_text = generate_sprint_report.generate_sprint_report(
                self._cache_db,
                sprint_name=clean_sprint,
                output_md=md_path,
                output_csv=csv_path,
                work_items=work_items
            )
            self.sprintReportGenerated.emit(data, md_text)
            worker.log_message.emit(f"Sprint report saved: {md_path} and {csv_path}")
            return f"Sprint report for {clean_sprint} generated successfully"

        self._run_worker(_work, f"Generating Sprint Report ({clean_sprint})...")

    @Slot()
    @Slot(str)
    def open_sprint_report_file(self, sprint_name=""):
        """Opens generated sprint report markdown in default editor."""
        clean_sprint = self._get_default_sprint_name(sprint_name)
        reports_dir = self.get_effective_reports_dir()
        path = os.path.join(reports_dir, f"SPRINT_REPORT_{clean_sprint}.md")
        if not os.path.exists(path):
            path = os.path.join(os.getcwd(), f"SPRINT_REPORT_{clean_sprint}.md")
        if os.path.exists(path):
            self.open_path_in_explorer(path)
        else:
            self.logMessage.emit(f"File does not exist: {path}")

    @Slot(str)
    @Slot(str, str)
    def set_team_motivation_timeframe(self, timeframe, custom_sprint=""):
        """Sets the active timeframe / sprint for team motivation and recomputes stats."""
        self._team_motivation_timeframe = timeframe or "last_week"
        self._team_motivation_custom_sprint = custom_sprint or ""
        self.teamMotivationTimeframeChanged.emit()
        self.recompute_team_motivation()

    @Slot()
    def recompute_team_motivation(self):
        """Recomputes team motivation, streaks, leaderboards, and user profiles."""
        if not self._cache_db:
            return
        try:
            import team_motivation
            user_settings = _load_user_settings()
            user_aliases = user_settings.get("user_aliases")
            system_users = user_settings.get("system_users")
            self._team_motivation_data = team_motivation.compute_team_motivation_data(
                self._cache_db,
                timeframe=self._team_motivation_timeframe,
                custom_sprint=self._team_motivation_custom_sprint,
                work_items=self._work_items,
                pull_requests=self._pull_requests,
                user_aliases=user_aliases,
                score_config=self._team_motivation_score_config,
                system_users=system_users
            )
            self.teamMotivationChanged.emit()
            self.userProfilesChanged.emit()
        except Exception as e:
            logger.error(f"Error computing team motivation data: {e}", exc_info=True)

    @Slot("QVariantMap", result=bool)
    @Slot(dict, result=bool)
    @Slot(str, result=bool)
    def save_team_motivation_score_config(self, cfg_data):
        """
        Saves custom team motivation score weights to user settings and SQLite project_config,
        and recomputes all gamification scores.
        """
        try:
            import team_motivation
            parsed = json.loads(cfg_data) if isinstance(cfg_data, str) else dict(cfg_data)
            clean_cfg = team_motivation.get_default_score_config()
            for k, v in parsed.items():
                if k in clean_cfg:
                    try:
                        clean_cfg[k] = int(v)
                    except (ValueError, TypeError):
                        pass

            self._team_motivation_score_config = clean_cfg

            # Persist to user_settings.yaml
            cfg = _load_user_settings()
            cfg["team_motivation_score_config"] = clean_cfg
            _save_user_settings(cfg)

            # Persist to project_config in database
            if self._cache_db:
                try:
                    self._cache_db.set_config("MOTIVATION_SCORE_CONFIG", json.dumps(clean_cfg))
                except Exception as dbe:
                    logger.debug(f"Could not persist score config to DB: {dbe}")

            self.teamMotivationScoreConfigChanged.emit()
            self.recompute_team_motivation()
            logger.info("Saved Team Motivation score system configuration")
            self.logMessage.emit("🏆 Team Motivation score weights updated successfully!")
            return True
        except Exception as e:
            logger.error(f"Error saving team motivation score config: {e}", exc_info=True)
            return False

    @Slot(str, result=bool)
    def apply_team_motivation_preset(self, preset_id):
        """Applies a built-in scoring preset (balanced, code_pr_focused, agile_quality_focused, high_velocity)."""
        import team_motivation
        presets = team_motivation.get_score_presets()
        target = presets.get(preset_id)
        if not target:
            return False
        return self.save_team_motivation_score_config(target.get("config", {}))

    @Slot(result=bool)
    def reset_team_motivation_score_config(self):
        """Resets team motivation score weights back to built-in default values."""
        import team_motivation
        defaults = team_motivation.get_default_score_config()
        return self.save_team_motivation_score_config(defaults)

    @Slot(result=str)
    def get_team_motivation_markdown_summary(self):
        """Returns markdown sprint motivation summary for copying to Slack/Teams."""
        try:
            import team_motivation
            if not self._team_motivation_data:
                self.recompute_team_motivation()
            return team_motivation.generate_motivation_markdown_summary(self._team_motivation_data)
        except Exception as e:
            logger.error(f"Error generating team motivation markdown summary: {e}", exc_info=True)
            return f"Error: {e}"

    @Slot(str, result=dict)
    def get_team_member_profile(self, member_name):
        """Returns detailed contribution and badge profile for a specific team member."""
        if not self._team_motivation_data:
            self.recompute_team_motivation()
        members = self._team_motivation_data.get("members", [])
        target = (member_name or "").strip().lower()
        for m in members:
            if m.get("name", "").lower() == target:
                return m
            for al in m.get("aliases", []):
                if al.lower() == target:
                    return m
        return {}

    # ------------------------------------------------------------------
    # User Profiles & Aliases Management
    # ------------------------------------------------------------------

    @Property(list, notify=userAliasesChanged)
    def userAliases(self):
        """Returns list of configured user alias mappings: [{"canonical": "...", "aliases": [...]}]"""
        cfg = _load_user_settings()
        raw = cfg.get("user_aliases", {})
        try:
            import team_motivation
            _, canonical_to_aliases = team_motivation.normalize_user_aliases(raw)
            results = []
            for canon, aliases in sorted(canonical_to_aliases.items(), key=lambda x: x[0].lower()):
                results.append({
                    "canonical": canon,
                    "aliases": list(aliases),
                    "aliases_count": len(aliases)
                })
            return results
        except Exception:
            return []

    @Slot(result=list)
    def get_user_aliases(self):
        """Returns list of configured user aliases."""
        return self.userAliases

    @Slot(str)
    def save_user_aliases(self, aliases_json):
        """Persists user aliases mapping (dict or list format) to user_settings.yaml and refreshes data."""
        try:
            data = json.loads(aliases_json) if isinstance(aliases_json, str) else aliases_json
            import team_motivation
            _, canonical_to_aliases = team_motivation.normalize_user_aliases(data)
            cfg = _load_user_settings()
            cfg["user_aliases"] = canonical_to_aliases
            _save_user_settings(cfg)
            self.userAliasesChanged.emit()
            self.recompute_team_motivation()
            logger.info("Saved user aliases config: %d users mapped", len(canonical_to_aliases))
        except Exception as e:
            logger.error("Error saving user aliases: %s", e)

    @Slot(str, str, result=bool)
    def add_user_alias(self, canonical_name, alias_name):
        """Adds a single alias to a canonical user and saves configuration."""
        c_clean = (canonical_name or "").strip()
        a_clean = (alias_name or "").strip()
        if not c_clean or not a_clean or c_clean.lower() == a_clean.lower():
            return False
        try:
            import team_motivation
            cfg = _load_user_settings()
            raw = cfg.get("user_aliases", {})
            _, canonical_to_aliases = team_motivation.normalize_user_aliases(raw)
            canonical_to_aliases.setdefault(c_clean, [])
            if a_clean not in canonical_to_aliases[c_clean]:
                canonical_to_aliases[c_clean].append(a_clean)
            cfg["user_aliases"] = canonical_to_aliases
            _save_user_settings(cfg)
            self.userAliasesChanged.emit()
            self.recompute_team_motivation()
            return True
        except Exception as e:
            logger.error(f"Error adding user alias: {e}")
            return False

    @Slot(str, str, result=bool)
    def remove_user_alias(self, canonical_name, alias_name):
        """Removes an alias from a canonical user."""
        c_clean = (canonical_name or "").strip()
        a_clean = (alias_name or "").strip()
        if not c_clean or not a_clean:
            return False
        try:
            import team_motivation
            cfg = _load_user_settings()
            raw = cfg.get("user_aliases", {})
            _, canonical_to_aliases = team_motivation.normalize_user_aliases(raw)
            if c_clean in canonical_to_aliases and a_clean in canonical_to_aliases[c_clean]:
                canonical_to_aliases[c_clean].remove(a_clean)
                if not canonical_to_aliases[c_clean]:
                    del canonical_to_aliases[c_clean]
                cfg["user_aliases"] = canonical_to_aliases
                _save_user_settings(cfg)
                self.userAliasesChanged.emit()
                self.recompute_team_motivation()
                return True
            return False
        except Exception as e:
            logger.error(f"Error removing user alias: {e}")
            return False

    @Slot(str, str, result=bool)
    def merge_user_profiles(self, target_canonical, source_user):
        """Merges source user profile into target canonical user as an alias."""
        return self.add_user_alias(target_canonical, source_user)

    @Slot(result=list)
    def auto_detect_aliases(self):
        """Scans database and discovers suggested user aliases."""
        if not self._cache_db:
            return []
        try:
            import team_motivation
            cfg = _load_user_settings()
            return team_motivation.detect_potential_user_aliases(self._cache_db, cfg.get("user_aliases"), cfg.get("system_users"))
        except Exception as e:
            logger.error(f"Error auto-detecting user aliases: {e}")
            return []

    # ------------------------------------------------------------------
    # System Users & Automation Accounts (Hall of Fame Exclusion)
    # ------------------------------------------------------------------

    @Property(list, notify=systemUsersChanged)
    def systemUsers(self):
        """Returns list of configured and built-in system users: [{"name": "...", "is_builtin": bool, "note": "..."}]"""
        cfg = _load_user_settings()
        raw = cfg.get("system_users")
        try:
            import team_motivation
            _, sys_list = team_motivation.normalize_system_users(raw)
            return sorted(sys_list, key=lambda x: (1 if x.get("is_builtin") else 0, x.get("name", "").lower()))
        except Exception:
            return []

    @Property(int, notify=systemUsersChanged)
    def systemUsersCount(self):
        """Returns count of custom configured system users."""
        users = self.systemUsers
        return len([u for u in users if not u.get("is_builtin", False)])

    @Slot(result=list)
    def get_system_users(self):
        """Returns list of configured system users."""
        return self.systemUsers

    @Slot(str, result=bool)
    def is_system_user(self, user_name):
        """Checks if a user identity is currently marked as a system user."""
        clean = (user_name or "").strip()
        if not clean:
            return False
        import team_motivation
        cfg = _load_user_settings()
        sys_set, _ = team_motivation.normalize_system_users(cfg.get("system_users"))
        return not team_motivation._is_valid_member(clean, sys_set)

    @Slot(str, result=bool)
    @Slot(str, str, result=bool)
    def add_system_user(self, user_name, note=""):
        """Adds a user name/pattern to configured system users (excluded from Hall of Fame)."""
        clean = (user_name or "").strip()
        if not clean:
            return False
        try:
            import team_motivation
            cfg = _load_user_settings()
            raw = cfg.get("system_users", [])
            _, sys_list = team_motivation.normalize_system_users(raw)

            custom_entries = [u for u in sys_list if not u.get("is_builtin")]
            if any(u.get("name", "").lower() == clean.lower() for u in custom_entries):
                return True

            custom_entries.append({"name": clean, "note": note or "Custom system user"})
            cfg["system_users"] = custom_entries
            _save_user_settings(cfg)
            if self._cache_db:
                try:
                    self._cache_db.set_config("SYSTEM_USERS", json.dumps(custom_entries))
                except Exception:
                    pass
            self.systemUsersChanged.emit()
            self.userProfilesChanged.emit()
            self.recompute_team_motivation()
            logger.info("Added '%s' as System User (excluded from Hall of Fame)", clean)
            self.logMessage.emit(f"🤖 User '{clean}' excluded from Hall of Fame")
            return True
        except Exception as e:
            logger.error(f"Error adding system user: {e}", exc_info=True)
            return False

    @Slot(str, result=bool)
    def remove_system_user(self, user_name):
        """Removes a user from configured custom system users."""
        clean = (user_name or "").strip()
        if not clean:
            return False
        try:
            import team_motivation
            cfg = _load_user_settings()
            raw = cfg.get("system_users", [])
            _, sys_list = team_motivation.normalize_system_users(raw)
            custom_entries = [u for u in sys_list if not u.get("is_builtin") and u.get("name", "").lower() != clean.lower()]
            cfg["system_users"] = custom_entries
            _save_user_settings(cfg)
            if self._cache_db:
                try:
                    self._cache_db.set_config("SYSTEM_USERS", json.dumps(custom_entries))
                except Exception:
                    pass
            self.systemUsersChanged.emit()
            self.userProfilesChanged.emit()
            self.recompute_team_motivation()
            logger.info("Removed '%s' from custom System Users", clean)
            self.logMessage.emit(f"✅ User '{clean}' restored to active Hall of Fame members")
            return True
        except Exception as e:
            logger.error(f"Error removing system user: {e}", exc_info=True)
            return False

    @Slot(str, result=bool)
    def toggle_system_user(self, user_name):
        """Toggles system user status for a user."""
        if self.is_system_user(user_name):
            return self.remove_system_user(user_name)
        else:
            return self.add_system_user(user_name)

    @Slot(result=list)
    def get_potential_system_users(self):
        """Scans database to discover potential bot and system accounts."""
        if not self._cache_db:
            return []
        try:
            import team_motivation
            cfg = _load_user_settings()
            return team_motivation.detect_potential_system_users(self._cache_db, cfg.get("system_users"))
        except Exception as e:
            logger.error(f"Error auto-detecting system users: {e}")
            return []

    @Slot(str, result=bool)
    def save_system_users(self, system_users_json):
        """Saves custom system users list from JSON."""
        try:
            data = json.loads(system_users_json) if isinstance(system_users_json, str) else system_users_json
            import team_motivation
            _, sys_list = team_motivation.normalize_system_users(data)
            custom_entries = [u for u in sys_list if not u.get("is_builtin")]
            cfg = _load_user_settings()
            cfg["system_users"] = custom_entries
            _save_user_settings(cfg)
            if self._cache_db:
                try:
                    self._cache_db.set_config("SYSTEM_USERS", json.dumps(custom_entries))
                except Exception:
                    pass
            self.systemUsersChanged.emit()
            self.userProfilesChanged.emit()
            self.recompute_team_motivation()
            return True
        except Exception as e:
            logger.error(f"Error saving system users: {e}")
            return False


    @Slot(result=list)
    def get_all_user_profiles(self):
        """Returns all aggregated individual user profiles sorted by last activity and score."""
        if not self._team_motivation_data:
            self.recompute_team_motivation()
        members = [dict(m) for m in (self._team_motivation_data.get("all_user_profiles") or self._team_motivation_data.get("members", []))]

        for m in members:
            m["is_system_user"] = False

        try:
            import team_motivation
            cfg = _load_user_settings()
            _, sys_list = team_motivation.normalize_system_users(cfg.get("system_users"))
            existing_names = {m.get("name", "").lower() for m in members}

            for su in sys_list:
                su_name = su.get("name", "")
                if su_name and su_name.lower() not in existing_names:
                    parts = su_name.split()
                    initials = (parts[0][0] + (parts[-1][0] if len(parts) > 1 else "")).upper() if parts else "🤖"
                    members.append({
                        "name": su_name,
                        "initials": initials,
                        "aliases": [],
                        "is_aliased": False,
                        "is_system_user": True,
                        "is_builtin_system_user": bool(su.get("is_builtin")),
                        "note": su.get("note", "System user"),
                        "score": 0,
                        "rank": None,
                        "has_activity": False,
                        "recent_achievements": ["🤖 Excluded from Hall of Fame"],
                        "recent_activities": [],
                        "assigned_work_items": [],
                        "assigned_bugs": [],
                        "assigned_user_stories": [],
                        "recent_prs": [],
                        "recent_commits": [],
                        "prs_created": 0,
                        "prs_closed": 0,
                        "tasks_completed": 0,
                        "bugs_resolved": 0,
                        "commits_count": 0,
                        "builds_total": 0,
                        "tags_pushed": 0,
                        "current_streak_weeks": 0,
                        "best_streak_weeks": 0,
                        "badges": [],
                        "time_stats": {"persona": "System / Bot Account"},
                    })
        except Exception as e:
            logger.debug(f"Error enriching user profiles with system users: {e}")

        return sorted(members, key=lambda m: (m.get("is_system_user", False), m.get("is_aliased", False), -(m.get("score", 0)), m.get("name", "").lower()))

    @Slot(str, result=dict)
    def get_user_profile(self, user_name_or_alias):
        """Returns rich user profile for a specific canonical user name or alias."""
        return self.get_team_member_profile(user_name_or_alias)


    @Slot(int, str, result=dict)
    def update_work_item_deadline(self, work_item_id, new_date_str):
        """
        Updates the target deadline for a work item immediately in local SQLite cache & memory,
        and asynchronously synchronizes via TFS REST Web API in a background thread to prevent UI blocking.

        Args:
            work_item_id (int): Work item ID.
            new_date_str (str): Target date (YYYY-MM-DD or empty string to clear).

        Returns:
            dict: {"success": bool, "message": str, "deadline": str, "urgency_badge": str, "urgency_color": str, "api_synced": bool, "syncing": bool}
        """
        try:
            clean_id = int(work_item_id)
        except (ValueError, TypeError):
            return {"success": False, "error": "Invalid work item ID"}

        clean_date = (new_date_str or "").strip()
        field_to_update = self._custom_deadline_field or "Microsoft.VSTS.Scheduling.TargetDate"

        logger.info(f"Updating deadline for Work Item #{clean_id} -> '{clean_date}' (Field: {field_to_update})")

        # 1. Update local SQLite DB cache immediately
        db_ok = False
        if self._cache_db:
            db_ok = self._cache_db.update_work_item_deadline(clean_id, clean_date, field_name=field_to_update)

        # 2. Recalculate and refresh memory cache immediately for instantaneous UI response
        self.refresh_all_data()

        # Find updated work item to return fresh urgency badge
        updated_wi = next((w for w in self._work_items if w["id"] == clean_id), None)
        badge = updated_wi.get("urgency_badge", "—") if updated_wi else "—"
        color = updated_wi.get("urgency_color", "#8b949e") if updated_wi else "#8b949e"

        # 3. Synchronize to Azure DevOps / TFS Web API asynchronously in background thread
        def _sync_deadline_to_tfs_async(item_id, field_name, date_val):
            try:
                azHandler = devops_helper._getHandler()
                if azHandler and hasattr(azHandler, "update_work_item_field"):
                    val_to_send = f"{date_val}T17:00:00Z" if date_val and "T" not in date_val else (date_val or None)
                    azHandler.update_work_item_field(item_id, field_name, val_to_send, project_id=devops_helper.AZURE_PROJECT_ID)
                    msg_ok = f"✅ [Work Item #{item_id}] Deadline successfully synchronized with TFS API ({field_name}={date_val or 'Cleared'})"
                    logger.info(msg_ok)
                    self.logMessage.emit(msg_ok)
                else:
                    logger.warning(f"TFS API handler not available for work item #{item_id} deadline sync.")
            except Exception as e:
                err_msg = f"⚠️ [Work Item #{item_id}] Could not push deadline update to TFS API: {e}"
                logger.warning(err_msg)
                self.logMessage.emit(err_msg)

        threading.Thread(
            target=_sync_deadline_to_tfs_async,
            args=(clean_id, field_to_update, clean_date),
            daemon=True,
            name=f"TFS-DeadlineSync-#{clean_id}"
        ).start()

        msg = f"Deadline set to {clean_date or 'Cleared'} (Saved locally; syncing with TFS in background...)"
        self.logMessage.emit(f"[Work Item #{clean_id}] {msg}")
        return {
            "success": True,
            "work_item_id": clean_id,
            "deadline": clean_date,
            "urgency_badge": badge,
            "urgency_color": color,
            "api_synced": False,
            "syncing": True,
            "message": msg
        }

    @Slot(int, str, result=dict)
    def update_work_item_iteration(self, work_item_id, new_iteration):
        """
        Updates the iteration path of a work item immediately in local SQLite cache & memory,
        logs the shift event, and asynchronously syncs to TFS via REST API in background.

        Args:
            work_item_id (int): Work item ID.
            new_iteration (str): Target sprint name (e.g. 'week-2634') or full iteration path.

        Returns:
            dict: {"success": bool, "message": str, "iteration": str, "full_path": str, "api_synced": bool, "syncing": bool}
        """
        try:
            clean_id = int(work_item_id)
        except (ValueError, TypeError):
            return {"success": False, "error": "Invalid work item ID"}

        clean_iter = (new_iteration or "").strip()
        full_path = clean_iter
        if clean_iter and "\\" not in clean_iter and "/" not in clean_iter:
            p_name = devops_helper.AZURE_PROJECT_ID or ""
            full_path = f"{p_name}\\{clean_iter}" if p_name else clean_iter

        logger.info(f"Rescheduling Work Item #{clean_id} -> Iteration '{full_path}'")

        # 1. Update SQLite DB & log shift event immediately
        db_ok = False
        if self._cache_db:
            db_ok = self._cache_db.update_work_item_iteration(clean_id, full_path, source="gui_manual")

        # 2. Refresh UI & models immediately for instant user feedback
        self.refresh_all_data()
        self.iterationShiftsChanged.emit()
        self.workloadMatrixChanged.emit()

        # 3. Synchronize to Azure DevOps / TFS API asynchronously in background thread
        def _sync_iteration_to_tfs_async(item_id, iter_path):
            try:
                azHandler = devops_helper._getHandler()
                if azHandler and hasattr(azHandler, "update_work_item_field"):
                    azHandler.update_work_item_field(item_id, "System.IterationPath", iter_path, project_id=devops_helper.AZURE_PROJECT_ID)
                    msg_ok = f"✅ [Work Item #{item_id}] Iteration successfully synchronized with TFS API ({iter_path})"
                    logger.info(msg_ok)
                    self.logMessage.emit(msg_ok)
                else:
                    logger.warning(f"TFS API handler not available for work item #{item_id} iteration sync.")
            except Exception as e:
                err_msg = f"⚠️ [Work Item #{item_id}] Could not push iteration update to TFS API: {e}"
                logger.warning(err_msg)
                self.logMessage.emit(err_msg)

        threading.Thread(
            target=_sync_iteration_to_tfs_async,
            args=(clean_id, full_path),
            daemon=True,
            name=f"TFS-IterationSync-#{clean_id}"
        ).start()

        msg = f"Iteration moved to '{clean_iter or 'Unplanned'}' (Saved locally; syncing with TFS in background...)"
        self.logMessage.emit(f"[Work Item #{clean_id}] {msg}")
        return {
            "success": True,
            "work_item_id": clean_id,
            "iteration": clean_iter,
            "full_path": full_path,
            "api_synced": False,
            "syncing": True,
            "message": msg
        }

    @Slot(str, str, bool, result="QVariantMap")
    @Slot(str, str, result="QVariantMap")
    @Slot(str, result="QVariantMap")
    @Slot(result="QVariantMap")
    def prepareWeeklyIterations(self, deadline: str = "", start_from: str = "", sync_to_tfs: bool = False):
        """
        Prepares weekly iterations following the 'week-YYWW' schematic in advance up until
        a given deadline or milestone date. Saves them to local cache and optionally syncs with TFS.
        """
        proj = self.selectedProject or devops_helper.AZURE_PROJECT_ID or ""
        tfs_client = None
        if sync_to_tfs and self.tfsUrl and self.tfsToken:
            try:
                from azure.azure_info_handler import AzureInfoHandler
                tfs_client = AzureInfoHandler(self.tfsUrl, self.tfsToken)
            except Exception as e:
                self.logMessage.emit(f"Warning: Failed to initialize TFS client for iteration sync: {e}")

        # If deadline is not given, check if there is an active milestone deadline
        dl = deadline.strip() if deadline else ""
        if not dl:
            milestones = self.get_milestones()
            future_ms = [m.get("target_date") for m in milestones if m.get("target_date")]
            if future_ms:
                dl = max(future_ms)

        if tfs_client:
            res = tfs_client.prepare_weekly_iterations(
                project_id=proj,
                deadline=dl or None,
                start_from=start_from.strip() or None,
                sync_to_tfs=True,
                cache_db=self._cache_db
            )
        else:
            generated = utils.generate_weekly_iterations_advance(
                start_date_or_week=start_from.strip() or None,
                deadline=dl or None
            )
            for item in generated:
                full_path = f"{proj}\\{item['sprint_name']}" if proj else item['sprint_name']
                item["iteration_path"] = full_path
                item["is_server_synced"] = 0
                if self._cache_db:
                    try:
                        self._cache_db.save_cached_iteration(
                            project=proj,
                            name=item["sprint_name"],
                            path=full_path,
                            start_date=item["start_date"],
                            end_date=item["end_date"],
                            year=item["year"],
                            week=item["week"],
                            is_synced=0
                        )
                    except Exception as e:
                        self.logMessage.emit(f"Error saving cached iteration {item['sprint_name']}: {e}")
            res = {
                "total_generated": len(generated),
                "created_on_server": 0,
                "iterations": generated
            }

        self.workItemsChanged.emit()
        self.workloadMatrixChanged.emit()
        self.logMessage.emit(f"Prepared {res['total_generated']} weekly iterations up to deadline {dl or 'default'} (created {res['created_on_server']} on server).")
        return res

    @Slot(str, str, result=list)
    @Slot(str, result=list)
    @Slot(result=list)
    def getProjectedWeeklyIterations(self, deadline: str = "", start_from: str = ""):
        """
        Returns projected weekly iterations list up to the deadline for UI preview.
        """
        dl = deadline.strip() if deadline else ""
        if not dl:
            milestones = self.get_milestones()
            future_ms = [m.get("target_date") for m in milestones if m.get("target_date")]
            if future_ms:
                dl = max(future_ms)
        return utils.generate_weekly_iterations_advance(
            start_date_or_week=start_from.strip() or None,
            deadline=dl or None
        )

    @Slot(int)
    @Slot(str)
    def open_work_item_in_browser(self, work_item_id):
        """
        Opens a work item in the system web browser pointing to Azure DevOps / TFS.
        """
        try:
            clean_id = int(str(work_item_id).lstrip("#"))
        except (ValueError, TypeError):
            self.logMessage.emit(f"Invalid work item ID: {work_item_id}")
            return

        url = ""
        # Try to find cached work item URL
        if self._cache_db:
            try:
                wi = self._cache_db.get_work_item(clean_id)
                if wi and isinstance(wi, dict):
                    raw_s = wi.get("raw_json")
                    if raw_s:
                        raw = json.loads(raw_s)
                        url = raw.get("_links", {}).get("html", {}).get("href", "")
            except Exception:
                pass

        if not url:
            # Construct standard ADO/TFS work item URL
            base_url = (getattr(devops_helper, "AZURE_BASE_URL", "") or "").rstrip("/")
            col = (getattr(devops_helper, "DEFAULT_COLLECTION", "") or "").strip("/")
            proj = (getattr(devops_helper, "DEFAULT_PROJECT", "") or "").strip("/")
            if base_url:
                parts = [base_url]
                if col:
                    parts.append(col)
                if proj:
                    parts.append(proj)
                parts.append(f"_workitems/edit/{clean_id}")
                url = "/".join(parts)

        if url:
            self.open_url(url)
        else:
            self.logMessage.emit(f"Could not construct Azure DevOps URL for Work Item #{clean_id}")

    def _render_sprint_url(self, base_url, col, proj, team, raw_team, view_mode, iteration_path, iteration_leaf, raw_iteration_leaf, clean_id, custom_template=None):
        """
        Renders a sprint URL given components and an optional custom template.
        Supports tokens:
          {base_url} or {server} -> Server base URL (e.g. https://tfs.server.com/tfs)
          {collection}           -> TFS Collection (e.g. DefaultCollection)
          {project}              -> Project Name
          {team}                 -> URL-encoded Team Name
          {raw_team}             -> Unencoded Team Name
          {view_mode}            -> View Mode (taskboard, backlog, iteration)
          {iteration_path}       -> Full encoded iteration subpath (e.g. Project/sprints/Sprint-1)
          {iteration_leaf}       -> Encoded leaf sprint name (e.g. Sprint-1)
          {raw_iteration_leaf}   -> Unencoded leaf sprint name
          {workitem_id} or {id}  -> Work item ID
        """
        import urllib.parse
        import re

        tmpl = custom_template if (custom_template is not None and str(custom_template).strip() != "") else (self._sprint_url_template or "").strip()

        if not tmpl:
            # Default hierarchical Azure DevOps / TFS URL
            encoded_team = urllib.parse.quote(team, safe="")
            v_mode = view_mode if view_mode in ("taskboard", "backlog", "iteration") else "taskboard"
            has_sprint = (
                iteration_leaf
                and iteration_leaf.lower() not in ("unplanned", "none", "backlog", "default", "root", "current", "")
                and iteration_leaf.lower() != proj.lower()
            )
            if has_sprint and iteration_path:
                base_sprint_url = f"{base_url}/{col}/{proj}/_sprints/{v_mode}/{encoded_team}/{iteration_path}"
            elif has_sprint and iteration_leaf:
                base_sprint_url = f"{base_url}/{col}/{proj}/_sprints/{v_mode}/{encoded_team}/{urllib.parse.quote(proj, safe='')}/{urllib.parse.quote(iteration_leaf, safe='')}"
            else:
                base_sprint_url = f"{base_url}/{col}/{proj}/_sprints/{v_mode}/{encoded_team}"

            if clean_id is not None:
                return f"{base_sprint_url}?workitem={clean_id}"
            return base_sprint_url

        # Custom template interpolation
        encoded_team = urllib.parse.quote(team, safe="")
        encoded_leaf = urllib.parse.quote(iteration_leaf, safe="")
        encoded_proj = urllib.parse.quote(proj, safe="")
        encoded_col = urllib.parse.quote(col, safe="")
        id_str = str(clean_id) if clean_id is not None else ""

        rendered = tmpl
        rendered = rendered.replace("{base_url}", base_url).replace("{server}", base_url)
        rendered = rendered.replace("{collection}", col)
        rendered = rendered.replace("{project}", proj)
        rendered = rendered.replace("{team}", encoded_team)
        rendered = rendered.replace("{raw_team}", raw_team or team)
        rendered = rendered.replace("{view_mode}", view_mode)
        rendered = rendered.replace("{iteration_path}", iteration_path or encoded_leaf)
        rendered = rendered.replace("{iteration_leaf}", encoded_leaf)
        rendered = rendered.replace("{raw_iteration_leaf}", raw_iteration_leaf or iteration_leaf)

        has_id_token = ("{workitem_id}" in tmpl) or ("{id}" in tmpl)
        rendered = rendered.replace("{workitem_id}", id_str).replace("{id}", id_str)

        if not has_id_token and clean_id is not None:
            sep = "&" if "?" in rendered else "?"
            rendered = f"{rendered}{sep}workitem={clean_id}"
        elif has_id_token and clean_id is None:
            # Clean up empty ?workitem= or &workitem= or ?id=
            rendered = re.sub(r'[\?&](workitem|id)=(&|$)', r'\2', rendered)
            if rendered.endswith("?") or rendered.endswith("&"):
                rendered = rendered[:-1]

        return rendered

    @Slot(result=str)
    @Slot(str, result=str)
    @Slot(int, result=str)
    @Slot(str, str, result=str)
    @Slot(int, str, result=str)
    @Slot(str, str, str, result=str)
    @Slot(int, str, str, result=str)
    @Slot(str, str, str, str, result=str)
    @Slot(int, str, str, str, result=str)
    @Slot(str, str, str, str, str, result=str)
    @Slot(int, str, str, str, str, result=str)
    def get_sprint_taskboard_url(self, target="", sprint_name="", team_name="", view_mode="taskboard", template=""):
        """
        Constructs the TFS / Azure DevOps Sprint Taskboard URL for a work item, sprint name, or current sprint.
        """
        import urllib.parse
        base_url = (getattr(devops_helper, "AZURE_BASE_URL", "") or "").rstrip("/")
        col = (getattr(devops_helper, "AZURE_COLLECTION", "") or getattr(devops_helper, "DEFAULT_COLLECTION", "") or "").strip("/")
        proj = (getattr(devops_helper, "AZURE_PROJECT_ID", "") or getattr(devops_helper, "DEFAULT_PROJECT", "") or "").strip("/")

        if not (base_url and col and proj):
            # If called for previewing, provide reasonable placeholders
            base_url = base_url or "https://tfs.company.com/tfs"
            col = col or "DefaultCollection"
            proj = proj or "Project"

        team = (team_name or self._tfs_team_name or f"{proj} Team").strip()
        sprint_leaf = ""
        iteration_subpath_parts = []
        clean_id = None

        if target is not None and str(target).strip() != "":
            try:
                clean_id = int(str(target).lstrip("#"))
                if self._cache_db:
                    wi = self._cache_db.get_work_item(clean_id)
                    if wi and isinstance(wi, dict):
                        ipath = wi.get("iteration_path") or ""
                        apath = wi.get("area_path") or ""
                        raw_s = wi.get("raw_json")
                        if (not ipath or not apath) and raw_s and isinstance(raw_s, str):
                            try:
                                raw = json.loads(raw_s)
                                fields = raw.get("fields", {})
                                if not ipath:
                                    ipath = fields.get("System.IterationPath") or ""
                                if not apath:
                                    apath = fields.get("System.AreaPath") or ""
                            except Exception:
                                pass
                        if ipath:
                            i_parts = [p for p in ipath.replace("\\", "/").strip("/").split("/") if p]
                            if i_parts:
                                sprint_leaf = i_parts[-1]
                                iteration_subpath_parts = i_parts if i_parts[0].lower() == proj.lower() else [proj] + i_parts
            except (ValueError, TypeError):
                t_parts = [p for p in str(target).replace("\\", "/").strip("/").split("/") if p]
                if t_parts:
                    sprint_leaf = t_parts[-1]
                    iteration_subpath_parts = t_parts if t_parts[0].lower() == proj.lower() else [proj] + t_parts

        if sprint_name:
            s_parts = [p for p in str(sprint_name).replace("\\", "/").strip("/").split("/") if p]
            if s_parts:
                sprint_leaf = s_parts[-1]
                if not iteration_subpath_parts:
                    iteration_subpath_parts = s_parts if s_parts[0].lower() == proj.lower() else [proj] + s_parts

        if not team:
            team = f"{proj} Team"

        has_specific_sprint = (
            sprint_leaf
            and sprint_leaf.lower() not in ("unplanned", "none", "backlog", "default", "root", "current", "")
            and sprint_leaf.lower() != proj.lower()
        )

        encoded_sprint_path = ""
        if has_specific_sprint and iteration_subpath_parts:
            encoded_sprint_path = "/".join(urllib.parse.quote(p, safe="") for p in iteration_subpath_parts)
        elif has_specific_sprint and sprint_leaf:
            encoded_sprint_path = f"{urllib.parse.quote(proj, safe='')}/{urllib.parse.quote(sprint_leaf, safe='')}"

        return self._render_sprint_url(
            base_url=base_url,
            col=col,
            proj=proj,
            team=team,
            raw_team=team,
            view_mode=view_mode if view_mode in ("taskboard", "backlog", "iteration") else "taskboard",
            iteration_path=encoded_sprint_path,
            iteration_leaf=sprint_leaf if has_specific_sprint else "",
            raw_iteration_leaf=sprint_leaf if has_specific_sprint else "",
            clean_id=clean_id,
            custom_template=template,
        )

    @Slot(result=str)
    @Slot(str, result=str)
    @Slot(str, str, result=str)
    @Slot(str, str, str, result=str)
    @Slot(str, str, str, str, result=str)
    @Slot(str, str, str, str, str, result=str)
    def preview_sprint_url(self, target="", sprint_name="", team_name="", template="", view_mode="taskboard"):
        """
        Renders a preview of the sprint taskboard URL without opening a browser.
        """
        return self.get_sprint_taskboard_url(target=target, sprint_name=sprint_name, team_name=team_name, view_mode=view_mode, template=template)

    @Slot()
    @Slot(str)
    @Slot(str, str)
    @Slot(str, str, str)
    @Slot(str, str, str, str)
    @Slot(str, str, str, str, str)
    def test_open_sprint_url(self, target="", sprint_name="", team_name="", template="", view_mode="taskboard"):
        """
        Renders the sprint URL using the given template and opens it in the system browser for immediate validation.
        """
        url = self.get_sprint_taskboard_url(target=target, sprint_name=sprint_name, team_name=team_name, view_mode=view_mode, template=template)
        if url:
            s_label = sprint_name or str(target) or "Sprint"
            logger.info(f"Testing Sprint URL in browser: {url}")
            self.logMessage.emit(f"Testing Sprint URL ({s_label}): {url}")
            self.open_url(url)
        else:
            self.logMessage.emit("Could not construct test Sprint URL (check Server URL and Project settings).")

    @Slot(str)
    @Slot(int)
    @Slot(str, str)
    @Slot(int, str)
    @Slot(str, str, str)
    @Slot(int, str, str)
    def open_sprint_in_browser(self, target="", sprint_name="", team_name=""):
        """
        Opens the TFS / Azure DevOps Sprint Taskboard page in the system web browser.
        """
        url = self.get_sprint_taskboard_url(target, sprint_name, team_name)
        if url:
            s_label = sprint_name or str(target)
            logger.info(f"Opening Sprint Taskboard in browser: {url}")
            self.logMessage.emit(f"Opening Sprint Taskboard in browser ({s_label})...")
            self.open_url(url)
        else:
            self.logMessage.emit("Could not construct Azure DevOps Sprint URL (check Server URL and Project settings).")

    @Slot(int, str, result=bool)
    @Slot(int, result=bool)
    def set_shift_review_status(self, shift_id, status="accepted"):
        """Updates the review policy status of a single shift event."""
        if not self._cache_db:
            return False
        ok = self._cache_db.update_shift_review_status(shift_id, status=status)
        if ok:
            self.iterationShiftsChanged.emit()
            self.logMessage.emit(f"Shift #{shift_id} marked as {status}.")
        return ok

    @Slot(int, str, result=bool)
    @Slot(int, result=bool)
    def set_work_item_shifts_review_status(self, work_item_id, status="accepted"):
        """Updates review status for all shift events of a work item."""
        if not self._cache_db:
            return False
        ok = self._cache_db.update_work_item_shifts_review_status(work_item_id, status=status)
        if ok:
            self.iterationShiftsChanged.emit()
            self.logMessage.emit(f"All shifts for Work Item #{work_item_id} marked as {status}.")
        return ok

    @Slot(str, result=int)
    @Slot(result=int)
    def bulk_set_all_shifts_review_status(self, status="accepted"):
        """Bulk updates all shifts to the specified review status."""
        if not self._cache_db:
            return 0
        count = self._cache_db.update_all_shifts_review_status(status=status)
        self.iterationShiftsChanged.emit()
        self.logMessage.emit(f"Bulk updated {count} shift(s) to '{status}'.")
        return count

    @Slot()
    @Slot(str)
    def generate_rescheduling_report_async(self, review_filter=""):
        """Generates Sprint Rescheduling and Moved Items Markdown & CSV report asynchronously."""
        if self._is_busy:
            return

        r_stat = None if review_filter in ("", "all") else review_filter.strip().lower()
        reports_dir = self.get_effective_reports_dir()
        md_path = os.path.join(reports_dir, "RESCHEDULING_REPORT.md")
        csv_path = os.path.join(reports_dir, "RESCHEDULING_REPORT.csv")

        def _work(worker):
            worker.log_message.emit("Generating Sprint Rescheduling & Moved Items Report...")
            import generate_rescheduling_report
            res = generate_rescheduling_report.generate_rescheduling_report(
                self._cache_db,
                output_md=md_path,
                output_csv=csv_path,
                review_status=r_stat
            )
            worker.log_message.emit(f"Rescheduling Report saved: {md_path} and {csv_path}")
            return f"Rescheduling report generated successfully ({res['total_moved_items']} moved items)"

        self._run_worker(_work, "Generating Rescheduling Report...")

    @Slot()
    def open_rescheduling_report_markdown(self):
        """Opens generated rescheduling report markdown file."""
        reports_dir = self.get_effective_reports_dir()
        path = os.path.join(reports_dir, "RESCHEDULING_REPORT.md")
        if not os.path.exists(path):
            path = os.path.join(os.getcwd(), "RESCHEDULING_REPORT.md")
        if os.path.exists(path):
            self.open_path_in_explorer(path)
        else:
            self.logMessage.emit(f"Report file does not exist: {path}. Please generate it first.")

    @Slot()
    def open_rescheduling_report_csv(self):
        """Opens generated rescheduling report CSV file."""
        reports_dir = self.get_effective_reports_dir()
        path = os.path.join(reports_dir, "RESCHEDULING_REPORT.csv")
        if not os.path.exists(path):
            path = os.path.join(os.getcwd(), "RESCHEDULING_REPORT.csv")
        if os.path.exists(path):
            self.open_path_in_explorer(path)
        else:
            self.logMessage.emit(f"Report file does not exist: {path}. Please generate it first.")

    def _run_worker(self, task_func, busy_msg="Working...", on_success=None, on_error=None, skip_full_refresh=False):
        logger.info(f"Starting background task: {busy_msg}")
        self.reset_auto_sync_timer()
        self._progress = 0
        self.progressChanged.emit()
        self._set_busy(True, busy_msg)
        self._worker = TaskWorker(task_func)
        self._worker.progress.connect(self._on_worker_progress)
        self._worker.log_message.connect(self._on_worker_log)
        self._worker.finished_task.connect(
            lambda success, result: self._on_worker_finished(
                success,
                result,
                on_success=on_success,
                on_error=on_error,
                skip_full_refresh=skip_full_refresh,
            )
        )
        self._worker.start()
        return self._worker

    def _run_release_doc_worker(self, task_func, label="Generating release document..."):
        """Runs a release-document generation task on a dedicated worker independent of global background jobs."""
        if getattr(self, "_is_generating_release_doc", False):
            return None

        logger.info(f"Starting release document task: {label}")
        self._is_generating_release_doc = True
        self.isGeneratingReleaseDocChanged.emit()

        def _on_release_doc_finished(success, result):
            self._is_generating_release_doc = False
            self._release_doc_worker = None
            self.isGeneratingReleaseDocChanged.emit()
            if success:
                msg = result if isinstance(result, str) and result else "Release document generated"
                logger.info(f"[COMPLETED] {msg}")
                self.logMessage.emit(f"✅ {msg}")
            else:
                err_text = str(result or "Unknown error")
                logger.error(f"[FAILED] {err_text}")
                self.logMessage.emit(f"❌ {err_text}")

        worker = TaskWorker(task_func)
        self._release_doc_worker = worker
        worker.log_message.connect(self._on_worker_log)
        worker.finished_task.connect(_on_release_doc_finished)
        worker.start()
        return worker

    def _on_worker_progress(self, percent, message):
        self._progress = percent
        self.progressChanged.emit()
        if message:
            self._status_message = message
            self.statusMessageChanged.emit()

    def _on_worker_log(self, msg):
        logger.info(msg)

    def _on_worker_finished(self, success, result_msg, on_success=None, on_error=None, skip_full_refresh=False):
        self._progress = 100 if success else 0
        self.progressChanged.emit()
        self.reset_auto_sync_timer()

        should_skip_refresh = skip_full_refresh or (
            isinstance(result_msg, dict) and bool(result_msg.get("_skip_full_refresh"))
        )
        if isinstance(result_msg, dict) and "work_items" in result_msg:
            self._apply_computed_cache_data(result_msg)
        elif not should_skip_refresh:
            self.refresh_all_data()

        if success:
            self._set_busy(False, "Ready")
            if isinstance(result_msg, str):
                log_text = result_msg
            elif isinstance(result_msg, dict) and result_msg.get("message"):
                log_text = result_msg["message"]
            else:
                log_text = "Completed successfully"
            logger.info(f"[COMPLETED] {log_text}")
            if on_success:
                try:
                    on_success(result_msg)
                except Exception as e:
                    logger.error(f"Error in on_success callback: {e}")
        else:
            err_text = str(result_msg or "Unknown error")
            logger.error(f"[FAILED] {err_text}")
            err_lower = err_text.lower()
            if any(k in err_lower for k in ("lost connection", "connection refused", "connection reset", "connection timed out", "connection aborted", "no connection", "unreachable", "timed out", "server unavailable", "bad gateway")):
                status_txt = f"❌ Lost connection to repository server: {err_text}"
                self._set_busy(False, status_txt)
                self.logMessage.emit(f"❌ Synchronization stopped: {err_text}")
                self.connectionLost.emit(err_text)
            elif "abort" in err_lower or "cancel" in err_lower:
                self._set_busy(False, "⏹️ Synchronization cancelled by user")
            else:
                self._set_busy(False, f"⚠️ Sync failed: {err_text}")
                self.logMessage.emit(f"⚠️ Task failed: {err_text}")
            if on_error:
                try:
                    on_error(result_msg)
                except Exception as e:
                    logger.error(f"Error in on_error callback: {e}")
        self._worker = None

    @Slot()
    def abort_sync(self):
        """Cancels the currently running background synchronization or task."""
        if self._worker and self._worker.isRunning():
            logger.info("User requested task cancellation via GUI.")
            self._worker.cancel()
            self._status_message = "⏹️ Aborting sync..."
            self.statusMessageChanged.emit()

    @Slot()
    def cancel_active_task(self):
        """Alias for abort_sync."""
        self.abort_sync()

    @Slot()
    def open_db_folder(self):
        """Opens the directory containing the SQLite database cache in Windows File Explorer."""
        if self._db_path:
            folder = os.path.dirname(os.path.abspath(self._db_path))
            self.open_path_in_explorer(folder)

    @Slot()
    def reconnect_cache(self):
        """Re-initializes the cache handler and reloads all data asynchronously."""
        self.logMessage.emit("Reconnecting database cache...")
        self._init_cache()
        self.startup_load_async()
        self.logMessage.emit(f"Database cache connected: {self._db_path}")

    @Slot(result=list)
    def get_available_databases(self):
        """Scans database directory and workspace root for SQLite cache databases quickly."""
        if not hasattr(self, "_db_scan_cache"):
            self._db_scan_cache = {}

        search_dirs = []
        primary_db_dir = self._get_db_directory()
        if primary_db_dir:
            search_dirs.append(primary_db_dir)
        cwd_dir = os.getcwd()
        if cwd_dir not in search_dirs:
            search_dirs.append(cwd_dir)
        try:
            cfg = self._prune_missing_database_references()
            if isinstance(cfg, dict):
                for rdb in cfg.get("recent_databases", []) or []:
                    if rdb and os.path.isfile(rdb) and os.path.dirname(rdb):
                        rdir = os.path.dirname(os.path.abspath(rdb))
                        if rdir not in search_dirs:
                            search_dirs.append(rdir)
        except Exception:
            pass
        found = {}
        for sdir in search_dirs:
            if not sdir or not os.path.exists(sdir):
                continue
            try:
                for fname in os.listdir(sdir):
                    if fname.endswith(".db"):
                        full_path = os.path.abspath(os.path.join(sdir, fname))
                        if full_path not in found:
                            try:
                                size_bytes = os.path.getsize(full_path)
                                mtime = os.path.getmtime(full_path)
                            except OSError:
                                continue

                            mtime_str = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
                            cache_key = (full_path, mtime, size_bytes)
                            
                            if cache_key in self._db_scan_cache:
                                proj_name = self._db_scan_cache[cache_key]
                            else:
                                proj_name = ""
                                try:
                                    import sqlite3
                                    conn = sqlite3.connect(full_path, timeout=0.5)
                                    conn.row_factory = sqlite3.Row
                                    cur = conn.cursor()
                                    cur.execute("PRAGMA busy_timeout=500")
                                    # Try to fetch project name from projects or project_config table
                                    try:
                                        p_row = cur.execute("SELECT name FROM projects ORDER BY last_synced_at DESC LIMIT 1").fetchone()
                                        if p_row and p_row["name"]:
                                            proj_name = p_row["name"]
                                    except sqlite3.OperationalError:
                                        pass
                                    if not proj_name:
                                        try:
                                            cfg_row = cur.execute("SELECT value FROM project_config WHERE key = 'project_name' LIMIT 1").fetchone()
                                            if cfg_row and cfg_row["value"]:
                                                proj_name = cfg_row["value"]
                                        except sqlite3.OperationalError:
                                            pass
                                    conn.close()
                                except Exception:
                                    pass

                                if not proj_name:
                                    bname = os.path.splitext(fname)[0]
                                    if bname.startswith("tfs_cache_"):
                                        proj_name = bname.replace("tfs_cache_", "")
                                    else:
                                        proj_name = "Custom Database"

                                self._db_scan_cache[cache_key] = proj_name

                            is_active = (os.path.abspath(self._db_path) == full_path) if self._db_path else False
                            found[full_path] = {
                                "name": fname,
                                "path": full_path,
                                "size_mb": f"{size_bytes / (1024 * 1024):.2f} MB",
                                "modified": mtime_str,
                                "project": proj_name,
                                "is_active": is_active
                            }
            except Exception as e:
                logger.warning(f"Error scanning directory {sdir} for db files: {e}")

        if not found and getattr(self, "_db_path", None) and self._db_path != ":memory:":
            full_path = os.path.abspath(self._db_path)
            fname = os.path.basename(full_path)
            bname = os.path.splitext(fname)[0]
            proj_name = self.selectedProject or (bname.replace("tfs_cache_", "") if bname.startswith("tfs_cache_") else "Default")
            found[full_path] = {
                "name": fname,
                "path": full_path,
                "size_mb": "0.00 MB",
                "modified": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "project": proj_name,
                "is_active": True,
            }
        return list(found.values())

    @Slot(result=str)
    def browse_database_file(self):
        """Opens native file dialog to select an existing SQLite database."""
        try:
            from PySide6.QtWidgets import QFileDialog
            db_dir = self._get_db_directory()
            initial_dir = db_dir if db_dir and os.path.exists(db_dir) else os.getcwd()
            file_path, _ = QFileDialog.getOpenFileName(
                None, "Select SQLite Database", initial_dir, "SQLite Database Files (*.db);;All Files (*.*)"
            )
            return file_path or ""
        except Exception as e:
            logger.error(f"Error opening file dialog: {e}")
            return ""

    def _stop_active_worker_for_db_switch(self):
        """Cancels and detaches any running background worker before switching the active database."""
        if getattr(self, "_worker", None) is not None:
            old_worker = self._worker
            self._worker = None
            try:
                old_worker.cancel()
            except Exception:
                pass
            for sig_name in ("progress", "log_message", "finished_task"):
                sig = getattr(old_worker, sig_name, None)
                if sig is not None:
                    try:
                        sig.disconnect()
                    except Exception:
                        pass
            if not hasattr(self, "_retired_workers"):
                self._retired_workers = []
            if old_worker.isRunning():
                self._retired_workers.append(old_worker)
                old_worker.finished.connect(
                    lambda w=old_worker: self._retired_workers.remove(w) if w in self._retired_workers else None
                )
        self._set_busy(False, "Ready")

    @Slot(str, result=str)
    def get_default_db_path(self, project_name=""):
        """Returns the default SQLite cache database path in the same folder as the original database file."""
        clean_pname = (project_name or "").strip() or "new"
        base_dir = self._get_db_directory()
        return os.path.abspath(os.path.join(base_dir, f"tfs_cache_{clean_pname}.db"))

    @Slot(str, result=str)
    def browse_new_db_path(self, suggested_name=""):
        """Opens native file dialog to choose path for a new database."""
        try:
            from PySide6.QtWidgets import QFileDialog
            db_dir = self._get_db_directory()
            initial_dir = db_dir if db_dir and os.path.exists(db_dir) else os.getcwd()
            if not suggested_name:
                suggested_name = "tfs_cache_new.db"
            elif not suggested_name.endswith(".db"):
                suggested_name += ".db"
            default_path = os.path.join(initial_dir, suggested_name)
            file_path, _ = QFileDialog.getSaveFileName(
                None, "Choose New SQLite Database Path", default_path, "SQLite Database (*.db)"
            )
            return file_path or ""
        except Exception as e:
            logger.error(f"Error opening save file dialog: {e}")
            return ""

    @Slot(result=str)
    def browse_milestone_import_file(self):
        """Opens native file dialog to select an Excel/CSV/JSON milestone file to import."""
        try:
            from PySide6.QtWidgets import QFileDialog
            initial_dir = devops_helper.BASE_FOLDER if devops_helper.BASE_FOLDER and os.path.exists(devops_helper.BASE_FOLDER) else os.getcwd()
            file_path, _ = QFileDialog.getOpenFileName(
                None, "Select Milestones File to Import", initial_dir,
                "Milestones Files (*.xlsx *.xls *.csv *.json);;Excel Spreadsheets (*.xlsx *.xls);;CSV Files (*.csv);;JSON Files (*.json);;All Files (*.*)"
            )
            return file_path or ""
        except Exception as e:
            logger.error(f"Error opening import file dialog: {e}")
            return ""

    @Slot(result=str)
    def browseMilestoneImportFile(self):
        """CamelCase alias for browse_milestone_import_file."""
        return self.browse_milestone_import_file()

    @Slot(result=str)
    def browse_milestone_export_path(self):
        """Opens native file dialog to select save destination for CSV milestone export."""
        try:
            from PySide6.QtWidgets import QFileDialog
            initial_dir = devops_helper.BASE_FOLDER if devops_helper.BASE_FOLDER and os.path.exists(devops_helper.BASE_FOLDER) else os.getcwd()
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            default_path = os.path.join(initial_dir, f"MILESTONES_EXPORT_{timestamp}.csv")
            file_path, _ = QFileDialog.getSaveFileName(
                None, "Export Milestones to CSV", default_path,
                "CSV Spreadsheet (*.csv);;All Files (*.*)"
            )
            return file_path or ""
        except Exception as e:
            logger.error(f"Error opening export file dialog: {e}")
            return ""

    @Slot(result=str)
    def browseMilestoneExportPath(self):
        """CamelCase alias for browse_milestone_export_path."""
        return self.browse_milestone_export_path()

    @Slot(str, result=bool)
    def switch_database(self, new_db_path):
        """Switches active database to selected path and reloads data."""
        if not new_db_path:
            return False
        abs_path = os.path.abspath(new_db_path)
        if not os.path.exists(abs_path):
            logger.error(f"Database file does not exist: {abs_path}")
            self._prune_missing_database_references()
            self.settingsChanged.emit()
            return False

        try:
            self._stop_active_worker_for_db_switch()
            self._is_ephemeral_init_cache = False
            self._db_path = abs_path
            self._cache_db = AzureDevOpsCache(abs_path)
            self._stats["db_path"] = abs_path
            self._selected_project = ""
            self._project_id = ""
            self._stats["project_name"] = ""
            devops_helper.AZURE_PROJECT_ID = ""
            self._invalidate_all_db_property_caches()

            # Load project configuration stored in the database if available
            self._load_project_config_from_db(self._cache_db)

            # Detect project name from database
            with self._cache_db._connection() as conn:
                p_row = conn.execute("SELECT name FROM projects ORDER BY last_synced_at DESC LIMIT 1").fetchone()
                if p_row and p_row["name"]:
                    devops_helper.AZURE_PROJECT_ID = p_row["name"]
                    self._project_id = p_row["name"]
                    self._selected_project = ""
                    self._stats["project_name"] = p_row["name"]
                elif not self._stats.get("project_name"):
                    base_name = os.path.splitext(os.path.basename(abs_path))[0]
                    if base_name.startswith("tfs_cache_"):
                        p_name = base_name.replace("tfs_cache_", "")
                        devops_helper.AZURE_PROJECT_ID = p_name
                        self._project_id = p_name
                        self._selected_project = ""
                        self._stats["project_name"] = p_name

            cfg = self._prune_missing_database_references(persist=False)
            cfg["db_path"] = abs_path
            cfg["project_id"] = self._stats["project_name"]
            cfg["project_name"] = self._stats["project_name"]
            recent_dbs = [p for p in cfg.get("recent_databases", []) if os.path.isfile(p)]
            if abs_path in recent_dbs:
                recent_dbs.remove(abs_path)
            recent_dbs.insert(0, abs_path)
            cfg["recent_databases"] = recent_dbs[:10]
            _save_user_settings(cfg)

            resolved_reports_dir = self._resolve_project_reports_dir()
            self._reports_dir = os.path.normpath(resolved_reports_dir) if resolved_reports_dir else ""
            devops_helper.BASE_FOLDER = self._reports_dir if self._reports_dir else utils.get_reports_dir()

            self.startup_load_async()
            self.reportsDirChanged.emit()
            self.settingsChanged.emit()
            self.migrationSettingsChanged.emit()
            self.statsChanged.emit()
            logger.info(f"Switched active database to: {abs_path} (Project: {self._stats['project_name']})")
            return True
        except Exception as e:
            logger.error(f"Error switching database to {abs_path}: {e}", exc_info=True)
            return False

    @Slot(result="QVariantMap")
    def get_project_config(self):
        """Returns all configuration key-values stored in the active project database."""
        if self._cache_db:
            return self._cache_db.get_all_config()
        return {}

    @Slot(str, str, result=bool)
    def set_project_config(self, key, value):
        """Updates a configuration key-value in the active project database."""
        if not self._cache_db or not key:
            return False
        try:
            self._cache_db.set_config(key, value)
            self._load_project_config_from_db(self._cache_db)
            self.settingsChanged.emit()
            return True
        except Exception as e:
            logger.error(f"Error setting project config '{key}': {e}")
            return False

    def _enrich_work_items_with_milestones(self, items=None, all_wis_map=None):
        """Enriches self._work_items with direct and inherited milestone associations."""
        target_items = items if items is not None else self._work_items
        if not target_items:
            return
        all_milestones = self.get_milestones()
        milestones_by_date = {m.get("target_date"): m for m in all_milestones if m.get("target_date")}
        if all_wis_map is None:
            all_wis_map = {w["id"]: w for w in target_items}

        # First pass: direct milestone match (TargetMilestone AreaPath / Tag / Configured Milestone)
        for item in target_items:
            matched_m = utils.match_work_item_to_milestone(item, all_milestones, milestones_by_date)
            if matched_m:
                item["milestone_name"] = matched_m.get("name", "")
                item["milestone_icon"] = matched_m.get("category_icon", "🚩")
                item["milestone_color"] = matched_m.get("category_color", "#f0883e")
                item["milestone_bg"] = matched_m.get("category_bg_color", "#3d2800")
                item["milestone_category"] = matched_m.get("category_name", "Target Milestone")
                item["milestone_start_date"] = matched_m.get("start_date") or matched_m.get("target_date") or ""
                item["milestone_end_date"] = matched_m.get("end_date") or item["milestone_start_date"]
                item["milestone_date_display"] = matched_m.get("date_display") or item["milestone_start_date"]
                item["milestone_is_multi_day"] = matched_m.get("is_multi_day", False)
                item["has_direct_milestone"] = True
                item["has_milestone"] = True
                item["effective_milestone_name"] = matched_m.get("name", "")
                item["is_milestone_inherited"] = False
                # If matched through AreaPath or if work item has no target_date, set target_date to Monday
                if matched_m.get("is_area_path_milestone") or not item.get("target_date"):
                    if matched_m.get("target_date"):
                        item["target_date"] = matched_m["target_date"]
                        item["deadline_str"] = matched_m["target_date"]
            else:
                item["milestone_name"] = ""
                item["milestone_icon"] = ""
                item["milestone_color"] = ""
                item["milestone_bg"] = ""
                item["milestone_category"] = ""
                item["milestone_start_date"] = ""
                item["milestone_end_date"] = ""
                item["milestone_date_display"] = ""
                item["milestone_is_multi_day"] = False
                item["has_direct_milestone"] = False
                item["has_milestone"] = False
                item["effective_milestone_name"] = ""
                item["is_milestone_inherited"] = False

        # Second pass: inherit milestone from parent/ancestor container if child has no direct milestone
        for item in target_items:
            if not item["has_milestone"]:
                curr_pid = item.get("parent_id")
                visited = set()
                while curr_pid and curr_pid in all_wis_map and curr_pid not in visited:
                    visited.add(curr_pid)
                    p_item = all_wis_map[curr_pid]
                    if p_item.get("has_direct_milestone") or p_item.get("has_milestone"):
                        item["milestone_name"] = p_item.get("milestone_name", "")
                        item["milestone_icon"] = p_item.get("milestone_icon", "")
                        item["milestone_color"] = p_item.get("milestone_color", "")
                        item["milestone_bg"] = p_item.get("milestone_bg", "")
                        item["milestone_category"] = p_item.get("milestone_category", "")
                        item["milestone_start_date"] = p_item.get("milestone_start_date", "")
                        item["milestone_end_date"] = p_item.get("milestone_end_date", "")
                        item["milestone_date_display"] = p_item.get("milestone_date_display", "")
                        item["milestone_is_multi_day"] = p_item.get("milestone_is_multi_day", False)
                        item["has_direct_milestone"] = False
                        item["has_milestone"] = True
                        item["effective_milestone_name"] = p_item.get("effective_milestone_name", "") or p_item.get("milestone_name", "")
                        item["is_milestone_inherited"] = True
                        if not item.get("target_date") and p_item.get("target_date"):
                            item["target_date"] = p_item["target_date"]
                            item["deadline_str"] = p_item["target_date"]
                        break
                    curr_pid = p_item.get("parent_id")

        # Third pass: precalculate lowercase search text index for fast QML and backend filtering
        for item in target_items:
            search_parts = [
                str(item.get("id") or ""),
                item.get("title") or "",
                item.get("state") or "",
                item.get("type") or "",
                item.get("assigned_to") or "",
                item.get("tags") or "",
                item.get("iteration_name") or "",
                item.get("iteration_path") or "",
                item.get("area_path") or "",
                item.get("team_name") or "",
                item.get("milestone_name") or "",
                item.get("effective_milestone_name") or "",
                item.get("milestone_category") or "",
                item.get("pbs_code") or "",
                item.get("pbs_category") or "",
                item.get("level1_display") or "",
                item.get("level2_display") or "",
                item.get("prio_tag") or "",
                item.get("target_date") or "",
                item.get("parent_title") or "",
                str(item.get("parent_id") or "")
            ]
            item["_search_text"] = " ".join(p for p in search_parts if p).lower()

    @Slot(result=list)
    def get_milestones(self):
        """Returns all milestones discovered from Area Paths (*\\TargetMilestone\\<Year>_<Week> Title Format) combined with configured milestones for GANTT visualization."""
        if self._cached_milestones is not None:
            return self._cached_milestones

        all_paths = set()
        if hasattr(self, "_all_discovered_area_paths") and self._all_discovered_area_paths:
            for p in self._all_discovered_area_paths:
                if p:
                    all_paths.add(p)
        if hasattr(self, "_work_items") and self._work_items:
            for wi in self._work_items:
                ap = wi.get("area_path")
                if ap:
                    all_paths.add(ap)

        area_milestones = utils.extract_milestones_from_area_paths(all_paths)

        db_milestones = []
        if self._cache_db:
            try:
                db_milestones = self._cache_db.get_milestones()
            except Exception:
                db_milestones = []

        # Merge, prioritizing area path milestones while preserving categories and custom metadata
        merged_map = {}
        for m in area_milestones:
            merged_map[m["name"].lower()] = dict(m)

        for dm in db_milestones:
            k = (dm.get("name") or "").lower()
            if k not in merged_map:
                merged_map[k] = dict(dm)
            else:
                if dm.get("category_name"):
                    merged_map[k]["category_name"] = dm.get("category_name")
                if dm.get("category_icon"):
                    merged_map[k]["category_icon"] = dm.get("category_icon")
                if dm.get("category_color"):
                    merged_map[k]["category_color"] = dm.get("category_color")
                if dm.get("category_bg_color"):
                    merged_map[k]["category_bg_color"] = dm.get("category_bg_color")

        self._cached_milestones = sorted(merged_map.values(), key=lambda x: (x.get("target_date") or "", x.get("name") or ""))
        return self._cached_milestones

    @Slot(result=list)
    def get_coming_milestones(self):
        """Returns configured milestones starting from the current week sorted ascending by target date."""
        if self._cached_coming_milestones is not None:
            return self._cached_coming_milestones
        all_milestones = self.get_milestones()
        cur_year, cur_week, _ = datetime.now().isocalendar()
        _, _, cur_start_str, cur_end_str = utils.get_sprint_date_range(cur_year, cur_week)

        coming = []
        today = datetime.now().date()
        for m in all_milestones:
            m_start = (m.get("target_date") or m.get("start_date") or "").split("T")[0].split(" ")[0].strip()
            m_end = (m.get("end_date") or m_start).split("T")[0].split(" ")[0].strip()
            is_coming = False
            if cur_start_str and m_end:
                if m_end >= cur_start_str:
                    is_coming = True
            elif m_start:
                try:
                    s_obj = datetime.strptime(m_start, "%Y-%m-%d").date()
                    sy, sw, _ = s_obj.isocalendar()
                    if (sy, sw) >= (cur_year, cur_week):
                        is_coming = True
                except Exception:
                    pass

            if is_coming:
                m_copy = dict(m)
                is_cw = False
                if cur_start_str and cur_end_str and m_start and m_end:
                    if m_start <= cur_end_str and m_end >= cur_start_str:
                        is_cw = True
                m_copy["is_current_week"] = is_cw

                if m_start:
                    try:
                        t_d = datetime.strptime(m_start, "%Y-%m-%d").date()
                        diff_days = (t_d - today).days
                        m_copy["days_until"] = diff_days
                        if is_cw:
                            m_copy["relative_label"] = "This week"
                        elif 0 < diff_days <= 7:
                            m_copy["relative_label"] = "Next week"
                        elif diff_days > 7:
                            m_copy["relative_label"] = f"In {diff_days}d"
                        elif diff_days == 0:
                            m_copy["relative_label"] = "Today"
                        else:
                            m_copy["relative_label"] = m_start
                    except Exception:
                        m_copy["days_until"] = 0
                        m_copy["relative_label"] = m_start
                else:
                    m_copy["days_until"] = 0
                    m_copy["relative_label"] = ""
                coming.append(m_copy)

        coming.sort(key=lambda x: (x.get("target_date") or "", x.get("name") or ""))
        self._cached_coming_milestones = coming
        return coming

    @Slot(result=list)
    def getAvailableTeams(self):
        """Returns a sorted list of unique team names across work items, config, and milestones."""
        teams = set()
        if self._tfs_team_name:
            teams.add(self._tfs_team_name.strip())
        if self._work_items:
            for wi in self._work_items:
                t = (wi.get("team_name") or "").strip()
                if t:
                    teams.add(t)
        if self._cache_db:
            for m in self._cache_db.get_milestones():
                t = (m.get("team") or "").strip()
                if t:
                    teams.add(t)
        return sorted([t for t in teams if t])

    @Slot(result=list)
    def get_available_teams(self):
        """Snake_case alias for getAvailableTeams."""
        return self.getAvailableTeams()

    @Slot(str, str, str, str, int, str, str, result=dict)
    @Slot(str, str, str, str, int, str, result=dict)
    @Slot(str, str, str, str, int, result=dict)
    @Slot(str, str, str, str, result=dict)
    def save_milestone(self, name, target_date, category_id, description="", milestone_id=0, end_date="", team=""):
        """Creates or updates a milestone, supporting single-day or multi-day date ranges and team assignment."""
        if not self._cache_db:
            return {"success": False, "error": "No database connected"}
        clean_name = (name or "").strip()
        clean_date = (target_date or "").strip()
        clean_end_date = (end_date or "").strip()
        clean_team = (team or "").strip()
        if not clean_name:
            return {"success": False, "error": "Milestone name is required"}
        if not clean_date:
            return {"success": False, "error": "Target date is required"}

        try:
            m_id = self._cache_db.save_milestone(clean_name, clean_date, category_id, description, milestone_id, clean_end_date, clean_team)
            self._enrich_work_items_with_milestones()
            self.milestonesChanged.emit()
            self.workloadMatrixChanged.emit()
            self.workItemsChanged.emit()
            return {"success": True, "id": m_id}
        except Exception as e:
            logger.error(f"Error saving milestone: {e}")
            return {"success": False, "error": str(e)}

    @Slot(int, result=bool)
    def delete_milestone(self, milestone_id):
        """Deletes a milestone."""
        if not self._cache_db:
            return False
        res = self._cache_db.delete_milestone(milestone_id)
        if res:
            self._enrich_work_items_with_milestones()
            self.milestonesChanged.emit()
            self.workloadMatrixChanged.emit()
            self.workItemsChanged.emit()
        return res

    @Slot(result=int)
    def prefillMilestonesFromWorkItems(self):
        """Scans all work items in the database for Target:<TargetShortName> tags and pre-fills milestones."""
        if not self._cache_db:
            return 0
        try:
            new_milestones = self._cache_db.discover_and_prefill_milestones_from_work_items()
            if new_milestones:
                self._enrich_work_items_with_milestones()
                self.milestonesChanged.emit()
                self.workloadMatrixChanged.emit()
                self.workItemsChanged.emit()
            return len(new_milestones) if isinstance(new_milestones, list) else 0
        except Exception as e:
            logger.error(f"Error prefilling milestones from work items: {e}")
            return 0

    @Slot(result=int)
    def prefill_milestones_from_work_items(self):
        """Snake_case alias for prefillMilestonesFromWorkItems."""
        return self.prefillMilestonesFromWorkItems()

    @Slot(str, result="QVariantMap")
    @Slot(result="QVariantMap")
    def exportMilestonesToExcel(self, file_path=""):
        """
        Exports all project milestones (with Team, Category, Start/End Dates, and Week Range) to a CSV spreadsheet (.csv).
        Never exports to binary XLSX format.
        """
        try:
            import csv

            milestones = self.get_milestones() or []
            target_path = file_path or ""
            if target_path.startswith("file:///"):
                target_path = target_path.replace("file:///", "")
                if os.name == "nt" and target_path.startswith("/"):
                    target_path = target_path[1:]

            if not target_path:
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                target_dir = devops_helper.BASE_FOLDER if os.path.exists(devops_helper.BASE_FOLDER) else os.getcwd()
                target_path = os.path.join(target_dir, f"MILESTONES_EXPORT_{timestamp}.csv")

            if target_path.lower().endswith(".xlsx"):
                target_path = target_path[:-5] + ".csv"
            elif not target_path.lower().endswith(".csv"):
                target_path = target_path + ".csv"

            target_path = os.path.abspath(target_path)
            os.makedirs(os.path.dirname(target_path), exist_ok=True)

            headers = [
                "ID",
                "Milestone Name",
                "Team",
                "Category",
                "Start Date",
                "End Date",
                "Start Week",
                "End Week",
                "Week Range",
                "Duration (Days)",
                "Description"
            ]

            with open(target_path, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f, delimiter=";", quoting=csv.QUOTE_MINIMAL)
                writer.writerow(headers)

                for m in milestones:
                    m_id = m.get("id") or ""
                    m_name = m.get("name") or ""
                    m_team = m.get("team") or m.get("team_name") or ""
                    m_cat = m.get("category_name") or m.get("category_id") or "General"
                    m_start = m.get("start_date") or m.get("target_date") or ""
                    m_end = m.get("end_date") or m_start
                    m_start_w = m.get("start_week") or ""
                    m_end_w = m.get("end_week") or m_start_w
                    m_week_range = m.get("week_range") or m_start_w
                    m_duration = m.get("duration_days") or 1
                    m_desc = m.get("description") or ""

                    writer.writerow([
                        m_id,
                        m_name,
                        m_team,
                        m_cat,
                        m_start,
                        m_end,
                        m_start_w,
                        m_end_w,
                        m_week_range,
                        m_duration,
                        m_desc
                    ])

            logger.info(f"Exported {len(milestones)} milestones to CSV: {target_path}")
            return {
                "success": True,
                "file_path": target_path,
                "count": len(milestones),
                "item_count": len(milestones),
                "message": f"Successfully exported {len(milestones)} milestone(s) to CSV."
            }
        except Exception as e:
            logger.error(f"Error exporting milestones to CSV: {e}")
            return {
                "success": False,
                "error": str(e),
                "message": f"Failed to export milestones: {str(e)}"
            }

    @Slot(str, result="QVariantMap")
    @Slot(result="QVariantMap")
    def export_milestones_to_excel(self, file_path=""):
        """Snake_case alias for exportMilestonesToExcel."""
        return self.exportMilestonesToExcel(file_path)

    def _normalize_date_str(self, raw_val, is_end=False):
        """Normalizes an import value (date, ISO week, or date string) to YYYY-MM-DD format."""
        if not raw_val:
            return ""
        if isinstance(raw_val, (datetime, date)):
            return raw_val.strftime("%Y-%m-%d")
        
        s = str(raw_val).strip()
        if not s:
            return ""

        # Check if already YYYY-MM-DD
        if re.match(r'^\d{4}-\d{2}-\d{2}$', s):
            return s

        # Try ISO week e.g. week-2630 or week-2026-30
        y, w, _ = utils.parse_sprint_week(s)
        if y and w:
            start_d, end_d, s_str, e_str = utils.get_sprint_date_range(y, w)
            return e_str if is_end else s_str

        # Try common date formats
        for fmt in ["%Y/%m/%d", "%d.%m.%Y", "%m/%d/%Y", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S"]:
            try:
                dt = datetime.strptime(s.split(".")[0], fmt)
                return dt.strftime("%Y-%m-%d")
            except Exception:
                continue

        # Try ISO datetime parse
        dt = utils.parse_iso_datetime(s)
        if dt:
            return dt.strftime("%Y-%m-%d")

        return s

    def _parse_milestone_import_dict(self, d):
        """Extracts and normalizes milestone fields from an imported row dictionary."""
        # Name
        name = ""
        for k in ["name", "milestonename", "milestone", "title", "milestonetitle", "item"]:
            if k in d and d[k]:
                name = str(d[k]).strip()
                break

        # Team
        team = ""
        for k in ["team", "teamname", "assignedteam", "group"]:
            if k in d and d[k]:
                team = str(d[k]).strip()
                if team.lower() == "all teams":
                    team = ""
                break

        # Category
        cat = "general"
        for k in ["category", "categoryname", "categoryid", "cat", "type"]:
            if k in d and d[k]:
                cat = str(d[k]).strip()
                break

        # Description
        desc = ""
        for k in ["description", "desc", "details", "notes", "scope", "comment"]:
            if k in d and d[k]:
                desc = str(d[k]).strip()
                break

        # ID
        m_id = 0
        for k in ["id", "milestoneid", "key"]:
            if k in d and d[k]:
                try:
                    m_id = int(d[k])
                except Exception:
                    pass
                break

        # Start Date / End Date / Week Range
        start_d = ""
        end_d = ""
        for k in ["startdate", "start", "targetdate", "target", "date", "startday", "from"]:
            if k in d and d[k]:
                start_d = self._normalize_date_str(d[k], is_end=False)
                break

        for k in ["enddate", "end", "targetenddate", "targetend", "to", "until"]:
            if k in d and d[k]:
                end_d = self._normalize_date_str(d[k], is_end=True)
                break

        # Check Week Range if dates are missing
        if not start_d or not end_d:
            week_val = ""
            for k in ["weekrange", "week", "sprintrange", "sprint", "sprints", "weeks", "iterationrange", "iteration"]:
                if k in d and d[k]:
                    week_val = str(d[k]).strip()
                    break

            if week_val:
                # Find all sprint weeks or dates in the week_val (e.g. "week-2630 – week-2633")
                found_sprints = re.findall(r'(?:week|sprint)[-_]?\d{2,4}[-_]?[wW]?\d{1,2}|\b\d{4}[-_]\d{2}[-_]\d{2}\b|\b\d{4}\b', week_val, re.IGNORECASE)
                if len(found_sprints) >= 2:
                    if not start_d:
                        start_d = self._normalize_date_str(found_sprints[0], is_end=False)
                    if not end_d:
                        end_d = self._normalize_date_str(found_sprints[1], is_end=True)
                elif len(found_sprints) == 1:
                    if not start_d:
                        start_d = self._normalize_date_str(found_sprints[0], is_end=False)
                    if not end_d:
                        end_d = self._normalize_date_str(found_sprints[0], is_end=True)
                else:
                    parts = re.split(r'\s+(?:–|-|to|->|→|until)\s+|\s*–\s*', week_val)
                    if len(parts) >= 2:
                        s_w = parts[0].strip()
                        e_w = parts[1].strip()
                        if not start_d:
                            start_d = self._normalize_date_str(s_w, is_end=False)
                        if not end_d:
                            end_d = self._normalize_date_str(e_w, is_end=True)
                    elif len(parts) == 1 and not start_d:
                        start_d = self._normalize_date_str(parts[0].strip(), is_end=False)
                        if not end_d:
                            end_d = self._normalize_date_str(parts[0].strip(), is_end=True)

        if not end_d:
            end_d = start_d
        if not start_d:
            start_d = end_d

        return {
            "id": m_id,
            "name": name,
            "team": team,
            "category": cat,
            "category_id": cat,
            "start_date": start_d,
            "target_date": start_d,
            "end_date": end_d,
            "description": desc
        }

    @Slot(str, bool, result="QVariantMap")
    @Slot(str, result="QVariantMap")
    def importMilestonesFromExcel(self, file_path, clear_existing=False):
        """
        Imports milestones from an Excel (.xlsx/.xls), CSV (.csv), or JSON (.json) file.
        Supports Team and Week-Range (e.g. week-2630 - week-2633).
        """
        if not self._cache_db:
            return {"success": False, "error": "No database connected", "message": "Database not connected."}

        clean_path = (file_path or "").strip()
        if clean_path.startswith("file:///"):
            clean_path = clean_path.replace("file:///", "")
            if os.name == "nt" and clean_path.startswith("/"):
                clean_path = clean_path[1:]

        if not os.path.exists(clean_path):
            return {"success": False, "error": f"File not found: {clean_path}", "message": f"File not found: {clean_path}"}

        parsed_milestones = []
        ext = os.path.splitext(clean_path)[1].lower()

        try:
            if ext in [".xlsx", ".xls"]:
                import openpyxl
                wb = openpyxl.load_workbook(clean_path, data_only=True)
                ws = wb.active
                rows = list(ws.iter_rows(values_only=True))
                if not rows:
                    return {"success": False, "error": "Empty Excel sheet", "message": "Excel file is empty."}

                header_row = [str(h or "").strip().lower().replace(" ", "").replace("_", "").replace("-", "") for h in rows[0]]
                for r in rows[1:]:
                    if not any(r):
                        continue
                    row_dict = {}
                    for col_idx, h in enumerate(header_row):
                        if col_idx < len(r):
                            row_dict[h] = r[col_idx]
                    parsed_milestones.append(self._parse_milestone_import_dict(row_dict))

            elif ext == ".csv":
                import csv
                raw_rows = []
                for enc in ["utf-8-sig", "utf-8", "latin-1"]:
                    try:
                        with open(clean_path, mode="r", encoding=enc, newline="") as f:
                            sample = f.read(4096)
                            f.seek(0)
                            delim = ","
                            if sample:
                                try:
                                    dialect = csv.Sniffer().sniff(sample, delimiters=";,|\t")
                                    delim = dialect.delimiter
                                except Exception:
                                    if ";" in sample and "," not in sample:
                                        delim = ";"
                                    elif sample.count(";") > sample.count(","):
                                        delim = ";"
                                    else:
                                        delim = ","
                            reader = csv.DictReader(f, delimiter=delim)
                            for r in reader:
                                norm_dict = {
                                    k.strip().lower().replace(" ", "").replace("_", "").replace("-", ""): v
                                    for k, v in r.items() if k
                                }
                                raw_rows.append(norm_dict)
                        break
                    except UnicodeDecodeError:
                        continue
                for rd in raw_rows:
                    parsed_milestones.append(self._parse_milestone_import_dict(rd))

            elif ext == ".json":
                with open(clean_path, mode="r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        for item in data:
                            if isinstance(item, dict):
                                norm_dict = {
                                    k.strip().lower().replace(" ", "").replace("_", "").replace("-", ""): v
                                    for k, v in item.items() if k
                                }
                                parsed_milestones.append(self._parse_milestone_import_dict(norm_dict))
                    elif isinstance(data, dict):
                        norm_dict = {
                            k.strip().lower().replace(" ", "").replace("_", "").replace("-", ""): v
                            for k, v in data.items() if k
                        }
                        parsed_milestones.append(self._parse_milestone_import_dict(norm_dict))
            else:
                return {"success": False, "error": f"Unsupported file type: {ext}", "message": f"Unsupported file extension '{ext}'."}

            # Filter valid milestone items
            valid_milestones = [m for m in parsed_milestones if m.get("name") and (m.get("target_date") or m.get("start_date"))]
            if not valid_milestones:
                return {
                    "success": False,
                    "error": "No valid milestones found in file",
                    "message": "No valid milestones found. Ensure rows have at least a Name and a Date or Sprint/Week range."
                }

            res = self._cache_db.bulk_import_milestones(valid_milestones, clear_existing=clear_existing)
            self._enrich_work_items_with_milestones()
            self.milestonesChanged.emit()
            self.workloadMatrixChanged.emit()
            self.workItemsChanged.emit()

            msg = f"Successfully imported {res['total']} milestone(s) ({res['created']} created, {res['updated']} updated)."
            logger.info(f"Imported milestones from {clean_path}: {res}")
            return {
                "success": True,
                "created": res["created"],
                "updated": res["updated"],
                "total": res["total"],
                "message": msg
            }
        except Exception as e:
            logger.error(f"Error importing milestones from {clean_path}: {e}")
            return {
                "success": False,
                "error": str(e),
                "message": f"Failed to import milestones: {str(e)}"
            }

    @Slot(str, bool, result="QVariantMap")
    @Slot(str, result="QVariantMap")
    def import_milestones_from_excel(self, file_path, clear_existing=False):
        """Snake_case alias for importMilestonesFromExcel."""
        return self.importMilestonesFromExcel(file_path, clear_existing)

    @Slot(list, str, result="QVariantMap")
    @Slot(list, result="QVariantMap")
    @Slot(str, str, result="QVariantMap")
    @Slot(str, result="QVariantMap")
    @Slot(result="QVariantMap")
    def exportWorkItemsToExcel(self, items_or_file_path=None, file_path=""):
        """
        Exports work items to a CSV spreadsheet (.csv) formatted with UTF-8 BOM for full Excel compatibility.
        Never exports to binary XLSX format.
        Accepts either a list of work item dicts (e.g. filtered items from QML) or defaults to all cached items.
        """
        try:
            import csv

            items_to_export = []
            target_path = ""

            if isinstance(items_or_file_path, list):
                items_to_export = items_or_file_path
                target_path = file_path
            elif isinstance(items_or_file_path, str):
                target_path = items_or_file_path
                items_to_export = self._work_items
            else:
                items_to_export = self._work_items
                target_path = file_path

            if not items_to_export:
                items_to_export = self._work_items or []

            if not target_path:
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                target_dir = devops_helper.BASE_FOLDER if os.path.exists(devops_helper.BASE_FOLDER) else os.getcwd()
                target_path = os.path.join(target_dir, f"WORK_ITEMS_EXPORT_{timestamp}.csv")

            # Always enforce .csv extension, replacing .xlsx if passed
            if target_path.lower().endswith(".xlsx"):
                target_path = target_path[:-5] + ".csv"
            elif not target_path.lower().endswith(".csv"):
                target_path = target_path + ".csv"

            target_path = os.path.abspath(target_path)
            os.makedirs(os.path.dirname(target_path), exist_ok=True)

            headers = [
                "ID",
                "Type",
                "Title",
                "State",
                "Assigned To",
                "Sprint / Iteration",
                "Iteration Path",
                "Deadline / Target Date",
                "Urgency Status",
                "Milestone",
                "Milestone Category",
                "Sub-System (L1)",
                "L1 PBS",
                "Component (L2)",
                "L2 PBS",
                "Priority Focus",
                "PBS Grouped",
                "Remaining Work (h)",
                "Completed Work (h)",
                "Changed Date",
                "TFS URL"
            ]

            with open(target_path, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f, delimiter=";", quoting=csv.QUOTE_MINIMAL)
                writer.writerow(headers)

                for item in items_to_export:
                    wi_id = item.get("id") or ""
                    wi_type = item.get("type") or ""
                    wi_title = item.get("title") or ""
                    wi_state = item.get("state") or ""
                    wi_assigned = item.get("assigned_to") or "Unassigned"
                    wi_sprint = item.get("sprint_week_name") or item.get("iteration_name") or ""
                    wi_iter_path = item.get("iteration_path") or ""
                    wi_deadline = item.get("deadline_str") or item.get("target_date") or ""
                    wi_urgency = (item.get("urgency_status") or "").upper()
                    wi_milestone = item.get("effective_milestone_name") or item.get("milestone_name") or ""
                    wi_ms_cat = item.get("milestone_category") or ""
                    wi_l1 = item.get("level1_display") or item.get("level1_name") or item.get("level1_title") or ""
                    wi_l1_pbs = item.get("level1_pbs") or ""
                    wi_l2 = item.get("level2_display") or item.get("level2_name") or item.get("level2_title") or ""
                    wi_l2_pbs = item.get("level2_pbs") or ""
                    wi_prio = item.get("prio_badge") or ("Prio 1" if item.get("is_prio1") else "Standard")
                    wi_grouped = "Grouped" if item.get("is_grouped") else "Ungrouped"
                    wi_rem = item.get("remaining_work") or 0.0
                    wi_comp = item.get("completed_work") or 0.0
                    wi_changed = (item.get("changed_date") or "").split("T")[0]
                    wi_url = item.get("tfs_url") or ""

                    writer.writerow([
                        wi_id,
                        wi_type,
                        wi_title,
                        wi_state,
                        wi_assigned,
                        wi_sprint,
                        wi_iter_path,
                        wi_deadline,
                        wi_urgency,
                        wi_milestone,
                        wi_ms_cat,
                        wi_l1,
                        wi_l1_pbs,
                        wi_l2,
                        wi_l2_pbs,
                        wi_prio,
                        wi_grouped,
                        wi_rem,
                        wi_comp,
                        wi_changed,
                        wi_url
                    ])

            msg = f"Exported {len(items_to_export)} work items to CSV: {target_path}"
            logger.info(msg)
            self.logMessage.emit(f"✅ {msg}")
            return {
                "success": True,
                "file_path": target_path,
                "item_count": len(items_to_export),
                "count": len(items_to_export)
            }
        except Exception as e:
            err = f"Failed to export work items to CSV: {e}"
            logger.error(err)
            self.logMessage.emit(f"❌ {err}")
            return {"success": False, "error": str(e), "file_path": "", "item_count": 0, "count": 0}

    @Slot(list, str, result="QVariantMap")
    @Slot(list, result="QVariantMap")
    @Slot(str, str, result="QVariantMap")
    @Slot(str, result="QVariantMap")
    @Slot(result="QVariantMap")
    def export_work_items_to_excel(self, items_or_file_path=None, file_path=""):
        """Snake_case alias for exportWorkItemsToExcel."""
        return self.exportWorkItemsToExcel(items_or_file_path, file_path)

    @Slot(result=list)
    def get_milestone_categories(self):
        """Returns all milestone categories."""
        if not self._cache_db:
            return []
        if self._cached_milestone_categories is None:
            try:
                self._cached_milestone_categories = self._cache_db.get_milestone_categories()
            except Exception:
                self._cached_milestone_categories = []
        return self._cached_milestone_categories

    @Slot(str, str, str, str, str, int, result=dict)
    def save_milestone_category(self, cat_id, name, color, bg_color, icon, sort_order=0):
        """Creates or updates a milestone category."""
        if not self._cache_db:
            return {"success": False, "error": "No database connected"}
        clean_name = (name or "").strip()
        if not clean_name:
            return {"success": False, "error": "Category name is required"}
        try:
            c_id = self._cache_db.save_milestone_category(cat_id, clean_name, color, bg_color, icon, sort_order)
            self.milestoneCategoriesChanged.emit()
            self.milestonesChanged.emit()
            self.workloadMatrixChanged.emit()
            return {"success": True, "id": c_id}
        except Exception as e:
            logger.error(f"Error saving milestone category: {e}")
            return {"success": False, "error": str(e)}

    @Slot(str, result=bool)
    def delete_milestone_category(self, cat_id):
        """Deletes a milestone category."""
        if not self._cache_db:
            return False
        res = self._cache_db.delete_milestone_category(cat_id)
        if res:
            self.milestoneCategoriesChanged.emit()
            self.milestonesChanged.emit()
            self.workloadMatrixChanged.emit()
        return res

    @Slot(result=list)
    def get_repo_categories(self):
        """Returns all repo categories from database."""
        if not self._cache_db:
            return []
        if self._cached_repo_categories is None:
            try:
                self._cached_repo_categories = self._cache_db.get_repo_categories()
            except Exception:
                self._cached_repo_categories = []
        return self._cached_repo_categories

    @Slot(str, str, str, int, bool, result=dict)
    def save_repo_category(self, name, color, bg_color="", sort_order=0, is_default=False):
        """Creates or updates a repository category in the database."""
        if not self._cache_db:
            return {"success": False, "error": "No database connected"}
        clean_name = (name or "").strip()
        if not clean_name:
            return {"success": False, "error": "Category name is required"}
        try:
            res = self._cache_db.save_repo_category(clean_name, color, bg_color, sort_order, is_default)
            if res:
                self.repoCategoriesChanged.emit()
                self._recalculate_repo_categories()
                return {"success": True, "name": clean_name}
            return {"success": False, "error": "Failed to save category"}
        except Exception as e:
            logger.error(f"Error saving repo category: {e}")
            return {"success": False, "error": str(e)}

    @Slot(str, result=bool)
    def delete_repo_category(self, name):
        """Deletes a repository category from database."""
        if not self._cache_db:
            return False
        res = self._cache_db.delete_repo_category(name)
        if res:
            self.repoCategoriesChanged.emit()
            self._recalculate_repo_categories()
        return res

    @Slot(result=list)
    def get_repo_prefix_rules(self):
        """Returns all repo prefix rules."""
        if self._cache_db:
            return self._cache_db.get_repo_prefix_rules()
        return []

    @Slot(str, str, result=dict)
    def save_repo_prefix_rule(self, prefix, category):
        """Creates or updates a repository prefix rule."""
        if not self._cache_db:
            return {"success": False, "error": "No database connected"}
        clean_prefix = (prefix or "").strip()
        clean_cat = (category or "").strip()
        if not clean_prefix or not clean_cat:
            return {"success": False, "error": "Prefix and Category are required"}
        try:
            res = self._cache_db.save_repo_prefix_rule(clean_prefix, clean_cat)
            if res:
                self.repoCategoriesChanged.emit()
                self._recalculate_repo_categories()
                return {"success": True}
            return {"success": False, "error": "Failed to save prefix rule"}
        except Exception as e:
            logger.error(f"Error saving prefix rule: {e}")
            return {"success": False, "error": str(e)}

    @Slot(str, result=bool)
    def delete_repo_prefix_rule(self, prefix):
        """Deletes a repository prefix rule."""
        if not self._cache_db:
            return False
        res = self._cache_db.delete_repo_prefix_rule(prefix)
        if res:
            self.repoCategoriesChanged.emit()
            self._recalculate_repo_categories()
        return res

    @Slot(result=list)
    def get_repo_category_overrides(self):
        """Returns all explicit repo category overrides."""
        if self._cache_db:
            overrides = self._cache_db.get_repo_category_overrides()
            return [{"repo_name": k, "category": v} for k, v in overrides.items()]
        return []

    @Slot(str, str, result=bool)
    def set_repo_category(self, repo_name, category):
        """Sets or updates the category of a specific repository."""
        if not self._cache_db or not repo_name or not category:
            return False
        res = self._cache_db.save_repo_category_override(repo_name, category)
        if res:
            for r in self._repositories:
                if r.get("name") == repo_name:
                    r["category"] = category
            self.repositoriesChanged.emit()
            self.repoCategoriesChanged.emit()
        return res

    @Slot(str, result=bool)
    def delete_repo_category_override(self, repo_name):
        """Removes the explicit category assignment of a repository."""
        if not self._cache_db or not repo_name:
            return False
        res = self._cache_db.delete_repo_category_override(repo_name)
        if res:
            self._recalculate_repo_categories()
            self.repositoriesChanged.emit()
            self.repoCategoriesChanged.emit()
        return res

    @Slot(result=dict)
    def rematch_repo_categories(self):
        """Re-runs repository category matching against database rules for all repositories."""
        if not self._cache_db:
            return {"success": False, "error": "No database connected", "total": 0, "updated": 0}
        try:
            cfg = self._cache_db.get_full_repo_category_config()
            count_updated = 0
            counts_by_cat = {}
            for r in self._repositories:
                rname = r.get("name", "")
                old_cat = r.get("category", "")
                new_cat = utils.categorize_repository(rname, config=cfg, cache_db=self._cache_db)
                if new_cat != old_cat:
                    count_updated += 1
                r["category"] = new_cat
                counts_by_cat[new_cat] = counts_by_cat.get(new_cat, 0) + 1

            self.repositoriesChanged.emit()
            self.repoCategoriesChanged.emit()
            logger.info(f"Rematched {len(self._repositories)} repositories: {count_updated} updated across categories {counts_by_cat}")
            return {
                "success": True,
                "total": len(self._repositories),
                "updated": count_updated,
                "counts": counts_by_cat,
            }
        except Exception as e:
            logger.error(f"Error executing repo category matching: {e}")
            return {"success": False, "error": str(e), "total": 0, "updated": 0}

    def _recalculate_repo_categories(self):
        """Recalculates category property on all cached repositories in memory using current rules."""
        if not self._repositories or not self._cache_db:
            return
        try:
            cfg = self._cache_db.get_full_repo_category_config()
            for r in self._repositories:
                rname = r.get("name", "")
                r["category"] = utils.categorize_repository(rname, config=cfg, cache_db=self._cache_db)
            self.repositoriesChanged.emit()
        except Exception as e:
            logger.error(f"Error recalculating repo categories: {e}")

    @Slot(result=str)
    def browse_repo_categories_export_path(self):
        """Opens native file dialog to select save destination for repo categories export (.yaml, .json, .xlsx)."""
        try:
            from PySide6.QtWidgets import QFileDialog
            initial_dir = devops_helper.BASE_FOLDER if devops_helper.BASE_FOLDER and os.path.exists(devops_helper.BASE_FOLDER) else os.getcwd()
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            default_path = os.path.join(initial_dir, f"repo_categories_export_{timestamp}.yaml")
            file_path, _ = QFileDialog.getSaveFileName(
                None, "Export Repository Categories", default_path,
                "YAML Configuration (*.yaml *.yml);;JSON Configuration (*.json);;Excel Spreadsheet (*.xlsx);;All Files (*.*)"
            )
            return file_path or ""
        except Exception as e:
            logger.error(f"Error opening repo categories export dialog: {e}")
            return ""

    @Slot(result=str)
    def browseRepoCategoriesExportPath(self):
        """CamelCase alias for browse_repo_categories_export_path."""
        return self.browse_repo_categories_export_path()

    @Slot(result=str)
    def browse_repo_categories_import_file(self):
        """Opens native file dialog to select a YAML, JSON, or Excel repo categories file to import."""
        try:
            from PySide6.QtWidgets import QFileDialog
            initial_dir = devops_helper.BASE_FOLDER if devops_helper.BASE_FOLDER and os.path.exists(devops_helper.BASE_FOLDER) else os.getcwd()
            file_path, _ = QFileDialog.getOpenFileName(
                None, "Select Repository Categories File to Import", initial_dir,
                "Repo Category Files (*.yaml *.yml *.json *.xlsx *.xls);;YAML Files (*.yaml *.yml);;JSON Files (*.json);;Excel Spreadsheets (*.xlsx *.xls);;All Files (*.*)"
            )
            return file_path or ""
        except Exception as e:
            logger.error(f"Error opening repo categories import dialog: {e}")
            return ""

    @Slot(result=str)
    def browseRepoCategoriesImportFile(self):
        """CamelCase alias for browse_repo_categories_import_file."""
        return self.browse_repo_categories_import_file()

    @Slot(str, result=dict)
    def export_repo_categories(self, file_path=""):
        """Exports full repo category configuration to YAML, JSON, or Excel."""
        if not self._cache_db:
            return {"success": False, "error": "No database connected"}
        if not file_path:
            file_path = self.browse_repo_categories_export_path()
        if not file_path:
            return {"success": False, "cancelled": True}
        try:
            cfg = self._cache_db.get_full_repo_category_config()
            ok = utils.export_repo_categories_to_file(cfg, file_path)
            if ok:
                logger.info(f"Successfully exported repository categories to {file_path}")
                return {"success": True, "file_path": file_path}
            else:
                return {"success": False, "error": f"Failed to write export file: {file_path}"}
        except Exception as e:
            logger.error(f"Error exporting repo categories: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    @Slot(str, result=dict)
    def exportRepoCategories(self, file_path=""):
        """CamelCase alias for export_repo_categories."""
        return self.export_repo_categories(file_path)

    @Slot(str, bool, result=dict)
    def import_repo_categories(self, file_path="", merge=False):
        """Imports repo category configuration from YAML, JSON, or Excel file."""
        if not self._cache_db:
            return {"success": False, "error": "No database connected"}
        if not file_path:
            file_path = self.browse_repo_categories_import_file()
        if not file_path:
            return {"success": False, "cancelled": True}
        try:
            cfg = utils.import_repo_categories_from_file(file_path)
            if not cfg:
                return {"success": False, "error": f"Failed to parse categories from: {os.path.basename(file_path)}"}

            ok = self._cache_db.save_full_repo_category_config(cfg, merge=merge)
            if ok:
                self.repoCategoriesChanged.emit()
                self._recalculate_repo_categories()
                cat_count = len(cfg.get("category_colors", {}))
                pfx_count = len(cfg.get("prefix_rules", {}))
                repo_count = len(cfg.get("repositories", {}))
                logger.info(f"Imported repo categories from {file_path} (Cats: {cat_count}, Rules: {pfx_count}, Overrides: {repo_count})")
                return {
                    "success": True,
                    "file_path": file_path,
                    "categories_count": cat_count,
                    "prefix_rules_count": pfx_count,
                    "overrides_count": repo_count,
                }
            return {"success": False, "error": "Failed to persist imported configuration to database"}
        except Exception as e:
            logger.error(f"Error importing repo categories from {file_path}: {e}", exc_info=True)
            return {"success": False, "error": str(e)}

    @Slot(str, bool, result=dict)
    def importRepoCategories(self, file_path="", merge=False):
        """CamelCase alias for import_repo_categories."""
        return self.import_repo_categories(file_path, merge)

    @property
    def db(self):
        """Cache database instance property."""
        return self._cache_db

    @db.setter
    def db(self, val):
        self._cache_db = val
        if val and hasattr(val, "db_path"):
            self._db_path = val.db_path

    @Slot(result=str)
    def browse_user_settings_export_path(self):
        """Opens native file dialog to select save destination for user settings export (.yaml, .json)."""
        try:
            from PySide6.QtWidgets import QFileDialog
            initial_dir = self.get_effective_reports_dir()
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            proj_slug = (self._stats.get("project_name") or devops_helper.AZURE_PROJECT_ID or "settings").replace(" ", "_").lower()
            default_path = os.path.join(initial_dir, f"user_settings_{proj_slug}_{timestamp}.yaml")
            file_path, _ = QFileDialog.getSaveFileName(
                None, "Export User Settings & Configurations", default_path,
                "YAML Configuration (*.yaml *.yml);;JSON Configuration (*.json);;All Files (*.*)"
            )
            return file_path or ""
        except Exception as e:
            logger.error(f"Error opening user settings export dialog: {e}")
            return ""

    @Slot(result=str)
    def browseUserSettingsExportPath(self):
        """CamelCase alias for browse_user_settings_export_path."""
        return self.browse_user_settings_export_path()

    @Slot(result=str)
    def browse_user_settings_import_file(self):
        """Opens native file dialog to select a YAML or JSON user settings file to import."""
        try:
            from PySide6.QtWidgets import QFileDialog
            initial_dir = self.get_effective_reports_dir()
            file_path, _ = QFileDialog.getOpenFileName(
                None, "Select User Settings File to Import", initial_dir,
                "User Settings Files (*.yaml *.yml *.json);;YAML Files (*.yaml *.yml);;JSON Files (*.json);;All Files (*.*)"
            )
            return file_path or ""
        except Exception as e:
            logger.error(f"Error opening user settings import dialog: {e}")
            return ""

    @Slot(result=str)
    def browseUserSettingsImportFile(self):
        """CamelCase alias for browse_user_settings_import_file."""
        return self.browse_user_settings_import_file()

    @Slot(str, "QVariantList", result=dict)
    @Slot(str, str, result=dict)
    @Slot(str, result=dict)
    @Slot(result=dict)
    def export_all_user_settings(self, file_path="", sections_json=None, selected_sections=None):
        """Exports user settings to YAML or JSON file."""
        if not self._cache_db:
            return {"success": False, "error": "No database connected"}
        if not file_path:
            file_path = self.browse_user_settings_export_path()
        if not file_path:
            return {"success": False, "cancelled": True}

        sections = selected_sections if selected_sections is not None else sections_json
        if isinstance(sections, str) and sections:
            try:
                sections = json.loads(sections)
            except Exception:
                pass

        try:
            data = self._cache_db.export_user_settings(include_sections=sections)
            data["project_name"] = self._stats.get("project_name") or devops_helper.AZURE_PROJECT_ID or ""
            ok = utils.export_user_settings_to_file(data, file_path)
            if ok:
                msg = f"User settings exported successfully to: {file_path}"
                logger.info(msg)
                self.logMessage.emit(f"✅ {msg}")
                return {"success": True, "file_path": file_path, "message": msg}
            else:
                err = f"Failed to write settings file: {file_path}"
                self.logMessage.emit(f"❌ {err}")
                return {"success": False, "error": err}
        except Exception as e:
            err = f"Error exporting user settings: {e}"
            logger.error(err, exc_info=True)
            self.logMessage.emit(f"❌ {err}")
            return {"success": False, "error": str(e)}

    @Slot(str, "QVariantList", result=dict)
    @Slot(str, str, result=dict)
    @Slot(str, result=dict)
    @Slot(result=dict)
    def exportAllUserSettings(self, file_path="", sections_json=None, selected_sections=None):
        """CamelCase alias for export_all_user_settings."""
        return self.export_all_user_settings(file_path=file_path, sections_json=sections_json, selected_sections=selected_sections)

    @Slot(str, bool, "QVariantList", result=dict)
    @Slot(str, bool, str, result=dict)
    @Slot(str, bool, result=dict)
    @Slot(str, result=dict)
    @Slot(result=dict)
    def import_all_user_settings(self, file_path="", clear_existing=False, sections_json=None, selected_sections=None):
        """Imports user settings from YAML or JSON file."""
        if not self._cache_db:
            return {"success": False, "error": "No database connected"}
        if not file_path:
            file_path = self.browse_user_settings_import_file()
        if not file_path:
            return {"success": False, "cancelled": True}

        sections = selected_sections if selected_sections is not None else sections_json
        if isinstance(sections, str) and sections:
            try:
                sections = json.loads(sections)
            except Exception:
                pass

        try:
            raw_data = utils.import_user_settings_from_file(file_path)
            if not raw_data:
                err = f"Failed to read or parse settings from: {file_path}"
                self.logMessage.emit(f"❌ {err}")
                return {"success": False, "error": err}

            summary = self._cache_db.import_user_settings(raw_data, clear_existing=clear_existing, include_sections=sections)
            
            # Reload backend state from DB
            self._load_project_config_from_db(self._cache_db)
            self._recalculate_repo_categories()
            self._enrich_work_items_with_milestones()
            
            # Emit signals so all views update immediately
            self.settingsChanged.emit()
            self.milestonesChanged.emit()
            self.milestoneCategoriesChanged.emit()
            self.repoCategoriesChanged.emit()
            self.repositoriesChanged.emit()
            self.changeFiltersChanged.emit()
            self.tagCategoriesChanged.emit()
            self.workloadMatrixChanged.emit()
            self.workItemsChanged.emit()
            self.reportsDirChanged.emit()
            self.statsChanged.emit()

            sec_str = ", ".join(summary.get("imported_sections", [])) or "all selected"
            msg = f"Imported user settings from {os.path.basename(file_path)} ({sec_str})."
            logger.info(msg)
            self.logMessage.emit(f"✅ {msg}")
            summary["message"] = msg
            return summary
        except Exception as e:
            err = f"Error importing user settings: {e}"
            logger.error(err, exc_info=True)
            self.logMessage.emit(f"❌ {err}")
            return {"success": False, "error": str(e)}

    @Slot(str, bool, "QVariantList", result=dict)
    @Slot(str, bool, str, result=dict)
    @Slot(str, bool, result=dict)
    @Slot(str, result=dict)
    @Slot(result=dict)
    def importAllUserSettings(self, file_path="", clear_existing=False, sections_json=None, selected_sections=None):
        """CamelCase alias for import_all_user_settings."""
        return self.import_all_user_settings(file_path=file_path, clear_existing=clear_existing, sections_json=sections_json, selected_sections=selected_sections)

    @Slot(str, str, result=bool)
    def save_change_filters(self, repo_category_patterns_json, branch_patterns_json):
        """
        Saves user-configured repository category filters (for change notifications)
        and branch filters (for unmerged / ahead change tracking) into project_config.
        """
        try:
            cats = json.loads(repo_category_patterns_json) if repo_category_patterns_json else []
            branches = json.loads(branch_patterns_json) if branch_patterns_json else []

            clean_cats = [str(x).strip() for x in cats if str(x).strip()]
            clean_branches = [str(x).strip() for x in branches if str(x).strip()]

            if self._cache_db:
                self._cache_db.set_config("IGNORE_REPO_CATEGORY_PATTERNS", json.dumps(clean_cats))
                self._cache_db.set_config("IGNORE_BRANCH_PATTERNS", json.dumps(clean_branches))

            self.changeFiltersChanged.emit()
            # Recalculate repo and tag day metrics
            self.refresh_all_data()
            self.load_interactive_reports()
            logger.info("Saved change notification filters: %d category patterns, %d branch patterns",
                        len(clean_cats), len(clean_branches))
            return True
        except Exception as e:
            logger.error("Failed to save change filters: %s", e, exc_info=True)
            return False

    @Slot(result=bool)
    def reset_change_filters_to_defaults(self):
        """
        Resets repository category filters and branch filters to built-in defaults.
        """
        try:
            default_cats = utils.get_default_ignore_category_patterns()
            default_branches = utils.get_default_ignore_branch_patterns()

            if self._cache_db:
                self._cache_db.set_config("IGNORE_REPO_CATEGORY_PATTERNS", json.dumps(default_cats))
                self._cache_db.set_config("IGNORE_BRANCH_PATTERNS", json.dumps(default_branches))

            self.changeFiltersChanged.emit()
            self.refresh_all_data()
            self.load_interactive_reports()
            logger.info("Reset change notification filters to defaults.")
            return True
        except Exception as e:
            logger.error("Failed to reset change filters: %s", e, exc_info=True)
            return False

    @Slot(str, str, result=bool)
    def test_pattern_match(self, pattern, text):
        """Helper to test whether a wildcard pattern matches a sample text."""
        return utils.matches_pattern(text, pattern)

    @Slot(str, str, str, result=dict)
    def test_tfs_connection(self, url, collection, pat):
        """Tests TFS connection and retrieves available projects."""
        clean_url = (url or "").strip().rstrip("/")
        clean_col = (collection or "").strip().strip("/")
        clean_pat = (pat or "").strip()

        if not clean_url:
            return {"success": False, "error": "TFS Base URL cannot be empty", "projects": []}
        if not clean_col:
            clean_col = "DefaultCollection"

        full_tfs_url = f"{clean_url}/{clean_col}"
        logger.info(f"Testing TFS connection to: {full_tfs_url}")

        from azure.azure_base_client import AzureBaseClient
        try:
            client = AzureBaseClient(full_tfs_url, clean_pat)
            res, status = client._request("GET", "_apis/projects", params={"api-version": "6.0"})
            raw_projects = res.get("value", [])
            projects = []
            for p in raw_projects:
                projects.append({
                    "id": p.get("id", ""),
                    "name": p.get("name", ""),
                    "description": p.get("description", "") or "",
                    "state": p.get("state", "wellFormed")
                })
            projects.sort(key=lambda x: x["name"].lower())
            logger.info(f"TFS connection successful: found {len(projects)} projects")
            return {
                "success": True,
                "count": len(projects),
                "projects": projects,
                "message": f"Successfully connected! Found {len(projects)} projects."
            }
        except Exception as e:
            err_msg = str(e)
            logger.warning(f"TFS connection test failed: {err_msg}")
            return {
                "success": False,
                "error": f"Failed to connect to TFS: {err_msg}",
                "projects": []
            }

    @Slot(str, str, str, str, str, str, bool, bool, result=dict)
    def create_project_and_database(self, url, collection, pat, project_id, project_name, db_path, start_sync, store_pat):
        """
        Initializes a new database for the selected project, saves settings,
        and optionally kicks off full synchronization in the background.
        """
        clean_url = (url or "").strip().rstrip("/")
        clean_col = (collection or "").strip().strip("/")
        clean_pat = (pat or "").strip()
        clean_pname = (project_name or "").strip()
        clean_pid = (project_id or clean_pname).strip()

        if not clean_pname:
            return {"success": False, "error": "Project name cannot be empty"}

        base_dir = self._get_db_directory()
        if not db_path or not db_path.strip():
            db_path = os.path.join(base_dir, f"tfs_cache_{clean_pname}.db")
        else:
            db_path = db_path.strip()
            if not db_path.endswith(".db"):
                db_path += ".db"
            if not os.path.isabs(db_path) and not os.path.dirname(db_path):
                db_path = os.path.join(base_dir, db_path)

        abs_db_path = os.path.abspath(db_path)
        logger.info(f"Creating new database for project '{clean_pname}' at: {abs_db_path}")

        try:
            # 1. Update in-memory devops_helper configuration
            devops_helper.AZURE_BASE_URL = clean_url
            devops_helper.AZURE_COLLECTION = clean_col
            if clean_pat:
                devops_helper.AZURE_PERSONAL_ACCESS_TOKEN = clean_pat
            devops_helper.AZURE_PROJECT_ID = clean_pname

            # 2. Initialize SQLite Cache Database and store project & env configuration
            os.makedirs(os.path.dirname(abs_db_path), exist_ok=True)
            new_cache = AzureDevOpsCache(abs_db_path)

            # 3. Save to user_settings (pruning any non-existent database references)
            cfg = self._prune_missing_database_references(persist=False)
            cfg["tfs_url"] = clean_url
            cfg["collection"] = clean_col
            cfg["store_pat"] = store_pat
            if store_pat and clean_pat:
                cfg["pat"] = clean_pat
            cfg["project_id"] = clean_pname
            cfg["project_name"] = clean_pname
            cfg["db_path"] = abs_db_path

            recent_dbs = [p for p in cfg.get("recent_databases", []) if os.path.isfile(p)]
            if abs_db_path in recent_dbs:
                recent_dbs.remove(abs_db_path)
            recent_dbs.insert(0, abs_db_path)
            cfg["recent_databases"] = recent_dbs[:10]

            recent_projs = [
                p for p in cfg.get("recent_projects", [])
                if isinstance(p, dict) and p.get("name") != clean_pname and p.get("db_path") and os.path.isfile(p["db_path"])
            ]
            recent_projs.insert(0, {
                "name": clean_pname,
                "id": clean_pid,
                "url": clean_url,
                "collection": clean_col,
                "db_path": abs_db_path,
                "date": datetime.now().strftime("%Y-%m-%d %H:%M")
            })
            cfg["recent_projects"] = recent_projs[:10]
            _save_user_settings(cfg)
            with new_cache._connection() as conn:
                conn.execute("""
                INSERT INTO projects (id, name, last_synced_at)
                VALUES (?, ?, NULL)
                ON CONFLICT(id) DO UPDATE SET name = excluded.name
                """, (clean_pid, clean_pname))

            base_folder = devops_helper.BASE_FOLDER or os.getcwd()
            deadline_field = self._custom_deadline_field or utils.get_configured_deadline_field() or "Microsoft.VSTS.Scheduling.TargetDate"
            tagday_md = getattr(devops_helper, "TAGDAY_FILE_MD", "TAGDAY.md") or "TAGDAY.md"
            revision_md = getattr(devops_helper, "REVISION_FILE_MD", "REVISION.md") or "REVISION.md"
            artifacts_md = getattr(devops_helper, "BUILD_ARTIFACTS_MD", "BUILD_ARTIFACTS.md") or "BUILD_ARTIFACTS.md"
            artifacts_csv = getattr(devops_helper, "BUILD_ARTIFACTS_CSV", "BUILD_ARTIFACTS.csv") or "BUILD_ARTIFACTS.csv"
            ignore_repos = getattr(devops_helper, "IGNORE_REPOS", "") or ""
            filter_repos = getattr(devops_helper, "FILTER_REPOS", "") or ""
            recent_delay = str(getattr(devops_helper, "RECENT_DELAY", 1440))
            filter_version_tags = str(getattr(devops_helper, "FILTER_VERSION_TAGS_FORMAT", False))

            db_config = {
                "AZURE_BASE_URL": clean_url,
                "AZURE_COLLECTION": clean_col,
                "AZURE_PERSONAL_ACCESS_TOKEN": clean_pat if store_pat else "",
                "AZURE_PROJECT_ID": clean_pid,
                "PROJECT_NAME": clean_pname,
                "AZURE_TEAM": self._tfs_team_name or "",
                "BASE_FOLDER": base_folder,
                "WORK_ITEM_DEADLINE_FIELD": deadline_field,
                "TAGDAY_FILE_MD": tagday_md,
                "REVISION_FILE_MD": revision_md,
                "BUILD_ARTIFACTS_MD": artifacts_md,
                "BUILD_ARTIFACTS_CSV": artifacts_csv,
                "IGNORE_REPOS": ignore_repos,
                "FILTER_REPOS": filter_repos,
                "RECENT_DELAY": recent_delay,
                "FILTER_VERSION_TAGS_FORMAT": filter_version_tags,
                "bug_behavior": self._bug_hierarchy_mode,
            }
            new_cache.set_many_config(db_config)

            # 4. Switch active backend cache
            self._stop_active_worker_for_db_switch()
            self._is_ephemeral_init_cache = False
            self._db_path = abs_db_path
            self._cache_db = new_cache
            self._stats["db_path"] = abs_db_path
            self._stats["project_name"] = clean_pname
            self._project_id = clean_pname
            self._invalidate_all_db_property_caches()

            # 5. Reload GUI state
            self.refresh_all_data()
            self.load_interactive_reports()
            self.settingsChanged.emit()
            self.statsChanged.emit()

            logger.info(f"Project '{clean_pname}' connected, configuration persisted in DB, and database created successfully: {abs_db_path}")

            # 6. Kick off background sync if requested
            if start_sync:
                logger.info("Initiating automatic initial synchronization in background...")
                self.sync_all_async()

            return {
                "success": True,
                "project_name": clean_pname,
                "db_path": abs_db_path,
                "sync_started": start_sync
            }

        except Exception as e:
            err_msg = str(e)
            logger.error(f"Error creating project and database: {err_msg}", exc_info=True)
            return {"success": False, "error": err_msg}

    @Slot(str)
    def open_path_in_explorer(self, file_or_dir):
        """Opens a file or directory in Windows File Explorer or default program."""
        if not file_or_dir:
            file_or_dir = os.path.dirname(os.path.abspath(self._db_path)) if self._db_path else os.getcwd()
        
        abs_path = os.path.abspath(file_or_dir)
        if os.path.exists(abs_path):
            try:
                if hasattr(os, "startfile"):
                    os.startfile(abs_path)
                else:
                    from PySide6.QtGui import QDesktopServices
                    from PySide6.QtCore import QUrl
                    QDesktopServices.openUrl(QUrl.fromLocalFile(abs_path))
                self.logMessage.emit(f"Opened in Explorer: {abs_path}")
            except Exception as e:
                self.logMessage.emit(f"Failed to open path {abs_path}: {e}")
        else:
            self.logMessage.emit(f"Path does not exist: {abs_path}")

    @Slot(str, result=bool)
    def open_path_in_vscode(self, folder_path: str) -> bool:
        """Opens a local repository/worktree directory in Visual Studio Code, or falls back to Explorer."""
        if not folder_path or not str(folder_path).strip():
            self.logMessage.emit("Path does not exist: (empty)")
            return False

        abs_path = os.path.abspath(str(folder_path).strip())
        if not os.path.exists(abs_path):
            self.logMessage.emit(f"Path does not exist: {abs_path}")
            return False

        vscode_exe = shutil.which("code") or shutil.which("code.cmd")
        if not vscode_exe and os.name == "nt":
            local_app_data = os.environ.get("LOCALAPPDATA", "")
            win_candidates = []
            if local_app_data:
                win_candidates.extend([
                    os.path.join(local_app_data, "Programs", "Microsoft VS Code", "bin", "code.cmd"),
                    os.path.join(local_app_data, "Programs", "Microsoft VS Code", "Code.exe"),
                ])
            win_candidates.append(r"C:\Program Files\Microsoft VS Code\Code.exe")
            for cand in win_candidates:
                if os.path.isfile(cand):
                    vscode_exe = cand
                    break

        if not vscode_exe:
            self.logMessage.emit(
                f"VSCode ('code') was not found on PATH — opening in Explorer instead: {abs_path}"
            )
            self.open_path_in_explorer(abs_path)
            return False

        try:
            from azure.migration_service import _hidden_subprocess_kwargs
            subprocess.Popen([vscode_exe, abs_path], **_hidden_subprocess_kwargs())
            self.logMessage.emit(f"Opened in VSCode: {abs_path}")
            return True
        except Exception as e:
            logger.warning("Failed to launch VSCode for '%s': %s", abs_path, e)
            self.logMessage.emit(f"Failed to open in VSCode ({e}) — opening in Explorer instead: {abs_path}")
            self.open_path_in_explorer(abs_path)
            return False

    @Slot(str, result=bool)
    def openInVSCode(self, folder_path: str) -> bool:
        """CamelCase alias for `open_path_in_vscode`."""
        return self.open_path_in_vscode(folder_path)

    @Slot(str)
    def open_url(self, url_str):
        """Opens a web URL in the system default browser."""
        if not url_str:
            return
        try:
            from PySide6.QtGui import QDesktopServices
            from PySide6.QtCore import QUrl
            QDesktopServices.openUrl(QUrl(url_str))
            self.logMessage.emit(f"Opened URL: {url_str}")
        except Exception as e:
            logger.error(f"Failed to open URL {url_str}: {e}")
            self.logMessage.emit(f"Failed to open URL {url_str}: {e}")

    @Slot()
    def open_tagday_markdown_report(self):
        """Opens the generated Tag Day Markdown report file in the default viewer/editor."""
        output_path = os.path.normpath(os.path.join(self.get_effective_reports_dir(), devops_helper.TAGDAY_FILE_MD))
        if os.path.exists(output_path):
            self.open_path_in_explorer(output_path)
            return

        # Check relative to workspace
        py_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        ws_path = os.path.abspath(os.path.join(py_dir, "..", "..", devops_helper.TAGDAY_FILE_MD))
        if os.path.exists(ws_path):
            self.open_path_in_explorer(ws_path)
            return

        # Local relative fallback
        if os.path.exists(devops_helper.TAGDAY_FILE_MD):
            self.open_path_in_explorer(devops_helper.TAGDAY_FILE_MD)
            return

        self.logMessage.emit(f"Tag Day report file not found at: {output_path}")
    def _extract_pr_tasks(self, pr, work_items_map=None):
        """
        Extracts all referenced and directly linked work item tasks for a PR
        (from title, description, status_str, raw_json workItemRefs/workItems, and
        reverse ArtifactLink relations in work_items), removing any duplicates.
        """
        if not pr:
            return []

        pr_to_wi_map = getattr(self, "_pr_to_wi_map", None)
        if pr_to_wi_map is None and self._cache_db:
            try:
                pr_to_wi_map = utils.build_pr_to_work_items_map(self._cache_db)
                self._pr_to_wi_map = pr_to_wi_map
            except Exception:
                pr_to_wi_map = {}

        task_ids = set(utils.extract_work_item_ids_from_pr(pr, pr_to_wi_map=pr_to_wi_map))
        if not task_ids:
            return []

        found_map = {}
        wis_map = work_items_map if work_items_map is not None else getattr(self, "_work_items_map", None)
        if wis_map:
            for tid in task_ids:
                if tid in wis_map:
                    found_map[str(tid)] = wis_map[tid]
                elif str(tid) in wis_map:
                    found_map[str(tid)] = wis_map[str(tid)]

        # Also reuse any already-cached task objects attached to pr
        for existing_task in (pr.get("tasks") or []):
            if isinstance(existing_task, dict) and existing_task.get("in_cache"):
                tid_str = str(existing_task.get("id") or "")
                if tid_str and tid_str not in found_map:
                    found_map[tid_str] = existing_task

        missing_tids = [tid for tid in task_ids if str(tid) not in found_map]
        if missing_tids and self._cache_db:
            try:
                with self._cache_db._connection() as conn:
                    placeholders = ",".join("?" for _ in missing_tids)
                    query = f"""
                        SELECT id, title, type, state, assigned_to, deleted
                        FROM work_items
                        WHERE id IN ({placeholders})
                    """
                    rows = conn.execute(query, list(missing_tids)).fetchall()
                    for r in rows:
                        found_map[str(r["id"])] = dict(r)
            except Exception as e:
                logger.warning(f"Error querying work items for PR tasks: {e}")

        tasks = []
        seen_out = set()
        base_url = (devops_helper.AZURE_BASE_URL or "").rstrip("/")
        collection = (devops_helper.AZURE_COLLECTION or "").strip("/")
        project_id = devops_helper.AZURE_PROJECT_ID or ""
        for tid in sorted(task_ids):
            if tid in seen_out:
                continue
            seen_out.add(tid)
            info = found_map.get(str(tid))
            url = f"{base_url}/{collection}/{project_id}/_workitems/edit/{tid}" if (base_url and collection and project_id) else ""
            if info:
                tasks.append({
                    "id": str(info.get("id", tid)),
                    "title": info.get("title") or f"Work Item #{tid}",
                    "type": info.get("type") or "Task",
                    "state": info.get("state") or "Active",
                    "assigned_to": info.get("assigned_to") or "",
                    "deleted": bool(info.get("deleted", 0)),
                    "url": url,
                    "in_cache": True,
                })
            else:
                tasks.append({
                    "id": str(tid),
                    "title": f"Task #{tid}",
                    "type": "Task",
                    "state": "Linked",
                    "assigned_to": "",
                    "deleted": False,
                    "url": url,
                    "in_cache": False,
                })
        return tasks

    def _format_repo_summary_item(self, rname: str, rinfo: dict, wis_map: dict = None) -> dict:
        """Helper to format a single repository entry for TagDay summaries."""
        latest_tag = rinfo.get("latest_tag")
        tag_name = "-"
        tag_details = None
        if isinstance(latest_tag, dict):
            tag_name = latest_tag.get("name") or latest_tag.get("tag_name") or "-"
            tag_details = {
                "name": tag_name,
                "commit_date": latest_tag.get("commit_date") or "",
                "committer": latest_tag.get("committer") or "",
                "comment": latest_tag.get("comment") or "",
            }
        elif isinstance(latest_tag, str) and latest_tag:
            tag_name = latest_tag

        prs_after_tag = rinfo.get("prs_after_tag", [])
        active_prs = rinfo.get("active_prs", [])
        all_prs = rinfo.get("all_prs", [])
        unmerged_branches = rinfo.get("unmerged_branches", [])

        enriched_prs_after_tag = []
        for p in prs_after_tag:
            p_copy = dict(p)
            p_copy["tasks"] = self._extract_pr_tasks(p_copy, work_items_map=wis_map)
            enriched_prs_after_tag.append(p_copy)

        enriched_active_prs = []
        for p in active_prs:
            p_copy = dict(p)
            p_copy["tasks"] = self._extract_pr_tasks(p_copy, work_items_map=wis_map)
            enriched_active_prs.append(p_copy)

        enriched_all_prs = []
        for p in all_prs:
            p_copy = dict(p)
            p_copy["tasks"] = self._extract_pr_tasks(p_copy, work_items_map=wis_map)
            enriched_all_prs.append(p_copy)

        r_web_url = rinfo.get("web_url", "")
        clean_branches = []
        for b in unmerged_branches:
            prep_pr_id = ""
            prep_pr_title = ""
            prep_pr_status = ""
            is_abandoned = b.get("is_abandoned", False)
            if b.get("prepared_pr"):
                prep_pr_id = str(b["prepared_pr"].get("pr_id", ""))
                prep_pr_title = str(b["prepared_pr"].get("title", ""))
                prep_pr_status = str(b["prepared_pr"].get("status", ""))
                if not is_abandoned and prep_pr_status in ("abandoned", "2"):
                    is_abandoned = True

            b_name = b.get("branch_name", "")
            clean_b_name = b_name.replace("refs/heads/", "")
            branch_url = f"{r_web_url}?version=GB{clean_b_name}" if r_web_url else ""

            clean_branches.append({
                "branch_name": b_name,
                "repo_name": rname,
                "repo_url": r_web_url,
                "branch_url": branch_url,
                "repo_category": rinfo.get("category", "OTHERS"),
                "default_branch": rinfo.get("default_branch", "main"),
                "commit_id": b.get("commit_id", ""),
                "short_hash": b.get("short_hash", "") or (b.get("commit_id", "")[:7] if b.get("commit_id") else ""),
                "commit_date": b.get("commit_date", ""),
                "committer": b.get("committer", ""),
                "comment": b.get("comment", ""),
                "ahead": b.get("ahead", 0),
                "behind": b.get("behind", 0),
                "prepared_pr_id": prep_pr_id,
                "prepared_pr_title": prep_pr_title,
                "prepared_pr_status": prep_pr_status,
                "is_abandoned": is_abandoned,
            })

        has_untagged_prs = len(prs_after_tag) > 0

        return {
            "name": rname,
            "id": rinfo.get("id", ""),
            "default_branch": rinfo.get("default_branch", "main"),
            "web_url": r_web_url,
            "category": rinfo.get("category", "OTHERS"),
            "is_disabled": rinfo.get("is_disabled", False),
            "latest_tag": tag_name,
            "latest_tag_details": tag_details,
            "proposed_tag": utils.propose_next_tag(tag_name, bump="patch") if has_untagged_prs else "",
            "proposed_minor_tag": utils.propose_next_tag(tag_name, bump="minor") if has_untagged_prs else "",
            "proposed_major_tag": utils.propose_next_tag(tag_name, bump="major") if has_untagged_prs else "",
            "prs_count": len(prs_after_tag),
            "active_prs_count": len(active_prs),
            "all_prs_count": len(all_prs),
            "branches_count": len(unmerged_branches),
            "prs": enriched_prs_after_tag,
            "prs_after_tag": enriched_prs_after_tag,
            "active_prs": enriched_active_prs,
            "all_prs": enriched_all_prs,
            "unmerged_branches": clean_branches,
        }

    def _populate_tagday_data(self, td_raw, work_items_map=None):
        """Populates _tagday_data structure and emits tagDayDataChanged."""
        if not td_raw:
            return
        timeline = td_raw.get("all_changes_timeline", [])
        repos_changed = td_raw.get("repos_with_any_changes", {})

        wis_map = work_items_map if work_items_map is not None else getattr(self, "_work_items_map", None)

        all_repos_raw = td_raw.get("all_repositories") or {}
        if not all_repos_raw:
            all_repos_raw = repos_changed

        all_repos_summary = []
        repos_summary = []
        for rname, rinfo in sorted(all_repos_raw.items()):
            item = self._format_repo_summary_item(rname, rinfo, wis_map)
            all_repos_summary.append(item)
            if rname in repos_changed or item["prs_count"] > 0 or item["active_prs_count"] > 0 or item["branches_count"] > 0:
                repos_summary.append(item)

        repos_with_prs_count = sum(1 for r in repos_summary if r.get("prs_count", 0) > 0)
        repos_with_branches_count = sum(1 for r in repos_summary if r.get("branches_count", 0) > 0)

        self._tagday_data = {
            "repos_analyzed": len(all_repos_summary),
            "repos_with_changes_count": len(repos_summary),
            "repos_with_prs_count": repos_with_prs_count,
            "repos_with_branches_count": repos_with_branches_count,
            "timeline_items_count": len(timeline),
            "timeline": timeline[:100],
            "repos_summary": repos_summary,
            "all_repos_summary": all_repos_summary,
            "generated_at": td_raw.get("generated_at", ""),
        }
        self.tagDayDataChanged.emit()
        return self._tagday_data

    @Slot(str, result="QVariantMap")
    def get_file_content(self, file_path: str):
        """
        Reads and returns text file content and file metadata.
        Resolves relative paths against effectiveReportsDir or current working directory.
        """
        if not file_path:
            return {"success": False, "error": "No file path provided", "content": ""}

        # Attempt resolving path
        candidates = [
            file_path,
            os.path.join(self.get_effective_reports_dir(), file_path),
            os.path.join(os.getcwd(), file_path)
        ]
        target_path = None
        for p in candidates:
            if p and os.path.isfile(p):
                target_path = os.path.abspath(p)
                break

        if not target_path:
            return {
                "success": False,
                "error": f"File not found: {file_path}",
                "file_path": file_path,
                "file_name": os.path.basename(file_path),
                "content": "",
                "line_count": 0,
                "word_count": 0,
                "size_bytes": 0,
                "modified_at": ""
            }

        try:
            with open(target_path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()

            stats = os.stat(target_path)
            lines = content.splitlines()
            word_count = len(re.findall(r"\b\w+\b", content))
            mod_time = datetime.fromtimestamp(stats.st_mtime).strftime("%Y-%m-%d %H:%M:%S")

            return {
                "success": True,
                "error": "",
                "file_path": target_path,
                "file_name": os.path.basename(target_path),
                "content": content,
                "line_count": len(lines),
                "word_count": word_count,
                "size_bytes": stats.st_size,
                "modified_at": mod_time
            }
        except Exception as e:
            logger.error(f"Failed to read file {file_path}: {e}")
            return {
                "success": False,
                "error": str(e),
                "file_path": target_path or file_path,
                "file_name": os.path.basename(target_path or file_path),
                "content": "",
                "line_count": 0,
                "word_count": 0,
                "size_bytes": 0,
                "modified_at": ""
            }

    @Slot(str, result="QVariantMap")
    @Slot(str, str, result="QVariantMap")
    def get_report_content(self, report_type: str, param: str = ""):
        """
        Retrieves formatted report content, format type ('markdown'/'csv'/'text'), and file metadata
        for Right Sidebar preview.
        Supported report_types: 'tagday', 'revision', 'storage', 'sprint', 'workload_csv', 'team_motivation'.
        """
        r_type = (report_type or "").strip().lower()
        eff_dir = self.get_effective_reports_dir()

        if r_type in ("tagday", "tag_day"):
            candidates = [
                os.path.join(eff_dir, devops_helper.TAGDAY_FILE_MD),
                os.path.join(eff_dir, "TAGDAY.md"),
                os.path.join(os.getcwd(), devops_helper.TAGDAY_FILE_MD),
                os.path.join(os.getcwd(), "TAGDAY.md"),
            ]
            for c in candidates:
                if os.path.isfile(c):
                    res = self.get_file_content(c)
                    if res.get("success"):
                        res["title"] = "Tag Day Release Report"
                        res["format"] = "markdown"
                        return res
            # Fallback to in-memory tag day data if file not yet written to disk
            if self._tagday_data and self._tagday_data.get("repos_summary"):
                import generate_tagday_report
                try:
                    md_text = generate_tagday_report.build_tagday_markdown(self._tagday_data, project_id=self.selectedProject)
                    return {
                        "success": True,
                        "title": "Tag Day Release Report (Live Draft)",
                        "format": "markdown",
                        "file_path": os.path.join(eff_dir, devops_helper.TAGDAY_FILE_MD),
                        "file_name": devops_helper.TAGDAY_FILE_MD,
                        "content": md_text,
                        "line_count": len(md_text.splitlines()),
                        "word_count": len(re.findall(r"\b\w+\b", md_text)),
                        "size_bytes": len(md_text.encode("utf-8")),
                        "modified_at": self._tagday_data.get("generated_at", "") or "Just now"
                    }
                except Exception as e:
                    logger.debug(f"Could not build draft tagday markdown: {e}")
            res = self.get_file_content(os.path.join(eff_dir, devops_helper.TAGDAY_FILE_MD))
            res["title"] = "Tag Day Release Report"
            res["format"] = "markdown"
            return res

        elif r_type in ("revision", "release_notes"):
            candidates = [
                os.path.join(eff_dir, devops_helper.REVISION_FILE_MD),
                os.path.join(eff_dir, "REVISION.md"),
                os.path.join(eff_dir, "doc", "04_Development", "REVISION.md"),
                os.path.join(os.getcwd(), "doc", "04_Development", "REVISION.md"),
                os.path.join(os.getcwd(), "REVISION.md"),
                os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "doc", "04_Development", "REVISION.md"),
            ]
            for c in candidates:
                if os.path.isfile(c):
                    res = self.get_file_content(c)
                    if res.get("success"):
                        res["title"] = "Release Notes & Revision History"
                        res["format"] = "markdown"
                        return res
            res = self.get_file_content(os.path.join(eff_dir, devops_helper.REVISION_FILE_MD))
            res["title"] = "Release Notes & Revision History"
            res["format"] = "markdown"
            return res

        elif r_type in ("storage", "artifacts"):
            candidates = [
                os.path.join(eff_dir, devops_helper.BUILD_ARTIFACTS_MD),
                os.path.join(eff_dir, "BUILD_ARTIFACTS.md"),
                os.path.join(eff_dir, "STORAGE.md"),
                os.path.join(os.getcwd(), "reports", devops_helper.BUILD_ARTIFACTS_MD),
                os.path.join(os.getcwd(), "reports", "BUILD_ARTIFACTS.md"),
                os.path.join(os.getcwd(), "reports", "STORAGE.md"),
                os.path.join(os.getcwd(), devops_helper.BUILD_ARTIFACTS_MD),
                os.path.join(os.getcwd(), "BUILD_ARTIFACTS.md"),
                os.path.join(os.getcwd(), "STORAGE.md"),
            ]
            for c in candidates:
                if os.path.isfile(c):
                    res = self.get_file_content(c)
                    if res.get("success"):
                        res["title"] = "Storage & Build Artifacts Report"
                        res["format"] = "markdown"
                        return res

            # Try generating dynamic markdown from cache DB if available
            if self._cache_db:
                try:
                    import generate_artifacts_report
                    artifacts = generate_artifacts_report.load_artifacts_data(self._cache_db)
                    if artifacts:
                        metrics = generate_artifacts_report.calculate_metrics(artifacts)
                        md_content = generate_artifacts_report.generate_markdown_report(
                            metrics,
                            artifacts,
                            output_path=os.path.join(eff_dir, devops_helper.BUILD_ARTIFACTS_MD),
                            project_name=devops_helper.AZURE_PROJECT_ID,
                            csv_filename=devops_helper.BUILD_ARTIFACTS_CSV
                        )
                        if md_content:
                            return {
                                "success": True,
                                "title": "Storage & Build Artifacts Report",
                                "format": "markdown",
                                "file_path": os.path.join(eff_dir, devops_helper.BUILD_ARTIFACTS_MD),
                                "file_name": devops_helper.BUILD_ARTIFACTS_MD,
                                "content": md_content,
                                "line_count": len(md_content.splitlines()),
                                "word_count": len(re.findall(r"\b\w+\b", md_content)),
                                "size_bytes": len(md_content.encode("utf-8")),
                                "modified_at": "Live generated"
                            }
                except Exception as e:
                    logger.debug(f"Could not render full storage markdown: {e}")

            # Structured live fallback from _storage_data
            s_data = self._storage_data or {}
            repo_groups = s_data.get("artifacts_by_repo", [])
            total_builds = s_data.get("total_builds", 0)
            total_artifacts = s_data.get("total_artifacts", 0)
            total_gb = s_data.get("total_size_gb", "0.00")
            active_gb = s_data.get("active_size_gb", "0.00")
            deleted_gb = s_data.get("deleted_size_gb", "0.00")

            md_lines = [
                "# 📦 Build Artifact & Storage Report",
                "",
                f"> **Generated at:** {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  ",
                f"> **Target Directory:** `{eff_dir}`  ",
                "",
                "## 📊 Storage Metrics Summary",
                "",
                "| Metric | Count / Size | Description |",
                "| :--- | :--- | :--- |",
                f"| **Total Builds Tracked** | `{total_builds}` | Completed pipeline builds analyzed |",
                f"| **Total Artifact Packages** | `{total_artifacts}` | Published drop folders and build artifacts |",
                f"| **Total Storage Footprint** | `{total_gb} GB` | Combined active and historical storage |",
                f"| **Active Storage in Use** | `{active_gb} GB` | Current retained build packages |",
                f"| **Reclaimed / Deleted** | `{deleted_gb} GB` | Cleaned up artifact storage |",
                "",
                "## 📂 Repository Breakdown",
                "",
                "| Repository | Builds | Artifacts | Active Size | Total Size |",
                "| :--- | :--- | :--- | :--- | :--- |"
            ]
            if repo_groups:
                for grp in repo_groups:
                    r_name = grp.get("repo_name", "-")
                    b_count = grp.get("builds_count", 0)
                    a_count = grp.get("artifacts_count", 0)
                    act_sz = f"{grp.get('active_size_mb', 0):.2f} MB"
                    tot_sz = grp.get("total_size_str", "0 MB")
                    md_lines.append(f"| **{r_name}** | {b_count} | {a_count} | `{act_sz}` | `{tot_sz}` |")
            else:
                md_lines.append("| *No repository artifact data cached yet* | - | - | - | - |")
                md_lines.append("")
                md_lines.append("*Click '⚡ Generate Storage Report' in the Storage page to sync live builds and generate full analysis.*")

            content = "\n".join(md_lines)
            return {
                "success": True,
                "title": "Storage & Build Artifacts Report",
                "format": "markdown",
                "file_path": os.path.join(eff_dir, devops_helper.BUILD_ARTIFACTS_MD),
                "file_name": devops_helper.BUILD_ARTIFACTS_MD,
                "content": content,
                "line_count": len(md_lines),
                "word_count": len(re.findall(r"\b\w+\b", content)),
                "size_bytes": len(content.encode("utf-8")),
                "modified_at": "Live snapshot"
            }

        elif r_type in ("sprint", "sprint_report"):
            clean_sprint = self._get_default_sprint_name(param)
            candidates = [
                os.path.join(eff_dir, f"SPRINT_REPORT_{clean_sprint}.md"),
                os.path.join(eff_dir, f"SPRINT_{clean_sprint}.md"),
                os.path.join(os.getcwd(), f"SPRINT_REPORT_{clean_sprint}.md"),
                os.path.join(os.getcwd(), f"SPRINT_{clean_sprint}.md"),
            ]
            for c in candidates:
                if os.path.isfile(c):
                    res = self.get_file_content(c)
                    if res.get("success"):
                        res["title"] = f"Sprint Report - {clean_sprint}"
                        res["format"] = "markdown"
                        return res

            # Live full rendered sprint markdown fallback
            try:
                import generate_sprint_report
                work_items = self._work_items if self._work_items else None
                data = generate_sprint_report.generate_sprint_report_data(
                    self._cache_db, sprint_name=clean_sprint, work_items=work_items
                )
                md_text = generate_sprint_report.render_sprint_markdown(data)
                if md_text:
                    return {
                        "success": True,
                        "title": f"Sprint Report - {clean_sprint}",
                        "format": "markdown",
                        "file_path": os.path.join(eff_dir, f"SPRINT_REPORT_{clean_sprint}.md"),
                        "file_name": f"SPRINT_REPORT_{clean_sprint}.md",
                        "content": md_text,
                        "line_count": len(md_text.splitlines()),
                        "word_count": len(re.findall(r"\b\w+\b", md_text)),
                        "size_bytes": len(md_text.encode("utf-8")),
                        "modified_at": "Live generated"
                    }
            except Exception as e:
                logger.debug(f"Could not render full sprint markdown: {e}")

            matching_wis = [w for w in (self._work_items or []) if (w.get("sprint_week_name") == clean_sprint or clean_sprint in (w.get("iteration_path") or ""))]
            md_lines = [
                f"# Sprint Report: {clean_sprint}",
                "",
                f"**Generated:** {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | **Items:** {len(matching_wis)}",
                "",
                "| ID | Type | Title | State | Assigned To | Target Date |",
                "|---|---|---|---|---|---|"
            ]
            for wi in matching_wis:
                t_date = wi.get("target_date") or "-"
                md_lines.append(f"| #{wi.get('id')} | {wi.get('type')} | {wi.get('title')} | {wi.get('state')} | {wi.get('assigned_to')} | {t_date} |")

            content = "\n".join(md_lines)
            return {
                "success": True,
                "title": f"Sprint Report - {clean_sprint}",
                "format": "markdown",
                "file_path": os.path.join(eff_dir, f"SPRINT_REPORT_{clean_sprint}.md"),
                "file_name": f"SPRINT_REPORT_{clean_sprint}.md",
                "content": content,
                "line_count": len(md_lines),
                "word_count": len(re.findall(r"\b\w+\b", content)),
                "size_bytes": len(content.encode("utf-8")),
                "modified_at": "Live snapshot"
            }

        elif r_type in ("rescheduling", "shifts", "iteration_shifts", "moved_items"):
            candidates = [
                os.path.join(eff_dir, "RESCHEDULING_REPORT.md"),
                os.path.join(eff_dir, "doc", "04_Development", "RESCHEDULING_REPORT.md"),
                os.path.join(os.getcwd(), "RESCHEDULING_REPORT.md"),
                os.path.join(os.getcwd(), "doc", "04_Development", "RESCHEDULING_REPORT.md"),
            ]
            for c in candidates:
                if os.path.isfile(c):
                    res = self.get_file_content(c)
                    if res.get("success"):
                        res["title"] = "Iteration Shifts & Rescheduling Report"
                        res["format"] = "markdown"
                        return res
            # Fallback draft generation
            try:
                import generate_rescheduling_report
                temp_res = generate_rescheduling_report.generate_rescheduling_report(
                    self._cache_db,
                    output_md=None,
                    output_csv=None,
                    review_status=None
                )
                md_text = temp_res.get("markdown", "")
                if md_text:
                    return {
                        "success": True,
                        "title": "Iteration Shifts & Rescheduling Report (Live)",
                        "format": "markdown",
                        "file_path": os.path.join(eff_dir, "RESCHEDULING_REPORT.md"),
                        "file_name": "RESCHEDULING_REPORT.md",
                        "content": md_text,
                        "line_count": len(md_text.splitlines()),
                        "word_count": len(re.findall(r"\b\w+\b", md_text)),
                        "size_bytes": len(md_text.encode("utf-8")),
                        "modified_at": "Live generated"
                    }
            except Exception as e:
                logger.debug(f"Could not build draft rescheduling markdown: {e}")
            res = self.get_file_content(os.path.join(eff_dir, "RESCHEDULING_REPORT.md"))
            res["title"] = "Iteration Shifts & Rescheduling Report"
            res["format"] = "markdown"
            return res

        elif r_type in ("pipelines", "build_pipelines", "jenkins"):
            candidates = [
                os.path.join(eff_dir, devops_helper.BUILD_PIPELINES_MD),
                os.path.join(eff_dir, "BUILD_PIPELINES.md"),
            ]
            if not getattr(self, "_reports_dir", ""):
                candidates.extend([
                    os.path.join(os.getcwd(), "reports", devops_helper.BUILD_PIPELINES_MD),
                    os.path.join(os.getcwd(), "reports", "BUILD_PIPELINES.md"),
                    os.path.join(os.getcwd(), devops_helper.BUILD_PIPELINES_MD),
                    os.path.join(os.getcwd(), "BUILD_PIPELINES.md"),
                ])
            for c in candidates:
                if os.path.isfile(c):
                    res = self.get_file_content(c)
                    if res.get("success"):
                        res["title"] = "Jenkins Build Pipelines Health & Culprit Report"
                        res["format"] = "markdown"
                        return res

            if self._cache_db:
                try:
                    import generate_pipelines_report
                    rep_data = generate_pipelines_report.analyze_pipelines_health(self._cache_db)
                    md_content = generate_pipelines_report.generate_markdown_report(
                        rep_data,
                        output_path=None,
                        project_name=devops_helper.AZURE_PROJECT_ID or "DefaultProject",
                        csv_filename=devops_helper.BUILD_PIPELINES_CSV,
                    )
                    if md_content:
                        return {
                            "success": True,
                            "title": "Jenkins Build Pipelines Health & Culprit Report",
                            "format": "markdown",
                            "file_path": os.path.join(eff_dir, devops_helper.BUILD_PIPELINES_MD),
                            "file_name": devops_helper.BUILD_PIPELINES_MD,
                            "content": md_content,
                            "line_count": len(md_content.splitlines()),
                            "word_count": len(re.findall(r"\b\w+\b", md_content)),
                            "size_bytes": len(md_content.encode("utf-8")),
                            "modified_at": "Live generated",
                        }
                except Exception as e:
                    logger.debug(f"Could not render live pipelines markdown: {e}")

            res = self.get_file_content(os.path.join(eff_dir, devops_helper.BUILD_PIPELINES_MD))
            res["title"] = "Jenkins Build Pipelines Health & Culprit Report"
            res["format"] = "markdown"
            return res

        elif r_type in ("team_motivation", "motivation"):
            content = self.get_team_motivation_markdown_summary()
            return {
                "success": True,
                "title": "Team Motivation & Sprint Retro Summary",
                "format": "markdown",
                "file_path": "clipboard://retro_summary.md",
                "file_name": "team_retro_summary.md",
                "content": content,
                "line_count": len(content.splitlines()),
                "word_count": len(re.findall(r"\b\w+\b", content)),
                "size_bytes": len(content.encode("utf-8")),
                "modified_at": "Live calculated"
            }

        else:
            res = self.get_file_content(report_type or param)
            res["title"] = os.path.basename(res.get("file_path") or report_type)
            res["format"] = "csv" if (res.get("file_name", "").endswith(".csv")) else ("markdown" if res.get("file_name", "").endswith(".md") else "text")
            return res

    @Slot(str, result="QVariantMap")
    def parse_csv_to_table(self, csv_content_or_path: str):
        """
        Parses CSV string or file into structured table headers and rows.
        """
        import csv
        import io
        if not csv_content_or_path:
            return {"headers": [], "rows": [], "total_rows": 0, "total_cols": 0}

        text = csv_content_or_path
        if os.path.isfile(csv_content_or_path):
            try:
                with open(csv_content_or_path, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except Exception as e:
                logger.error(f"Failed to read CSV file: {e}")
                return {"headers": [], "rows": [], "total_rows": 0, "total_cols": 0, "error": str(e)}

        try:
            reader = csv.reader(io.StringIO(text.strip()))
            all_rows = list(reader)
            if not all_rows:
                return {"headers": [], "rows": [], "total_rows": 0, "total_cols": 0}

            headers = all_rows[0]
            rows = all_rows[1:]
            return {
                "headers": headers,
                "rows": rows[:500],
                "total_rows": len(rows),
                "total_cols": len(headers)
            }
        except Exception as e:
            logger.error(f"Failed to parse CSV: {e}")
            return {"headers": [], "rows": [], "total_rows": 0, "total_cols": 0, "error": str(e)}

    @Slot(str, result="QVariantMap")
    def get_member_workload_details(self, assignee_name: str):
        """
        Calculates detailed workload, active sprint focus, work items list,
        and state breakdown for a specific team member.
        """
        name = (assignee_name or "").strip()
        matching = []
        is_all = not name or name.upper() == "ALL"

        for wi in self._work_items:
            assigned = wi.get("assigned_to") or ""
            if is_all or assigned.strip().lower() == name.lower():
                matching.append(wi)

        total = len(matching)
        active_count = 0
        closed_count = 0
        new_count = 0
        overdue_count = 0
        stories_total = 0
        stories_solved = 0
        bugs_total = 0
        bugs_solved = 0
        tasks_total = 0
        tasks_solved = 0
        by_type_map = {}
        by_sprint_map = {}
        by_milestone_map = {}
        by_state_map = {}

        for wi in matching:
            state = (wi.get("state") or "New").strip()
            wtype = (wi.get("type") or "Task").strip()
            sprint = wi.get("sprint_week_name") or "Unplanned"
            ms = wi.get("milestone_name") or wi.get("effective_milestone_name") or ""
            urgency = wi.get("urgency_status") or "none"

            s_lower = state.lower()
            is_closed = s_lower in ("closed", "done", "resolved", "completed", "removed", "cut")
            if is_closed:
                closed_count += 1
            elif s_lower in ("active", "in progress", "doing", "investigating"):
                active_count += 1
            else:
                new_count += 1

            wtype_lower = wtype.lower()
            if wtype_lower in ("requirement", "user story", "story", "product backlog item"):
                stories_total += 1
                if is_closed:
                    stories_solved += 1
            elif wtype_lower in ("bug", "defect", "problem"):
                bugs_total += 1
                if is_closed:
                    bugs_solved += 1
            elif wtype_lower in ("task", "subtask"):
                tasks_total += 1
                if is_closed:
                    tasks_solved += 1

            if urgency == "overdue":
                overdue_count += 1

            by_type_map[wtype] = by_type_map.get(wtype, 0) + 1
            by_state_map[state] = by_state_map.get(state, 0) + 1
            if ms:
                by_milestone_map[ms] = by_milestone_map.get(ms, 0) + 1

            if sprint not in by_sprint_map:
                by_sprint_map[sprint] = {"sprint": sprint, "total": 0, "active": 0, "closed": 0, "overdue": 0}
            by_sprint_map[sprint]["total"] += 1
            if s_lower in ("closed", "done", "resolved", "completed"):
                by_sprint_map[sprint]["closed"] += 1
            else:
                by_sprint_map[sprint]["active"] += 1
            if urgency == "overdue":
                by_sprint_map[sprint]["overdue"] += 1

        completion_pct = round((closed_count / total * 100)) if total > 0 else 0

        def sprint_sort_key(s_dict):
            y, w, _ = utils.parse_sprint_week(s_dict["sprint"])
            return (y or 0, w or 0)
        sprints_list = sorted(by_sprint_map.values(), key=sprint_sort_key, reverse=True)

        sorted_wis = sorted(matching, key=lambda x: (x.get("urgency_status") == "overdue", x.get("id") or 0), reverse=True)
        recent_items = []
        for wi in sorted_wis[:30]:
            recent_items.append({
                "id": wi.get("id"),
                "title": wi.get("title") or f"Work Item #{wi.get('id')}",
                "type": wi.get("type") or "Task",
                "state": wi.get("state") or "New",
                "sprint_week_name": wi.get("sprint_week_name") or "",
                "iteration_path": wi.get("iteration_path") or "",
                "target_date": wi.get("target_date") or "",
                "deadline_str": wi.get("deadline_str") or "",
                "urgency_badge": wi.get("urgency_badge") or "",
                "urgency_color": wi.get("urgency_color") or "#8b949e",
                "urgency_status": wi.get("urgency_status") or "none",
                "tfs_url": wi.get("tfs_url") or "",
                "tfs_sprint_url": wi.get("tfs_sprint_url") or "",
                "milestone_name": wi.get("milestone_name") or wi.get("effective_milestone_name") or "",
                "level1_pbs": wi.get("level1_pbs") or "",
                "level2_pbs": wi.get("level2_pbs") or "",
                "is_prio1": wi.get("is_prio1", False)
            })

        parts = name.split()
        initials = "".join(p[0].upper() for p in parts[:2]) if parts else "U"

        return {
            "assignee": name,
            "initials": initials,
            "total_items": total,
            "active_items": active_count,
            "closed_items": closed_count,
            "new_items": new_count,
            "overdue_items": overdue_count,
            "completion_rate": completion_pct,
            "stories_total": stories_total,
            "stories_solved": stories_solved,
            "bugs_total": bugs_total,
            "bugs_solved": bugs_solved,
            "tasks_total": tasks_total,
            "tasks_solved": tasks_solved,
            "by_type": [{"type": k, "count": v} for k, v in sorted(by_type_map.items(), key=lambda x: x[1], reverse=True)],
            "by_state": [{"state": k, "count": v} for k, v in sorted(by_state_map.items(), key=lambda x: x[1], reverse=True)],
            "by_milestone": [{"milestone": k, "count": v} for k, v in sorted(by_milestone_map.items(), key=lambda x: x[1], reverse=True)],
            "sprints": sprints_list[:12],
            "work_items": recent_items
        }

    # =========================================================================
    # Universal Global Search (Work Items, Commits, PRs, OI, MP, Scenarios, Repos)
    # =========================================================================
    @Slot(str, str, int, result="QVariantMap")
    @Slot(str, str, result="QVariantMap")
    @Slot(str, result="QVariantMap")
    @Slot(result="QVariantMap")
    def global_search(self, query: str = "", category_filter: str = "ALL", limit: int = 80) -> dict:
        """
        Performs ultra-fast, cross-domain search across Work Items, Git Commits,
        Pull Requests, Open Item codes (OI/OIL), Merkpunkt codes (MP), Scenarios,
        Repositories, and Milestones.
        """
        q = (query or "").strip()
        cat_filter = (category_filter or "ALL").upper().strip()
        max_limit = max(10, min(300, int(limit or 80)))

        counts = {
            "all": 0,
            "work_items": 0,
            "commits": 0,
            "pull_requests": 0,
            "open_items": 0,
            "merkpunkte": 0,
            "scenarios": 0,
            "repositories": 0,
            "milestones": 0,
        }

        if not q:
            return {
                "query": "",
                "category_filter": cat_filter,
                "total_count": 0,
                "counts_by_category": counts,
                "results": [],
            }

        q_lower = q.lower()
        q_clean = q.lstrip("#").lstrip("!").strip()
        
        # Check if query contains numeric ID (e.g. 12345, #12345, PR 42, WI 12345)
        num_match = re.search(r'\b\d+\b', q)
        query_num = int(num_match.group(0)) if num_match else None
        
        # Extract schematic tags from search query (e.g. [OI_171], [MP_01], [SCENARIO_12])
        extracted_query_schematics = devops_helper.extract_schematics_from_text(q)
        is_oi_query = bool(re.search(r'\b(oi|oil)[_\-\s]?\d*\b', q_lower)) or any("[OI_" in s or "[OIL_" in s for s in extracted_query_schematics)
        is_mp_query = bool(re.search(r'\b(mp)[_\-\s]?\d*\b', q_lower)) or any("[MP_" in s for s in extracted_query_schematics)
        is_scenario_query = bool(re.search(r'\b(scenario|scen)[_\-\s]?\d*\b', q_lower)) or any("[SCENARIO_" in s or "[SCEN_" in s for s in extracted_query_schematics)

        # ADO / TFS URL components
        base_url = (getattr(devops_helper, "AZURE_BASE_URL", "") or "").rstrip("/")
        col = (getattr(devops_helper, "DEFAULT_COLLECTION", "") or getattr(devops_helper, "AZURE_COLLECTION", "") or "").strip("/")
        proj = (getattr(devops_helper, "DEFAULT_PROJECT", "") or getattr(devops_helper, "AZURE_PROJECT_ID", "") or "").strip("/")

        results_by_cat = {
            "work_items": [],
            "commits": [],
            "pull_requests": [],
            "open_items": [],
            "merkpunkte": [],
            "scenarios": [],
            "repositories": [],
            "milestones": [],
        }

        # ---------------------------------------------------------------------
        # 1. Search Work Items
        # ---------------------------------------------------------------------
        wis_to_search = self._work_items
        if not wis_to_search and self._cache_db:
            try:
                wis_to_search = self._cache_db.get_all_work_items(include_deleted=True)
            except Exception:
                wis_to_search = []

        for wi in wis_to_search:
            if wi.get("deleted"):
                continue
            wi_id = wi.get("id") or 0
            wi_title = wi.get("title") or f"Work Item #{wi_id}"
            wi_type = wi.get("type") or "Task"
            wi_state = wi.get("state") or "New"
            wi_assignee = wi.get("assigned_to") or "Unassigned"
            wi_tags = wi.get("tags") or ""
            if not wi_tags and wi.get("fields"):
                wi_tags = wi.get("fields", {}).get("System.Tags") or ""
            elif not wi_tags and wi.get("raw_json"):
                try:
                    wi_tags = json.loads(wi["raw_json"]).get("fields", {}).get("System.Tags") or ""
                except Exception:
                    pass

            wi_sprint = wi.get("sprint_week_name") or wi.get("iteration_name") or ""
            wi_url = wi.get("tfs_url") or (f"{base_url}/{col}/{proj}/_workitems/edit/{wi_id}" if base_url else "")

            # Extract schematics from title and tags
            combined_text = f"{wi_title} {wi_tags}"
            schematics = devops_helper.extract_schematics_from_text(combined_text)

            # Match calculation & Scoring
            matched = False
            relevance = 0

            has_schematic_match = (
                any(s in extracted_query_schematics for s in schematics)
                or any(q_lower in s.lower() for s in schematics)
                or any(q_lower.replace("-", "_") in s.lower().replace("-", "_") for s in schematics)
                or any(q_lower.replace("_", "-") in s.lower().replace("_", "-") for s in schematics)
            )

            if query_num and wi_id == query_num:
                matched = True
                relevance += 1000  # Exact ID match gets highest priority
            elif str(wi_id).startswith(q_clean):
                matched = True
                relevance += 500
            elif q_lower in wi_title.lower():
                matched = True
                relevance += 200
            elif q_lower in str(wi_assignee).lower():
                matched = True
                relevance += 100
            elif q_lower in str(wi_tags).lower():
                matched = True
                relevance += 150
            elif q_lower in str(wi_sprint).lower():
                matched = True
                relevance += 50
            elif has_schematic_match:
                matched = True
                relevance += 300

            if matched:
                t_lower = str(wi_type).lower()
                is_bug = t_lower in ("bug", "defect", "problem")
                is_story = t_lower in ("requirement", "user story", "story", "product backlog item")
                is_feat = t_lower in ("feature", "epic")
                icon = "🐛" if is_bug else ("🎯" if is_feat else ("📘" if is_story else "📋"))
                badge_color = "#f85149" if is_bug else ("#a371f7" if is_feat else ("#58a6ff" if is_story else "#3fb950"))

                item_payload = {
                    "key": f"wi_{wi_id}",
                    "category": "work_items",
                    "category_label": "Work Item",
                    "type": wi_type,
                    "icon": icon,
                    "id": str(wi_id),
                    "title": wi_title,
                    "subtitle": f"{wi_type} • {wi_state} • {wi_assignee} • {wi_sprint or 'Backlog'}",
                    "badge": f"#{wi_id}",
                    "badge_color": badge_color,
                    "state": wi_state,
                    "assignee": wi_assignee,
                    "iteration": wi_sprint,
                    "schematics": schematics,
                    "url": wi_url,
                    "action_type": "open_work_item",
                    "target_id": wi_id,
                    "relevance": relevance,
                }
                results_by_cat["work_items"].append(item_payload)

                # Check if it belongs to Open Items, Merkpunkte, or Scenarios
                has_oi = any("[OI_" in s or "[OIL_" in s for s in schematics) or ("OI" in str(wi_tags))
                has_mp = any("[MP_" in s for s in schematics) or ("MP" in str(wi_tags))
                has_scen = any("[SCENARIO_" in s or "[SCEN_" in s for s in schematics) or ("scenario" in str(wi_tags).lower())

                if has_oi and (is_oi_query or cat_filter in ("ALL", "OPEN_ITEMS")):
                    oi_copy = dict(item_payload)
                    oi_copy["key"] = f"oi_wi_{wi_id}"
                    oi_copy["category"] = "open_items"
                    oi_copy["category_label"] = "Open Item"
                    oi_copy["icon"] = "📌"
                    oi_copy["badge"] = next((s for s in schematics if "[OI_" in s or "[OIL_" in s), f"OI #{wi_id}")
                    oi_copy["badge_color"] = "#d29922"
                    results_by_cat["open_items"].append(oi_copy)

                if has_mp and (is_mp_query or cat_filter in ("ALL", "MERKPUNKTE")):
                    mp_copy = dict(item_payload)
                    mp_copy["key"] = f"mp_wi_{wi_id}"
                    mp_copy["category"] = "merkpunkte"
                    mp_copy["category_label"] = "Merkpunkt"
                    mp_copy["icon"] = "💡"
                    mp_copy["badge"] = next((s for s in schematics if "[MP_" in s), f"MP #{wi_id}")
                    mp_copy["badge_color"] = "#3fb950"
                    results_by_cat["merkpunkte"].append(mp_copy)

                if has_scen and (is_scenario_query or cat_filter in ("ALL", "SCENARIOS")):
                    scen_copy = dict(item_payload)
                    scen_copy["key"] = f"scen_wi_{wi_id}"
                    scen_copy["category"] = "scenarios"
                    scen_copy["category_label"] = "Scenario"
                    scen_copy["icon"] = "🎬"
                    scen_copy["badge"] = next((s for s in schematics if "[SCEN" in s), "Scenario")
                    scen_copy["badge_color"] = "#f0883e"
                    results_by_cat["scenarios"].append(scen_copy)

        # ---------------------------------------------------------------------
        # 2. Search Pull Requests
        # ---------------------------------------------------------------------
        prs_to_search = getattr(self, "_pull_requests", None) or []
        if not prs_to_search and self._cache_db:
            try:
                with self._cache_db._connection() as conn:
                    rows = conn.execute(
                        "SELECT id, repo_id, title, status, source_branch, target_branch, created_by, raw_json FROM pull_requests"
                    ).fetchall()
                    prs_to_search = [dict(r) for r in rows]
            except Exception as e:
                logger.debug(f"Error fetching PRs from DB for search: {e}")
                prs_to_search = []

        for pr in prs_to_search:
            pr_id = pr.get("id") or pr.get("pr_id") or 0
            pr_title = pr.get("title") or f"PR #{pr_id}"
            pr_repo = pr.get("repo_name") or pr.get("repo_id") or "Repository"
            pr_source = pr.get("source_branch") or ""
            pr_target = pr.get("target_branch") or ""
            pr_status = pr.get("status") or "active"
            pr_creator = pr.get("created_by") or ""
            pr_url = pr.get("web_url") or (f"{base_url}/{col}/{proj}/_git/{pr_repo}/pullrequest/{pr_id}" if base_url else "")

            schematics = devops_helper.extract_schematics_from_text(pr_title)

            matched = False
            relevance = 0

            has_schematic_match = (
                any(s in extracted_query_schematics for s in schematics)
                or any(q_lower in s.lower() for s in schematics)
                or any(q_lower.replace("-", "_") in s.lower().replace("-", "_") for s in schematics)
                or any(q_lower.replace("_", "-") in s.lower().replace("_", "-") for s in schematics)
            )

            if query_num and pr_id == query_num:
                matched = True
                relevance += 950
            elif str(pr_id).startswith(q_clean):
                matched = True
                relevance += 450
            elif q_lower in pr_title.lower():
                matched = True
                relevance += 200
            elif q_lower in pr_repo.lower():
                matched = True
                relevance += 120
            elif q_lower in pr_creator.lower():
                matched = True
                relevance += 100
            elif q_lower in pr_source.lower() or q_lower in pr_target.lower():
                matched = True
                relevance += 100
            elif has_schematic_match:
                matched = True
                relevance += 300

            if matched:
                pr_badge_color = "#a371f7" if pr_status == "completed" else ("#3fb950" if pr_status == "active" else "#8b949e")
                pr_payload = {
                    "key": f"pr_{pr_id}",
                    "category": "pull_requests",
                    "category_label": "Pull Request",
                    "type": "Pull Request",
                    "icon": "🔀",
                    "id": str(pr_id),
                    "title": pr_title,
                    "subtitle": f"PR #{pr_id} in {pr_repo} • {pr_source} ➔ {pr_target} • by {pr_creator or 'Unknown'} ({pr_status})",
                    "badge": f"PR #{pr_id}",
                    "badge_color": pr_badge_color,
                    "state": pr_status,
                    "assignee": pr_creator,
                    "repo": pr_repo,
                    "schematics": schematics,
                    "url": pr_url,
                    "action_type": "open_url",
                    "target_id": pr_id,
                    "relevance": relevance,
                }
                results_by_cat["pull_requests"].append(pr_payload)

                # Check if PR maps to OI, MP, or Scenario
                if any("[OI_" in s or "[OIL_" in s for s in schematics) and (is_oi_query or cat_filter in ("ALL", "OPEN_ITEMS")):
                    oi_pr = dict(pr_payload)
                    oi_pr["key"] = f"oi_pr_{pr_id}"
                    oi_pr["category"] = "open_items"
                    oi_pr["category_label"] = "Open Item (PR)"
                    oi_pr["icon"] = "📌"
                    oi_pr["badge"] = next((s for s in schematics if "[OI_" in s or "[OIL_" in s), f"OI (PR #{pr_id})")
                    oi_pr["badge_color"] = "#d29922"
                    results_by_cat["open_items"].append(oi_pr)

                if any("[MP_" in s for s in schematics) and (is_mp_query or cat_filter in ("ALL", "MERKPUNKTE")):
                    mp_pr = dict(pr_payload)
                    mp_pr["key"] = f"mp_pr_{pr_id}"
                    mp_pr["category"] = "merkpunkte"
                    mp_pr["category_label"] = "Merkpunkt (PR)"
                    mp_pr["icon"] = "💡"
                    mp_pr["badge"] = next((s for s in schematics if "[MP_" in s), f"MP (PR #{pr_id})")
                    mp_pr["badge_color"] = "#3fb950"
                    results_by_cat["merkpunkte"].append(mp_pr)

                if any("[SCENARIO_" in s or "[SCEN_" in s for s in schematics) and (is_scenario_query or cat_filter in ("ALL", "SCENARIOS")):
                    scen_pr = dict(pr_payload)
                    scen_pr["key"] = f"scen_pr_{pr_id}"
                    scen_pr["category"] = "scenarios"
                    scen_pr["category_label"] = "Scenario (PR)"
                    scen_pr["icon"] = "🎬"
                    scen_pr["badge"] = next((s for s in schematics if "[SCEN" in s), "Scenario (PR)")
                    scen_pr["badge_color"] = "#f0883e"
                    results_by_cat["scenarios"].append(scen_pr)

        # ---------------------------------------------------------------------
        # 3. Search Git Commits (via SQLite database)
        # ---------------------------------------------------------------------
        if self._cache_db:
            try:
                with self._cache_db._connection() as conn:
                    commit_sql = """
                        SELECT commit_id, comment, author_name, author_date, repo_id
                        FROM commits
                        WHERE commit_id LIKE ? OR comment LIKE ? OR author_name LIKE ? OR repo_id LIKE ?
                        ORDER BY author_date DESC
                        LIMIT 60
                    """
                    pattern = f"%{q}%"
                    c_rows = conn.execute(commit_sql, (pattern, pattern, pattern, pattern)).fetchall()
                    for cr in c_rows:
                        cid = cr["commit_id"] or ""
                        short_cid = cid[:8] if len(cid) >= 8 else cid
                        comment = (cr["comment"] or "").strip()
                        c_title = comment.split("\n")[0] if comment else f"Commit {short_cid}"
                        c_author = cr["author_name"] or "Unknown"
                        c_date = (cr["author_date"] or "").split("T")[0]
                        c_repo = cr["repo_id"] or "Repository"
                        c_url = f"{base_url}/{col}/{proj}/_git/{c_repo}/commit/{cid}" if base_url else ""

                        schematics = devops_helper.extract_schematics_from_text(comment)

                        relevance = 150
                        has_schematic_match = (
                            any(s in extracted_query_schematics for s in schematics)
                            or any(q_lower in s.lower() for s in schematics)
                            or any(q_lower.replace("-", "_") in s.lower().replace("-", "_") for s in schematics)
                            or any(q_lower.replace("_", "-") in s.lower().replace("_", "-") for s in schematics)
                        )

                        if cid.lower().startswith(q_lower):
                            relevance += 700
                        elif q_lower in short_cid.lower():
                            relevance += 500
                        elif q_lower in c_title.lower():
                            relevance += 180
                        elif has_schematic_match:
                            relevance += 250

                        commit_payload = {
                            "key": f"commit_{short_cid}",
                            "category": "commits",
                            "category_label": "Commit",
                            "type": "Commit",
                            "icon": "📜",
                            "id": short_cid,
                            "full_id": cid,
                            "title": c_title,
                            "subtitle": f"Commit {short_cid} in {c_repo} • by {c_author} on {c_date}",
                            "badge": short_cid,
                            "badge_color": "#d29922",
                            "state": "Committed",
                            "assignee": c_author,
                            "repo": c_repo,
                            "schematics": schematics,
                            "url": c_url,
                            "action_type": "open_url",
                            "target_id": cid,
                            "relevance": relevance,
                        }
                        results_by_cat["commits"].append(commit_payload)

                        if any("[OI_" in s or "[OIL_" in s for s in schematics) and (is_oi_query or cat_filter in ("ALL", "OPEN_ITEMS")):
                            oi_c = dict(commit_payload)
                            oi_c["key"] = f"oi_commit_{short_cid}"
                            oi_c["category"] = "open_items"
                            oi_c["category_label"] = "Open Item (Commit)"
                            oi_c["icon"] = "📌"
                            oi_c["badge"] = next((s for s in schematics if "[OI_" in s or "[OIL_" in s), f"OI ({short_cid})")
                            results_by_cat["open_items"].append(oi_c)

                        if any("[MP_" in s for s in schematics) and (is_mp_query or cat_filter in ("ALL", "MERKPUNKTE")):
                            mp_c = dict(commit_payload)
                            mp_c["key"] = f"mp_commit_{short_cid}"
                            mp_c["category"] = "merkpunkte"
                            mp_c["category_label"] = "Merkpunkt (Commit)"
                            mp_c["icon"] = "💡"
                            mp_c["badge"] = next((s for s in schematics if "[MP_" in s), f"MP ({short_cid})")
                            results_by_cat["merkpunkte"].append(mp_c)

                        if any("[SCENARIO_" in s or "[SCEN_" in s for s in schematics) and (is_scenario_query or cat_filter in ("ALL", "SCENARIOS")):
                            scen_c = dict(commit_payload)
                            scen_c["key"] = f"scen_commit_{short_cid}"
                            scen_c["category"] = "scenarios"
                            scen_c["category_label"] = "Scenario (Commit)"
                            scen_c["icon"] = "🎬"
                            scen_c["badge"] = next((s for s in schematics if "[SCEN" in s), "Scenario (Commit)")
                            results_by_cat["scenarios"].append(scen_c)
            except Exception as e:
                logger.debug(f"Error querying commits for search: {e}")

        # ---------------------------------------------------------------------
        # 4. Search Repositories
        # ---------------------------------------------------------------------
        repos_to_search = getattr(self, "_repositories", None) or []
        if not repos_to_search and self._cache_db:
            try:
                with self._cache_db._connection() as conn:
                    rows = conn.execute(
                        "SELECT id, name, default_branch, web_url FROM repositories"
                    ).fetchall()
                    repos_to_search = [dict(r) for r in rows]
            except Exception as e:
                logger.debug(f"Error fetching repositories from DB for search: {e}")
                repos_to_search = []

        for r in repos_to_search:
            r_name = r.get("name") or ""
            r_url = r.get("url") or r.get("web_url") or (f"{base_url}/{col}/{proj}/_git/{r_name}" if base_url else "")
            r_branch = r.get("default_branch") or "main"
            r_cat = r.get("category") or "General"

            matched = False
            relevance = 0

            if r_name.lower() == q_lower:
                matched = True
                relevance += 900
            elif q_lower in r_name.lower():
                matched = True
                relevance += 400
            elif q_lower in str(r_cat).lower():
                matched = True
                relevance += 150

            if matched:
                results_by_cat["repositories"].append({
                    "key": f"repo_{r_name}",
                    "category": "repositories",
                    "category_label": "Repository",
                    "type": "Repository",
                    "icon": "📦",
                    "id": r_name,
                    "title": r_name,
                    "subtitle": f"Branch: {r_branch} • Category: {r_cat}",
                    "badge": "Repo",
                    "badge_color": "#1f6feb",
                    "state": "Active",
                    "assignee": "",
                    "repo": r_name,
                    "schematics": [],
                    "url": r_url,
                    "action_type": "open_repo",
                    "target_id": r_name,
                    "relevance": relevance,
                })

        # ---------------------------------------------------------------------
        # 5. Search Milestones & Major Scenarios
        # ---------------------------------------------------------------------
        all_milestones = self.get_milestones()
        for m in all_milestones:
            m_id = m.get("id") or 0
            m_name = m.get("name") or ""
            m_desc = m.get("description") or ""
            m_cat = (m.get("category_id") or "").lower()
            m_cat_name = m.get("category_name") or "Milestone"
            m_date = m.get("target_date") or m.get("start_date") or ""
            m_team = m.get("team") or "All Teams"
            m_color = m.get("category_color") or "#79c0ff"
            m_icon = m.get("category_icon") or "🚩"

            matched = False
            relevance = 0

            if q_lower in m_name.lower():
                matched = True
                relevance += 400
            elif q_lower in m_desc.lower():
                matched = True
                relevance += 200
            elif q_lower in m_cat_name.lower() or q_lower in m_cat:
                matched = True
                relevance += 250

            if matched:
                is_scen = m_cat == "scenario" or "scenario" in m_name.lower()
                cat_key = "scenarios" if is_scen else "milestones"
                m_payload = {
                    "key": f"ms_{m_id}_{m_name}",
                    "category": cat_key,
                    "category_label": "Scenario" if is_scen else "Milestone",
                    "type": "Scenario" if is_scen else "Milestone",
                    "icon": m_icon if m_icon else ("🎬" if is_scen else "🚩"),
                    "id": str(m_id),
                    "title": m_name,
                    "subtitle": f"Target: {m_date or 'TBD'} • Category: {m_cat_name} • {m_team}",
                    "badge": m_cat_name,
                    "badge_color": m_color,
                    "state": "Planned",
                    "assignee": m_team,
                    "repo": "",
                    "schematics": [],
                    "url": "",
                    "action_type": "open_milestones",
                    "target_id": m_id,
                    "relevance": relevance,
                }
                results_by_cat[cat_key].append(m_payload)

        # ---------------------------------------------------------------------
        # Count & Filter Aggregation
        # ---------------------------------------------------------------------
        for cat_k, cat_items in results_by_cat.items():
            counts[cat_k] = len(cat_items)
            counts["all"] += len(cat_items)

        # Select items based on active category filter
        combined_results = []
        if cat_filter in ("ALL", ""):
            for cat_k, cat_items in results_by_cat.items():
                combined_results.extend(cat_items)
        elif cat_filter.lower() in results_by_cat:
            combined_results = results_by_cat[cat_filter.lower()]
        elif cat_filter == "WORK_ITEMS":
            combined_results = results_by_cat["work_items"]
        elif cat_filter == "COMMITS":
            combined_results = results_by_cat["commits"]
        elif cat_filter == "PULL_REQUESTS":
            combined_results = results_by_cat["pull_requests"]
        elif cat_filter == "OPEN_ITEMS":
            combined_results = results_by_cat["open_items"]
        elif cat_filter == "MERKPUNKTE":
            combined_results = results_by_cat["merkpunkte"]
        elif cat_filter == "SCENARIOS":
            combined_results = results_by_cat["scenarios"]
        elif cat_filter == "REPOSITORIES":
            combined_results = results_by_cat["repositories"]
        elif cat_filter == "MILESTONES":
            combined_results = results_by_cat["milestones"]

        # Sort by relevance descending
        sorted_results = sorted(combined_results, key=lambda x: x.get("relevance", 0), reverse=True)

        return {
            "query": q,
            "category_filter": cat_filter,
            "total_count": len(sorted_results),
            "counts_by_category": counts,
            "results": sorted_results[:max_limit],
        }

    @Slot(str, str, int, result="QVariantMap")
    @Slot(str, str, result="QVariantMap")
    @Slot(str, result="QVariantMap")
    @Slot(result="QVariantMap")
    def globalSearch(self, query: str = "", category_filter: str = "ALL", limit: int = 80) -> dict:
        """CamelCase alias for global_search."""
        return self.global_search(query=query, category_filter=category_filter, limit=limit)

    # -------------------------------------------------------------------------
    # Milestone 1 & Path 1: Submodule URL Auditor & Local Backup Manager
    # -------------------------------------------------------------------------

    def _get_migration_project_key(self) -> str:
        """Returns the active project identifier (or normalized DB path fallback) for per-project migration settings."""
        proj = str(getattr(self, "selectedProject", "") or getattr(self, "_project_id", "") or "").strip()
        if proj:
            return proj
        db_path = getattr(self, "_db_path", "") or getattr(getattr(self, "_cache_db", None), "db_path", "") or ""
        db_path_str = str(db_path).strip()
        if db_path_str and db_path_str != ":memory:":
            return os.path.normpath(os.path.abspath(db_path_str))
        return ""

    def _get_migration_setting(self, field_name: str, default=None):
        """
        Reads a Git-Mirror / Migration setting with per-project isolation:
        1. Active project SQLite DB `project_config` (`_MIGRATION_SETTING_DB_KEYS[field_name]`)
        2. `user_settings["migration_by_project"][proj_key][field_name]`
        3. Legacy global `user_settings["migration"]` / root key ONLY when `migration_by_project` is absent/empty
        4. Provided `default`.
        """
        db_key = self._MIGRATION_SETTING_DB_KEYS.get(field_name)
        cache_db = getattr(self, "_cache_db", None)
        if db_key and cache_db is not None:
            try:
                db_val = cache_db.get_config(db_key)
                if db_val is not None:
                    return db_val
            except Exception:
                pass

        cfg = _load_user_settings() or {}
        by_proj = cfg.get("migration_by_project") if isinstance(cfg.get("migration_by_project"), dict) else {}
        proj_key = self._get_migration_project_key()
        if proj_key and isinstance(by_proj.get(proj_key), dict):
            proj_mig = by_proj[proj_key]
            if field_name in proj_mig and proj_mig[field_name] is not None:
                return proj_mig[field_name]

        if not by_proj:
            mig = cfg.get("migration") if isinstance(cfg.get("migration"), dict) else {}
            if field_name in mig and mig[field_name] is not None:
                return mig[field_name]
            if field_name in cfg and cfg[field_name] is not None:
                return cfg[field_name]

        return default

    def _set_migration_setting(self, field_name: str, value) -> None:
        """Persists a Git-Mirror / Migration setting to the active project SQLite DB and per-project user settings."""
        db_key = self._MIGRATION_SETTING_DB_KEYS.get(field_name)
        cache_db = getattr(self, "_cache_db", None)
        if db_key and cache_db is not None:
            try:
                if isinstance(value, bool):
                    db_str = "true" if value else "false"
                elif value is None:
                    db_str = ""
                else:
                    db_str = str(value)
                cache_db.set_config(db_key, db_str)
            except Exception as e:
                logger.warning("Failed to persist migration setting %s to project DB: %s", db_key, e)

        try:
            cfg = _load_user_settings() or {}
            proj_key = self._get_migration_project_key()
            if proj_key:
                by_proj = dict(cfg.get("migration_by_project") or {}) if isinstance(cfg.get("migration_by_project"), dict) else {}
                proj_mig = dict(by_proj.get(proj_key) or {}) if isinstance(by_proj.get(proj_key), dict) else {}
                proj_mig[field_name] = value
                by_proj[proj_key] = proj_mig
                cfg["migration_by_project"] = by_proj
            else:
                mig = dict(cfg.get("migration") or {}) if isinstance(cfg.get("migration"), dict) else {}
                mig[field_name] = value
                cfg["migration"] = mig
            _save_user_settings(cfg)
        except Exception as e:
            logger.warning("Failed to persist migration setting %s to user settings: %s", field_name, e)

    @Property(str, notify=migrationSettingsChanged)
    def backupMode(self) -> str:
        """Returns the configured Path 1 backup format mode ('worktree', 'mirror', or 'both')."""
        raw = self._get_migration_setting("backup_mode", "both")
        mode = str(raw or "both").strip().lower()
        return mode if mode in ("worktree", "mirror", "both") else "both"

    @backupMode.setter
    def backupMode(self, value: str):
        clean_mode = str(value or "both").strip().lower()
        if clean_mode not in ("worktree", "mirror", "both"):
            clean_mode = "both"
        self._set_migration_setting("backup_mode", clean_mode)
        self.migrationSettingsChanged.emit()

    @Property(str, notify=migrationSettingsChanged)
    def backupTargetDir(self) -> str:
        """Returns the configured local backup target directory for Path 1."""
        raw = self._get_migration_setting("backup_target_dir", "")
        clean = str(raw or "").strip()
        if clean:
            return clean
        return os.path.join(self.reportsDir, "backup")

    @backupTargetDir.setter
    def backupTargetDir(self, value: str):
        clean_dir = str(value or "").strip()
        self._set_migration_setting("backup_target_dir", clean_dir)
        if clean_dir:
            try:
                self.configureGitSafeDirectory(clean_dir)
            except Exception:
                pass
        self.migrationSettingsChanged.emit()

    @Slot(str, result="QVariantList")
    @Slot(result="QVariantList")
    def configureGitSafeDirectory(self, target_dir: str = "") -> list:
        """
        Prepares global Git `safe.directory` configuration (`git config --global --add safe.directory ...`)
        for the selected backup directory, its `mirrors` and `worktrees` subdirectories, any existing
        mirror repositories, and `*` so network/UNC shares never fail with `detected dubious ownership`.
        """
        from azure.migration_service import ensure_git_safe_directories
        resolved_dir = (target_dir or "").strip() or self.backupTargetDir
        if not resolved_dir:
            return []
        mirrors_sub = os.path.join(resolved_dir, "mirrors")
        worktrees_sub = os.path.join(resolved_dir, "worktrees")
        paths = [resolved_dir, mirrors_sub, worktrees_sub]
        if os.path.isdir(mirrors_sub):
            try:
                with os.scandir(mirrors_sub) as it:
                    for entry in it:
                        if entry.is_dir():
                            paths.append(entry.path)
            except OSError:
                pass
        return ensure_git_safe_directories(paths=paths, include_wildcard=True)

    @Property(int, notify=migrationSettingsChanged)
    def backupGitTimeoutMinutes(self) -> int:
        """
        Returns the configured per-step Git timeout in minutes for repository backup/sync.
        `0` means unlimited (no timeout). Defaults to `60` minutes.
        """
        raw_val = self._get_migration_setting("git_timeout_minutes", None)
        if raw_val is None or str(raw_val).strip() == "":
            return 60
        try:
            val = int(raw_val)
            return max(0, val)
        except (ValueError, TypeError):
            return 60

    @backupGitTimeoutMinutes.setter
    def backupGitTimeoutMinutes(self, value: int):
        self.setBackupGitTimeoutMinutes(value)

    @Slot(int)
    def setBackupGitTimeoutMinutes(self, minutes: int):
        try:
            val = max(0, int(minutes))
        except (ValueError, TypeError):
            val = 60
        self._set_migration_setting("git_timeout_minutes", val)
        self.migrationSettingsChanged.emit()

    @Slot(result="QVariantList")
    def getSubmoduleAuditList(self) -> list:
        """Returns cached `.gitmodules` audit entries from SQLite."""
        if not self._cache_db or not hasattr(self._cache_db, "get_submodule_audit"):
            return []
        try:
            return self._cache_db.get_submodule_audit()
        except Exception as e:
            logger.error("Failed to read submodule audit list: %s", e)
            return []

    @Slot(result="QVariantList")
    def getMigrationStatusList(self) -> list:
        """
        Returns per-repository backup and migration status entries from SQLite,
        merging any cached active repositories from the current project database.
        """
        if not self._cache_db or not hasattr(self._cache_db, "get_migration_status"):
            return []
        try:
            rows = self._cache_db.get_migration_status()
            by_id = {r["repo_id"]: dict(r) for r in (rows or []) if r.get("repo_id")}
            proj = getattr(self, "selectedProject", "") or getattr(devops_helper, "AZURE_PROJECT_ID", "") or ""
            with self._cache_db._connection() as conn:
                disabled_rows = conn.execute(
                    "SELECT id, name FROM repositories WHERE is_disabled = 1"
                ).fetchall()
                disabled_ids = {str(dr["id"]) for dr in disabled_rows if dr["id"]}
                disabled_names = {str(dr["name"] or "").lower() for dr in disabled_rows if dr["name"]}

                for rid in list(by_id.keys()):
                    entry = by_id[rid]
                    rname_lower = str(entry.get("repo_name") or "").lower()
                    if str(rid) in disabled_ids or (rname_lower and rname_lower in disabled_names):
                        by_id.pop(rid, None)

                repo_rows = conn.execute(
                    "SELECT id, name, project_id FROM repositories WHERE is_disabled = 0 ORDER BY name"
                ).fetchall()
                for rr in repo_rows:
                    rid = rr["id"]
                    rname = rr["name"] or ""
                    if "CANCEL" in rname or "DEPRECATE" in rname:
                        by_id.pop(rid, None)
                        continue
                    if rid and rid not in by_id:
                        by_id[rid] = {
                            "repo_id": rid,
                            "repo_name": rname,
                            "project_id": rr["project_id"] or proj,
                            "backup_mode": self.backupMode,
                            "local_mirror_path": "",
                            "local_worktree_path": "",
                            "last_tfs_push_id": None,
                            "last_backup_at": None,
                            "local_status": "PENDING",
                            "submodules_total": 0,
                            "submodules_non_relative": 0,
                            "forgejo_repo_url": "",
                            "last_forgejo_sync_at": None,
                            "forgejo_status": "PENDING",
                            "last_error": "",
                        }
            return sorted(by_id.values(), key=lambda x: (x.get("repo_name") or "").lower())
        except Exception as e:
            logger.error("Failed to read migration status list: %s", e)
            return []

    @Slot(str)
    @Slot()
    def checkSubmodulesAsync(self, branch_name: str = ""):
        """Runs Milestone 1 `.gitmodules` audit across project repositories in a background worker."""
        from azure.migration_service import SubmoduleAuditor
        proj = self.selectedProject or devops_helper.AZURE_PROJECT_ID or ""
        handler = getattr(self, "_info_handler", None) or devops_helper._getHandler()
        db = self._cache_db

        def _task(progress_callback=None, cancel_token=None):
            auditor = SubmoduleAuditor(info_handler=handler, project_id=proj, cache_db=db)
            return auditor.audit_project_submodules(
                branch_name=branch_name.strip() or None,
                progress_callback=progress_callback,
            )

        def _on_done(res):
            if isinstance(res, dict):
                self.submoduleAuditCompleted.emit(res)

        return self._run_worker(_task, "Checking repository .gitmodules URLs...", on_success=_on_done)

    @Slot("QVariantList", str, bool)
    @Slot("QVariantList", str)
    @Slot("QVariantList")
    @Slot()
    def convertSubmodulesToRelativeAsync(self, repo_names=None, branch_name: str = "", dry_run: bool = False):
        """
        Converts hardcoded TFS submodule URLs to relative paths (`../<RepoName>`) for the specified
        repositories (or all repositories needing conversion if `repo_names` is empty) in a background worker.
        """
        from azure.migration_service import SubmoduleAuditor
        proj = self.selectedProject or devops_helper.AZURE_PROJECT_ID or ""
        handler = getattr(self, "_info_handler", None) or devops_helper._getHandler()
        db = self._cache_db
        target_repos = [str(r) for r in (repo_names or []) if r] or None

        def _task(progress_callback=None, cancel_token=None):
            auditor = SubmoduleAuditor(info_handler=handler, project_id=proj, cache_db=db)
            report = auditor.audit_project_submodules(
                branch_name=branch_name.strip() or None,
                progress_callback=progress_callback,
            )
            return auditor.convert_submodules_to_relative_in_tfs(
                audit_report=report,
                repo_names=target_repos,
                branch_name=branch_name.strip() or None,
                dry_run=bool(dry_run),
                auto_confirm=True,
            )

        def _on_done(res):
            if isinstance(res, dict):
                self.submoduleConversionCompleted.emit(res)

        return self._run_worker(_task, "Converting submodule URLs to relative paths...", on_success=_on_done)

    def _resolve_repo_dict_for_backup(self, repo_id_or_name: str, db=None, handler=None, proj: str = "") -> dict:
        """Resolves a repository dictionary by ID or name from SQLite cache or TFS handler."""
        key = str(repo_id_or_name or "").strip()
        if not key:
            return {}
        key_lower = key.lower()
        target_db = db or self._cache_db
        if target_db:
            try:
                with target_db._connection() as conn:
                    rows = conn.execute(
                        "SELECT id, name, default_branch, web_url, last_push_id, is_disabled, raw_json FROM repositories"
                    ).fetchall()
                    for r in rows:
                        if str(r["id"]).lower() == key_lower or str(r["name"] or "").lower() == key_lower:
                            raw_d = {}
                            if r["raw_json"]:
                                try:
                                    raw_d = json.loads(r["raw_json"])
                                except Exception:
                                    raw_d = {}
                            return {
                                "id": r["id"],
                                "name": r["name"],
                                "defaultBranch": r["default_branch"],
                                "webUrl": r["web_url"] or raw_d.get("remoteUrl") or raw_d.get("webUrl") or "",
                                "remoteUrl": raw_d.get("remoteUrl") or r["web_url"] or "",
                                "last_push_id": r["last_push_id"],
                                "isDisabled": bool(r["is_disabled"]),
                            }
            except Exception as e:
                logger.warning("Could not lookup repo '%s' in cache DB: %s", key, e)

        if handler and proj:
            try:
                for r in handler.get_repositories(proj) or []:
                    if str(r.get("id") or "").lower() == key_lower or str(r.get("name") or "").lower() == key_lower:
                        return dict(r)
            except Exception:
                pass
        return {"id": key, "name": key}

    @Slot(str, str, bool)
    @Slot(str, str)
    @Slot(str)
    @Slot()
    def backupRepositoriesAsync(self, target_dir: str = "", mode: str = "", force: bool = False):
        """
        Runs Path 1 local repository backup (`worktree`, `mirror`, or `both`) in a background worker.
        """
        from azure.migration_service import LocalBackupManager
        resolved_dir = (target_dir or "").strip() or self.backupTargetDir
        resolved_mode = (mode or "").strip().lower() or self.backupMode
        proj = self.selectedProject or devops_helper.AZURE_PROJECT_ID or ""
        handler = getattr(self, "_info_handler", None) or devops_helper._getHandler()
        pat = self.tfsToken or devops_helper.AZURE_PERSONAL_ACCESS_TOKEN or ""
        db = self._cache_db
        timeout_min = self.backupGitTimeoutMinutes
        timeout_sec = timeout_min * 60 if timeout_min > 0 else 0

        def _task(progress_callback=None, cancel_token=None):
            mgr = LocalBackupManager(
                target_dir=resolved_dir,
                mode=resolved_mode,
                info_handler=handler,
                project_id=proj,
                pat=pat,
                cache_db=db,
                git_timeout_seconds=timeout_sec,
            )
            return mgr.backup_all_repositories(
                force=bool(force),
                progress_callback=progress_callback,
                cancel_token=cancel_token,
            )

        def _on_done(res):
            if isinstance(res, dict):
                self.repositoryBackupCompleted.emit(res)

        return self._run_worker(_task, f"Backing up repositories ({resolved_mode})...", on_success=_on_done)

    @Slot(str, bool)
    @Slot(str)
    def backupSingleRepositoryAsync(self, repo_id_or_name: str, force: bool = True):
        """
        Runs Path 1 local backup (`worktree`, `mirror`, or `both`) for a single repository
        directly from the Repository Backup & Standby Status list.
        """
        from azure.migration_service import LocalBackupManager
        clean_target = str(repo_id_or_name or "").strip()
        if not clean_target:
            return
        resolved_dir = self.backupTargetDir
        resolved_mode = self.backupMode
        proj = self.selectedProject or devops_helper.AZURE_PROJECT_ID or ""
        handler = getattr(self, "_info_handler", None) or devops_helper._getHandler()
        pat = self.tfsToken or devops_helper.AZURE_PERSONAL_ACCESS_TOKEN or ""
        db = self._cache_db
        timeout_min = self.backupGitTimeoutMinutes
        timeout_sec = timeout_min * 60 if timeout_min > 0 else 0

        def _task(progress_callback=None, cancel_token=None):
            repo_dict = self._resolve_repo_dict_for_backup(clean_target, db=db, handler=handler, proj=proj)
            r_name = repo_dict.get("name") or clean_target
            if hasattr(progress_callback, "report_progress"):
                progress_callback.report_progress(15, f"Backing up {r_name} [{resolved_mode}]...")
            elif callable(progress_callback):
                try:
                    progress_callback(15, f"Backing up {r_name} [{resolved_mode}]...")
                except Exception:
                    pass
            mgr = LocalBackupManager(
                target_dir=resolved_dir,
                mode=resolved_mode,
                info_handler=handler,
                project_id=proj,
                pat=pat,
                cache_db=db,
                git_timeout_seconds=timeout_sec,
            )
            single_res = mgr.backup_single_repository(repo_dict, force=bool(force))
            st = single_res.get("status")
            ok_cnt = 1 if st == "OK" else 0
            warn_cnt = 1 if st == "SUBMODULE_WARN" else 0
            skipped_disabled = st == "SKIPPED_DISABLED"
            fail_cnt = 0 if st in ("OK", "SUBMODULE_WARN", "SKIPPED_DISABLED") else 1
            return {
                "project_id": proj,
                "backup_mode": resolved_mode,
                "target_dir": resolved_dir,
                "single_repo": r_name,
                "total_repositories": 1,
                "ok_count": ok_cnt,
                "submodule_warning_count": warn_cnt,
                "failed_count": fail_cnt,
                "skipped_disabled": skipped_disabled,
                "repositories": [single_res],
            }

        def _on_done(res):
            self.migrationSettingsChanged.emit()
            if isinstance(res, dict):
                self.repositoryBackupCompleted.emit(res)

        return self._run_worker(
            _task,
            f"Syncing repository '{clean_target}' ({resolved_mode})...",
            on_success=_on_done,
        )

    @Slot(bool)
    @Slot()
    def retryFailedBackupsAsync(self, force: bool = True):
        """
        Re-runs Path 1 local backup only for repositories whose status is not 'OK'
        (e.g. 'FAILED', 'SUBMODULE_WARN', or 'PENDING').
        """
        from azure.migration_service import LocalBackupManager
        resolved_dir = self.backupTargetDir
        resolved_mode = self.backupMode
        proj = self.selectedProject or devops_helper.AZURE_PROJECT_ID or ""
        handler = getattr(self, "_info_handler", None) or devops_helper._getHandler()
        pat = self.tfsToken or devops_helper.AZURE_PERSONAL_ACCESS_TOKEN or ""
        db = self._cache_db
        timeout_min = self.backupGitTimeoutMinutes
        timeout_sec = timeout_min * 60 if timeout_min > 0 else 0

        status_entries = self.getMigrationStatusList()
        non_ok_ids = {
            str(e.get("repo_id") or e.get("repo_name"))
            for e in status_entries
            if e.get("local_status") != "OK"
        }

        def _task(progress_callback=None, cancel_token=None):
            target_repos = []
            for rid in sorted(non_ok_ids):
                if not rid:
                    continue
                r_dict = self._resolve_repo_dict_for_backup(rid, db=db, handler=handler, proj=proj)
                if r_dict and not r_dict.get("isDisabled") and not r_dict.get("is_disabled"):
                    target_repos.append(r_dict)
            mgr = LocalBackupManager(
                target_dir=resolved_dir,
                mode=resolved_mode,
                info_handler=handler,
                project_id=proj,
                pat=pat,
                cache_db=db,
                git_timeout_seconds=timeout_sec,
            )
            return mgr.backup_all_repositories(
                repos=target_repos if target_repos else None,
                force=bool(force),
                progress_callback=progress_callback,
                cancel_token=cancel_token,
            )

        def _on_done(res):
            self.migrationSettingsChanged.emit()
            if isinstance(res, dict):
                self.repositoryBackupCompleted.emit(res)

        return self._run_worker(
            _task,
            f"Retrying failed/pending repository backups ({len(non_ok_ids)})...",
            on_success=_on_done,
        )

    @Property(bool, notify=isScanningWorktreesChanged)
    def isScanningWorktrees(self) -> bool:
        """True while the dedicated non-blocking worktree modification scan is running."""
        return bool(getattr(self, "_is_scanning_worktrees", False))

    @Slot(result="QVariantMap")
    def getLastWorktreeScan(self) -> dict:
        """Returns the result dictionary from the most recent worktree modification scan."""
        return dict(getattr(self, "_last_worktree_scan", {}) or {})

    @Slot(str)
    @Slot()
    def scanWorktreeModificationsAsync(self, target_dir: str = ""):
        """
        Scans local backup worktrees for uncommitted modifications or unpushed commits
        on a dedicated worker without being blocked by `self._is_busy`.
        """
        if getattr(self, "_is_scanning_worktrees", False):
            return None

        from azure.migration_service import scan_worktree_modifications

        resolved_dir = (target_dir or "").strip() or self.backupTargetDir
        self._is_scanning_worktrees = True
        self.isScanningWorktreesChanged.emit()

        def _task(worker=None):
            return scan_worktree_modifications(resolved_dir)

        def _on_finished(success, result):
            self._is_scanning_worktrees = False
            self._worktree_scan_worker = None
            if success and isinstance(result, dict):
                self._last_worktree_scan = result
                self.isScanningWorktreesChanged.emit()
                self.worktreeScanCompleted.emit(result)
                total = int(result.get("total_scanned", 0) or 0)
                modified = int(result.get("modified_count", 0) or 0)
                if modified > 0:
                    repo_names = ", ".join(
                        str(r.get("repo_name", ""))
                        for r in (result.get("modified_repositories") or [])
                        if r.get("repo_name")
                    )
                    self.logMessage.emit(
                        f"⚠️ Worktree scan complete ({total} scanned): {modified} modified repository/repositories ({repo_names}) — open in VSCode or Explorer to commit & push."
                    )
                else:
                    self.logMessage.emit(
                        f"✅ Worktree scan complete ({total} scanned): all worktrees are clean."
                    )
            else:
                self.isScanningWorktreesChanged.emit()
                self.logMessage.emit(f"❌ Worktree scan failed: {result}")

        worker = TaskWorker(_task)
        self._worktree_scan_worker = worker
        worker.finished_task.connect(_on_finished)
        worker.start()
        return worker

    @Property(str, notify=migrationSettingsChanged)
    def forgejoUrl(self) -> str:
        """Returns the configured local Forgejo server URL for Path 2 standby."""
        raw = self._get_migration_setting("forgejo_url", "")
        return str(raw or "").strip().rstrip("/")

    @forgejoUrl.setter
    def forgejoUrl(self, value: str):
        clean_url = str(value or "").strip().rstrip("/")
        self._set_migration_setting("forgejo_url", clean_url)
        self.migrationSettingsChanged.emit()

    @Property(str, notify=migrationSettingsChanged)
    def forgejoToken(self) -> str:
        """Returns the configured Forgejo API token for Path 2 standby."""
        raw = self._get_migration_setting("forgejo_token", "")
        return str(raw or "").strip()

    @forgejoToken.setter
    def forgejoToken(self, value: str):
        clean_token = str(value or "").strip()
        self._set_migration_setting("forgejo_token", clean_token)
        self.migrationSettingsChanged.emit()

    @Property(str, notify=migrationSettingsChanged)
    def forgejoOrg(self) -> str:
        """Returns the target Forgejo Organization name (defaults to selected project)."""
        raw = self._get_migration_setting("forgejo_org", "")
        clean = str(raw or "").strip()
        if clean:
            return clean
        return str(self.selectedProject or "").strip()

    @forgejoOrg.setter
    def forgejoOrg(self, value: str):
        clean_org = str(value or "").strip()
        self._set_migration_setting("forgejo_org", clean_org)
        self.migrationSettingsChanged.emit()

    @Property(str, notify=migrationSettingsChanged)
    def forgejoStrategy(self) -> str:
        """Returns the configured Forgejo standby strategy ('push' or 'pull_mirror')."""
        raw = self._get_migration_setting("forgejo_strategy", "push")
        s = str(raw or "push").strip().lower()
        return s if s in ("push", "pull_mirror") else "push"

    @forgejoStrategy.setter
    def forgejoStrategy(self, value: str):
        clean_s = str(value or "push").strip().lower()
        if clean_s not in ("push", "pull_mirror"):
            clean_s = "push"
        self._set_migration_setting("forgejo_strategy", clean_s)
        self.migrationSettingsChanged.emit()

    @Property(bool, notify=migrationSettingsChanged)
    def autoStandbySync(self) -> bool:
        """Returns whether incremental local backup / Forgejo sync runs automatically after scheduled sync."""
        raw = self._get_migration_setting("auto_standby_sync", False)
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)):
            return bool(raw)
        return str(raw or "").strip().lower() in ("true", "1", "yes", "on")

    @autoStandbySync.setter
    def autoStandbySync(self, value: bool):
        self._set_migration_setting("auto_standby_sync", bool(value))
        self.migrationSettingsChanged.emit()

    @Slot(str, str, result="QVariantMap")
    @Slot(str, result="QVariantMap")
    @Slot(result="QVariantMap")
    def testForgejoConnection(self, url: str = "", token: str = "") -> dict:
        """Tests connectivity and authentication against the configured Forgejo instance."""
        from azure.migration_service import ForgejoClient
        target_url = (url or "").strip() or self.forgejoUrl
        target_token = (token or "").strip() or self.forgejoToken
        client = ForgejoClient(url=target_url, token=target_token)
        return client.test_connection()

    @Slot(str, str, str, str, bool)
    @Slot(str, str, str, str)
    @Slot(str, str, str)
    @Slot()
    def syncForgejoAsync(
        self,
        forgejo_url: str = "",
        forgejo_token: str = "",
        forgejo_org: str = "",
        strategy: str = "",
        force: bool = False,
    ):
        """
        Runs Path 2 Forgejo standby repository synchronization in a background worker.
        """
        from azure.migration_service import ForgejoClient, ForgejoStandbySyncManager
        resolved_url = (forgejo_url or "").strip() or self.forgejoUrl
        resolved_token = (forgejo_token or "").strip() or self.forgejoToken
        proj = self.selectedProject or devops_helper.AZURE_PROJECT_ID or ""
        resolved_org = (forgejo_org or "").strip() or self.forgejoOrg or proj or "TFS-Standby"
        resolved_strat = (strategy or "").strip().lower() or self.forgejoStrategy
        backup_dir = self.backupTargetDir
        handler = getattr(self, "_info_handler", None) or devops_helper._getHandler()
        tfs_pat = self.tfsToken or devops_helper.AZURE_PERSONAL_ACCESS_TOKEN or ""
        db = self._cache_db

        timeout_min = self.backupGitTimeoutMinutes
        timeout_sec = timeout_min * 60 if timeout_min > 0 else 0

        def _task(progress_callback=None, cancel_token=None):
            fg_client = ForgejoClient(url=resolved_url, token=resolved_token)
            sync_mgr = ForgejoStandbySyncManager(
                forgejo_client=fg_client,
                org_name=resolved_org,
                strategy=resolved_strat,
                backup_dir=backup_dir,
                info_handler=handler,
                project_id=proj,
                tfs_pat=tfs_pat,
                cache_db=db,
                git_timeout_seconds=timeout_sec,
            )
            return sync_mgr.sync_all_repositories(
                force=bool(force),
                progress_callback=progress_callback,
                cancel_token=cancel_token,
            )

        def _on_done(res):
            if isinstance(res, dict):
                self.forgejoSyncCompleted.emit(res)

        return self._run_worker(_task, f"Syncing repositories to Forgejo ({resolved_org})...", on_success=_on_done)

    @Slot(str, bool)
    @Slot(str)
    def syncSingleRepositoryForgejoAsync(self, repo_id_or_name: str, force: bool = True):
        """
        Synchronizes a single repository to the configured Forgejo instance directly from the Repository Backup list.
        """
        from azure.migration_service import ForgejoClient, ForgejoStandbySyncManager, LocalBackupManager
        clean_target = str(repo_id_or_name or "").strip()
        if not clean_target:
            return
        resolved_url = self.forgejoUrl
        resolved_token = self.forgejoToken
        proj = self.selectedProject or devops_helper.AZURE_PROJECT_ID or ""
        resolved_org = self.forgejoOrg or proj or "TFS-Standby"
        resolved_strat = self.forgejoStrategy
        backup_dir = self.backupTargetDir
        handler = getattr(self, "_info_handler", None) or devops_helper._getHandler()
        tfs_pat = self.tfsToken or devops_helper.AZURE_PERSONAL_ACCESS_TOKEN or ""
        db = self._cache_db
        timeout_min = self.backupGitTimeoutMinutes
        timeout_sec = timeout_min * 60 if timeout_min > 0 else 0

        def _task(progress_callback=None, cancel_token=None):
            repo_dict = self._resolve_repo_dict_for_backup(clean_target, db=db, handler=handler, proj=proj)
            r_name = repo_dict.get("name") or clean_target
            if hasattr(progress_callback, "report_progress"):
                progress_callback.report_progress(20, f"Syncing {r_name} to Forgejo [{resolved_org}]...")
            fg_client = ForgejoClient(url=resolved_url, token=resolved_token)
            fg_client.ensure_org(resolved_org)
            local_backup_mgr = LocalBackupManager(
                target_dir=backup_dir,
                mode="mirror",
                info_handler=handler,
                project_id=proj,
                pat=tfs_pat,
                cache_db=db,
                git_timeout_seconds=timeout_sec,
            ) if backup_dir else None
            sync_mgr = ForgejoStandbySyncManager(
                forgejo_client=fg_client,
                org_name=resolved_org,
                strategy=resolved_strat,
                backup_dir=backup_dir,
                info_handler=handler,
                project_id=proj,
                tfs_pat=tfs_pat,
                cache_db=db,
                git_timeout_seconds=timeout_sec,
            )
            single_res = sync_mgr.sync_single_repository(
                repo_dict,
                local_backup_mgr=local_backup_mgr,
                force=bool(force),
            )
            st = single_res.get("status")
            ok_cnt = 1 if st == "OK" else 0
            skipped_disabled = st == "SKIPPED_DISABLED"
            fail_cnt = 0 if (ok_cnt == 1 or skipped_disabled) else 1
            return {
                "project_id": proj,
                "forgejo_url": resolved_url,
                "org_name": resolved_org,
                "strategy": resolved_strat,
                "single_repo": r_name,
                "total_repositories": 1,
                "ok_count": ok_cnt,
                "failed_count": fail_cnt,
                "skipped_disabled": skipped_disabled,
                "repositories": [single_res],
            }

        def _on_done(res):
            self.migrationSettingsChanged.emit()
            if isinstance(res, dict):
                self.forgejoSyncCompleted.emit(res)

        return self._run_worker(
            _task,
            f"Syncing '{clean_target}' to Forgejo ({resolved_org})...",
            on_success=_on_done,
        )

    @Slot(result=str)
    def browse_backup_dir(self) -> str:
        """Opens a native folder selection dialog to pick the Path 1 local backup directory."""
        try:
            from PySide6.QtWidgets import QFileDialog
            start_dir = self.backupTargetDir
            if not start_dir or not os.path.isdir(start_dir):
                start_dir = os.getcwd()
            chosen = QFileDialog.getExistingDirectory(None, "Select Local Repository Backup Directory", start_dir)
            if chosen:
                norm_chosen = os.path.normpath(chosen)
                self.backupTargetDir = norm_chosen
                return norm_chosen
        except Exception as e:
            logger.warning("Could not open folder dialog for backup directory: %s", e)
        return ""



