# -*- coding: UTF-8 -*-
import urllib.error
import re
import logging
import sys,os
# Add module and parent py directory to sys.path so we can import local modules
py_dir = os.path.dirname(os.path.realpath(__file__))
parent_dir = os.path.dirname(py_dir)
for p in (py_dir, parent_dir):
    if p not in sys.path:
        sys.path.insert(0, p)


from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from utils import UpdateDateString, parse_iso_datetime, timedelta, parse_semver_tuple, generate_weekly_iterations_advance, parse_sprint_week
try:
    from .azure_base_client import AzureBaseClient, AzureServerConnectionError, is_connection_error
except ImportError:
    from azure_base_client import AzureBaseClient, AzureServerConnectionError, is_connection_error

logger = logging.getLogger(__name__)


def _enrich_pr(pr, normalize_pr_status):
    """
    Enriches a raw PR dict with formatted date strings and a human-readable statusStr.
    Modifies the dict in-place.

    Args:
        pr (dict): Pull request dict from the TFS API.
        normalize_pr_status (callable): Function that normalises a raw status string.
    """
    pr["closedDateStr"] = UpdateDateString(pr.get("closedDate"))
    pr["creationDateStr"] = UpdateDateString(pr.get("creationDate"))
    norm_status = normalize_pr_status(pr.get("status"))
    pr["status"] = norm_status
    if norm_status == "active":
        pr["statusStr"] = f"OPN {pr['creationDateStr']}"
    elif norm_status == "completed":
        pr["statusStr"] = f"DON {pr['closedDateStr']}"
    elif norm_status == "abandoned":
        pr["statusStr"] = f"ABANDONED {pr['closedDateStr']}"
    else:
        pr["statusStr"] = f"REJECTED {pr['closedDateStr']}"


class AzureInfoHandler(AzureBaseClient):
    """
    A high-level client helper to query, fetch, and aggregate project and repository data from Azure DevOps (TFS).
    Implements domain-specific workflows on top of AzureBaseClient.
    """

    def __init__(self, url, token):
        """
        Initializes the Azure DevOps info handler.

        Args:
            url (str): The base URL of the TFS/Azure DevOps instance.
            token (str): The personal access token (PAT) for basic authentication.
        """
        super().__init__(url, token)

    def taskTest(self, project_id):
        """
        Queries and prints task definitions for testing connectivity.

        Args:
            project_id (str): The project ID or name.
        """
        # Sample function mirroring JS
        logger.info("Task Samples %s", project_id)
        try:
            # GET _apis/distributedtask/tasks
            tasks = self.get_distributed_task_tasks()
            logger.info("You have %d task definition(s)", len(tasks))
        except Exception as e:
            logger.error("Error in taskTest: %s", e)

    def GetTFSPipelines(self, project_id):
        """
        Queries pipelines for a project.

        Args:
            project_id (str): The project ID or name.

        Returns:
            list: List of pipeline definitions.
        """
        logger.info("Ask for Pipelines %s", project_id)
        try:
            pipes = self.get_pipelines(project_id)
            logger.info("-- You have %d pipeline definition(s)", len(pipes))
            return pipes
        except Exception as e:
            logger.error("Error in GetTFSPipelines: %s", e)
            return []

    def sync_pipelines_and_builds(self, project_id, cache_db=None, progress_callback=None, max_workers=8, top=200):
        """
        Synchronizes all build pipeline definitions and recent build executions (including succeeded,
        partiallySucceeded, failed, canceled, and inProgress builds) into the SQLite cache.
        For failed or unstable builds, also fetches the build timeline to extract failed tasks and error messages.

        Args:
            project_id (str): The project ID or name.
            cache_db (AzureDevOpsCache, optional): Database cache instance.
            progress_callback (callable, optional): Callback for live progress updates.
            max_workers (int, optional): Max parallel workers for timeline queries. Defaults to 8.
            top (int, optional): Max builds to retrieve. Defaults to 200.

        Returns:
            dict: Summary dictionary with 'pipelines', 'builds', and 'failed_builds'.
        """
        def _notify(msg, cur=0, tot=0):
            if callable(progress_callback):
                try:
                    progress_callback(msg, cur, tot)
                except TypeError:
                    try:
                        progress_callback(msg)
                    except Exception:
                        pass

        _notify(f"Discovering build pipeline definitions for '{project_id}'...", 0, 100)
        pipes = self.GetTFSPipelines(project_id)
        if cache_db and pipes:
            try:
                cache_db.save_pipelines(project_id, pipes)
            except Exception as e:
                logger.warning("Could not save pipeline definitions to cache: %s", e)

        _notify(f"Fetching recent build runs for '{project_id}'...", 20, 100)
        try:
            builds = self.get_project_builds(
                project_id,
                top=top,
                status_filter="all",
                result_filter="all"
            )
        except Exception as e:
            if is_connection_error(e):
                raise AzureServerConnectionError(f"Lost connection to repository server during build sync: {e}", original_error=e) from e
            logger.error("Error fetching project builds for %s: %s", project_id, e)
            builds = []

        if not isinstance(builds, list):
            builds = []

        # Normalize pipeline names and identify failed/unstable builds needing timeline inspection
        problem_builds = []
        for b in builds:
            if not isinstance(b, dict):
                continue
            definition = b.get("definition") or b.get("pipeline") or {}
            if isinstance(definition, dict):
                p_name = definition.get("name") or (definition.get("path") or "").strip("\\/ ") or ""
                if p_name:
                    b["pipeline_name"] = p_name
                    b["definitionName"] = p_name
            res_str = str(b.get("result") or "").lower()
            if res_str in ("failed", "partiallysucceeded") and not b.get("failed_tasks"):
                problem_builds.append(b)

        # Fetch build timelines for up to 30 recent problem builds to identify failing steps/tasks
        target_problem_builds = problem_builds[:30]
        if target_problem_builds:
            def _enrich_timeline(b_item):
                b_id = b_item.get("id")
                if not b_id:
                    return
                records = self.get_build_timeline(project_id, b_id)
                if not records:
                    return
                failed_tasks = []
                timeline_issues = []
                for rec in records:
                    if not isinstance(rec, dict):
                        continue
                    r_res = str(rec.get("result") or "").lower()
                    r_type = str(rec.get("type") or "")
                    r_name = str(rec.get("name") or "").strip()
                    if r_res in ("failed", "partiallysucceeded") and r_name and r_type.lower() in ("task", "job", "stage", "phase", ""):
                        err_msg = ""
                        issues = rec.get("issues") or []
                        if isinstance(issues, list):
                            for iss in issues:
                                if isinstance(iss, dict) and iss.get("message"):
                                    msg_txt = str(iss.get("message")).strip()
                                    if msg_txt and msg_txt not in timeline_issues:
                                        timeline_issues.append(msg_txt)
                                    if not err_msg:
                                        err_msg = msg_txt
                        if not err_msg and rec.get("errorCount"):
                            err_msg = f"{rec.get('errorCount')} error(s)"
                        failed_tasks.append({
                            "name": r_name,
                            "type": r_type or "Task",
                            "result": rec.get("result") or "failed",
                            "message": err_msg
                        })
                if failed_tasks:
                    b_item["failed_tasks"] = failed_tasks
                if timeline_issues:
                    b_item["timeline_issues"] = timeline_issues[:10]

            workers = min(max_workers, max(1, len(target_problem_builds)))
            with ThreadPoolExecutor(max_workers=workers) as executor:
                list(executor.map(_enrich_timeline, target_problem_builds))

        if cache_db and builds:
            try:
                cache_db.save_builds(project_id, builds)
            except Exception as e:
                logger.warning("Could not save builds to cache: %s", e)

        _notify(f"Synced {len(pipes)} pipeline(s) and {len(builds)} build run(s).", 100, 100)
        return {
            "pipelines": pipes,
            "builds": builds,
            "failed_builds": len(problem_builds)
        }

    def GetTFSWorkItems(self, task_id_list, cache_db=None, max_workers=10):
        """
        Retrieves work item details for a list of work item IDs.

        Args:
            task_id_list (list): List of work item IDs.
            cache_db (AzureDevOpsCache, optional): If provided, caches fetched work items or marks missing ones as deleted.
            max_workers (int, optional): Max parallel workers for fallback single item requests. Defaults to 10.

        Returns:
            list: List of work item details dictionaries.
        """
        work_item_list = []
        clean_ids = []
        for tid in task_id_list:
            try:
                clean_ids.append(int(str(tid).lstrip("#")))
            except (ValueError, TypeError):
                continue

        try:
            batch_items = self.get_work_items_batch(clean_ids)
            found_ids = set()
            for wi in batch_items:
                if wi and isinstance(wi, dict) and "id" in wi:
                    work_item_list.append(wi)
                    found_ids.add(wi["id"])
                    if cache_db:
                        fields = wi.get("fields", {})
                        assigned = fields.get("System.AssignedTo", {})
                        assigned_name = assigned.get("displayName", "") if isinstance(assigned, dict) else str(assigned or "")
                        cache_db.save_work_item(
                            wi["id"],
                            fields.get("System.Title"),
                            fields.get("System.WorkItemType"),
                            fields.get("System.State"),
                            assigned_name,
                            fields.get("System.ChangedDate"),
                            wi,
                            deleted=0
                        )
            if cache_db:
                for tid in clean_ids:
                    if tid not in found_ids:
                        logger.warning(" - GetTFSWorkItems: #%s not found in API batch", tid)
                        cache_db.mark_work_item_deleted(tid)
            return work_item_list
        except Exception as batch_err:
            logger.warning(" - GetTFSWorkItems: batch request failed (%s), falling back to individual requests in parallel", batch_err)

        # Fallback to parallel single item requests
        from concurrent.futures import ThreadPoolExecutor

        def _fetch_single_item(task_id):
            try:
                wi = self.get_work_item(task_id)
                if wi and isinstance(wi, dict) and "id" in wi:
                    return task_id, wi, None
                else:
                    logger.warning(" - GetTFSWorkItems: #%s err no such task id", task_id)
                    return task_id, None, None
            except urllib.error.HTTPError as e:
                if e.code in (404, 410):
                    logger.warning(" - GetTFSWorkItems: #%s not found (HTTP %s)", task_id, e.code)
                    return task_id, None, None
                else:
                    logger.error(" - GetTFSWorkItems: #%s err %s", task_id, e)
                    return task_id, None, e
            except Exception as e:
                err_str = str(e).lower()
                if "404" in err_str or "not found" in err_str or "does not exist" in err_str:
                    logger.warning(" - GetTFSWorkItems: #%s not found (%s)", task_id, e)
                    return task_id, None, None
                else:
                    logger.error(" - GetTFSWorkItems: #%s err %s", task_id, e)
                    return task_id, None, e

        with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(task_id_list)))) as executor:
            single_results = list(executor.map(_fetch_single_item, task_id_list))

        for task_id, wi, err in single_results:
            if wi:
                work_item_list.append(wi)
                if cache_db:
                    fields = wi.get("fields", {})
                    assigned = fields.get("System.AssignedTo", {})
                    assigned_name = assigned.get("displayName", "") if isinstance(assigned, dict) else str(assigned or "")
                    cache_db.save_work_item(
                        wi["id"],
                        fields.get("System.Title"),
                        fields.get("System.WorkItemType"),
                        fields.get("System.State"),
                        assigned_name,
                        fields.get("System.ChangedDate"),
                        wi,
                        deleted=0
                    )
            elif not err and cache_db:
                cache_db.mark_work_item_deleted(task_id)

        return work_item_list

    def sync_work_items(self, cache_db, project_id=None, chunk_size=200, progress_callback=None, force_full_sync=False, max_workers=8):
        """
        Synchronizes all work items in the SQLite database cache with the TFS API.
        Optimized with high-performance incremental timestamp-based sync and parallel batch requests:
        1. Queries all remote work item IDs using a fast flat WIQL query.
        2. Reconciles deletions immediately: cached items no longer on server are marked deleted=1.
        3. Checks latest System.ChangedDate timestamp in cache. If available and force_full_sync=False,
           executes a WIQL filter [System.ChangedDate] >= watermark to retrieve only new/modified items.
        4. Downloads full details only for new and modified work items using parallel batch requests.
        5. Recursively resolves missing parent/ancestor work items for complete hierarchy.
        6. Pre-fills major milestones.

        Args:
            cache_db (AzureDevOpsCache): Database cache instance.
            project_id (str, optional): Project ID or name. Defaults to None.
            chunk_size (int, optional): Max IDs per batch request (TFS limit is 200). Defaults to 200.
            progress_callback (callable, optional): Callback function(msg: str, current: int, total: int) for live progress updates.
            force_full_sync (bool, optional): If True, re-downloads all work items regardless of timestamp. Defaults to False.
            max_workers (int, optional): Max parallel workers for batch downloading. Defaults to 8.

        Returns:
            dict: Summary of synced, deleted, unchanged, and error counts.
        """
        def _notify(msg, current=0, total=0):
            logger.info(msg)
            if callable(progress_callback):
                try:
                    progress_callback(msg, current, total)
                except TypeError:
                    progress_callback(msg)
                except Exception as ex:
                    logger.debug("Progress callback exception: %s", ex)

        summary = {"synced": 0, "deleted": 0, "unchanged": 0, "errors": 0}
        target_proj = project_id or getattr(self, "project_id", "") or "default"
        _notify(f"Executing WIQL query to discover work items for project '{target_proj}'...", 0, 0)

        # 1. Discover all remote work items in the project
        try:
            remote_all_ids_list = self.query_work_item_ids_wiql(project_id)
            remote_all_ids = set(remote_all_ids_list)
            _notify(f"WIQL discovery successful: found {len(remote_all_ids)} work item(s) for project '{target_proj}'", 0, len(remote_all_ids))
        except Exception as wiql_err:
            if is_connection_error(wiql_err):
                logger.error("Lost connection to repository server during work items discovery: %s", wiql_err)
                raise AzureServerConnectionError(f"Lost connection to repository server during work items discovery: {wiql_err}", original_error=wiql_err) from wiql_err
            logger.warning("WIQL query failed (%s), falling back to cached DB IDs", wiql_err)
            _notify(f"⚠️ WIQL query failed: {wiql_err}. Falling back to cached DB IDs.", 0, 0)
            remote_all_ids_list = cache_db.get_all_work_item_ids(include_deleted=True)
            remote_all_ids = set(remote_all_ids_list)

        # 2. Check cached DB IDs
        active_db_ids = set(cache_db.get_all_work_item_ids(include_deleted=False))

        # 3. Mark deleted items (items in active cache that no longer exist on remote)
        missing_on_remote = active_db_ids - remote_all_ids
        for did in missing_on_remote:
            cache_db.mark_work_item_deleted(did)
            summary["deleted"] += 1
            if did in active_db_ids:
                active_db_ids.remove(did)

        # 4. Determine items that need fetching (incremental vs full)
        new_or_restored_ids = remote_all_ids - active_db_ids
        max_changed_date = None if force_full_sync else (
            cache_db.get_max_work_item_changed_date() if hasattr(cache_db, "get_max_work_item_changed_date") else None
        )

        items_to_fetch = set()

        if max_changed_date and not force_full_sync and active_db_ids:
            # Incremental sync: compute watermark with a 5-minute safety buffer
            watermark_str = max_changed_date
            dt_obj = parse_iso_datetime(max_changed_date)
            if dt_obj:
                safe_dt = dt_obj - timedelta(minutes=5)
                watermark_str = safe_dt.strftime("%Y-%m-%d %H:%M:%S")

            try:
                modified_ids_list = self.query_work_item_ids_wiql(project_id, changed_since=watermark_str)
                modified_ids = set(modified_ids_list) & remote_all_ids
                items_to_fetch = (new_or_restored_ids | modified_ids) & remote_all_ids
                unchanged_count = len(remote_all_ids) - len(items_to_fetch)
                summary["unchanged"] = max(0, unchanged_count)
                _notify(
                    f"Incremental WIQL sync: found {len(items_to_fetch)} modified/new item(s) since {watermark_str} "
                    f"({len(remote_all_ids)} total in project, {summary['unchanged']} up-to-date, {summary['deleted']} deleted)",
                    0, len(items_to_fetch)
                )
            except Exception as inc_err:
                if is_connection_error(inc_err):
                    logger.error("Lost connection to repository server during incremental work items query: %s", inc_err)
                    raise AzureServerConnectionError(f"Lost connection to repository server: {inc_err}", original_error=inc_err) from inc_err
                logger.warning("Incremental WIQL query failed (%s), falling back to full sync", inc_err)
                _notify(f"⚠️ Incremental WIQL query failed: {inc_err}. Falling back to full sync.", 0, 0)
                items_to_fetch = remote_all_ids
        else:
            # Full sync or first sync
            items_to_fetch = remote_all_ids
            _notify(
                f"Full sync: discovered {len(remote_all_ids)} total work items for project '{target_proj}'",
                0, len(remote_all_ids)
            )

        clean_ids = []
        for tid in sorted(items_to_fetch):
            try:
                clean_ids.append(int(str(tid).lstrip("#")))
            except (ValueError, TypeError):
                continue

        if not clean_ids:
            _notify("All work items are up-to-date. No modifications detected.", 0, 0)
            # Auto-discover and pre-fill major milestones
            try:
                if hasattr(cache_db, "discover_and_prefill_milestones_from_work_items"):
                    cache_db.discover_and_prefill_milestones_from_work_items()
            except Exception:
                pass
            return summary

        total_items = len(clean_ids)
        chunks = [clean_ids[i:i + chunk_size] for i in range(0, total_items, chunk_size)]
        total_batches = len(chunks)
        _notify(f"Downloading {total_items} work items in {total_batches} batch(es) of up to {chunk_size} items (parallel)...", 0, total_items)

        found_ids = set()
        all_parent_ids = set()

        def _extract_parent_id(wi_data):
            if not wi_data or not isinstance(wi_data, dict):
                return None
            f_map = wi_data.get("fields", {})
            p_val = f_map.get("System.Parent")
            if p_val is not None:
                try:
                    return int(str(p_val).lstrip("#"))
                except (ValueError, TypeError):
                    pass
            for rel in wi_data.get("relations") or []:
                rel_name = rel.get("rel") or ""
                if "Hierarchy-Reverse" in rel_name or rel_name == "Parent" or (rel.get("attributes") or {}).get("name") == "Parent":
                    url = rel.get("url", "")
                    if url:
                        try:
                            return int(url.rstrip("/").split("/")[-1])
                        except (ValueError, TypeError):
                            pass
            return None

        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _fetch_batch_chunk(batch_idx, chunk):
            try:
                batch_items = self.get_work_items_batch(chunk, expand="all", chunk_size=chunk_size)
                return batch_idx, chunk, batch_items, None
            except Exception as e:
                return batch_idx, chunk, None, e

        processed_items_count = 0

        with ThreadPoolExecutor(max_workers=min(max_workers, max(1, total_batches))) as executor:
            futures = [executor.submit(_fetch_batch_chunk, b_idx + 1, ch) for b_idx, ch in enumerate(chunks)]
            for fut in as_completed(futures):
                batch_num, chunk, batch_items, batch_err = fut.result()
                processed_items_count += len(chunk)
                pct = round((processed_items_count / total_items) * 100) if total_items > 0 else 0
                _notify(
                    f"Syncing work items batch [{batch_num}/{total_batches}] ({processed_items_count}/{total_items}, {pct}%)...",
                    processed_items_count, total_items
                )

                if batch_items is not None:
                    batch_found_ids = set()
                    for wi in batch_items:
                        if wi and isinstance(wi, dict) and "id" in wi:
                            wi_id = wi["id"]
                            found_ids.add(wi_id)
                            batch_found_ids.add(wi_id)
                            fields = wi.get("fields", {})
                            assigned = fields.get("System.AssignedTo", {})
                            assigned_name = assigned.get("displayName", "") if isinstance(assigned, dict) else str(assigned or "")
                            cache_db.save_work_item(
                                wi_id,
                                fields.get("System.Title"),
                                fields.get("System.WorkItemType"),
                                fields.get("System.State"),
                                assigned_name,
                                fields.get("System.ChangedDate"),
                                wi,
                                deleted=0
                            )
                            summary["synced"] += 1
                            pid = _extract_parent_id(wi)
                            if pid:
                                all_parent_ids.add(pid)

                    for tid in chunk:
                        if tid not in batch_found_ids:
                            logger.warning(" - sync_work_items: #%s not returned by API batch. Marking as deleted.", tid)
                            cache_db.mark_work_item_deleted(tid)
                            summary["deleted"] += 1

                else:
                    if is_connection_error(batch_err):
                        logger.error("Lost connection to repository server during work items batch download: %s", batch_err)
                        executor.shutdown(wait=False, cancel_futures=True)
                        raise AzureServerConnectionError(f"Lost connection to repository server: {batch_err}", original_error=batch_err) from batch_err

                    _notify(f"Batch #{batch_num} failed ({batch_err}), falling back to parallel individual requests...", processed_items_count, total_items)

                    def _fetch_single_fallback(task_id):
                        try:
                            wi = self.get_work_item(task_id)
                            return task_id, wi, None
                        except urllib.error.HTTPError as e:
                            return task_id, None, e
                        except Exception as e:
                            return task_id, None, e

                    with ThreadPoolExecutor(max_workers=min(10, len(chunk))) as single_exec:
                        single_results = list(single_exec.map(_fetch_single_fallback, chunk))

                    for task_id, wi, single_err in single_results:
                        if wi and isinstance(wi, dict) and "id" in wi:
                            found_ids.add(wi["id"])
                            fields = wi.get("fields", {})
                            assigned = fields.get("System.AssignedTo", {})
                            assigned_name = assigned.get("displayName", "") if isinstance(assigned, dict) else str(assigned or "")
                            cache_db.save_work_item(
                                wi["id"],
                                fields.get("System.Title"),
                                fields.get("System.WorkItemType"),
                                fields.get("System.State"),
                                assigned_name,
                                fields.get("System.ChangedDate"),
                                wi,
                                deleted=0
                            )
                            summary["synced"] += 1
                            pid = _extract_parent_id(wi)
                            if pid:
                                all_parent_ids.add(pid)
                        else:
                            if single_err and is_connection_error(single_err):
                                logger.error("Lost connection to repository server fetching #%s: %s", task_id, single_err)
                                raise AzureServerConnectionError(f"Lost connection to repository server: {single_err}", original_error=single_err) from single_err

                            err_str = str(single_err or "").lower()
                            if (isinstance(single_err, urllib.error.HTTPError) and single_err.code in (404, 410)) or (
                                "404" in err_str or "not found" in err_str or "does not exist" in err_str
                            ) or not single_err:
                                logger.warning(" - sync_work_items: #%s not found (%s). Marking as deleted.", task_id, single_err)
                                cache_db.mark_work_item_deleted(task_id)
                                summary["deleted"] += 1
                            else:
                                logger.error(" - sync_work_items: #%s error %s", task_id, single_err)
                                summary["errors"] += 1

        # Recursively retrieve missing parent / ancestor work items so full hierarchy is stored in database
        active_db_ids = set(cache_db.get_all_work_item_ids(include_deleted=False)) if hasattr(cache_db, "get_all_work_item_ids") else set()
        missing_parents = (all_parent_ids - found_ids) - active_db_ids
        depth = 0
        while missing_parents and depth < 5:
            depth += 1
            missing_parents_list = list(missing_parents)
            parent_chunks = [missing_parents_list[p:p + chunk_size] for p in range(0, len(missing_parents_list), chunk_size)]
            next_level_parents = set()
            _notify(f"Resolving work item hierarchy (Level {depth}): fetching {len(missing_parents_list)} parent containers in parallel...", total_items, total_items)
            try:
                with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(parent_chunks)))) as p_exec:
                    p_results = list(p_exec.map(lambda ch: self.get_work_items_batch(ch, expand="all", chunk_size=chunk_size), parent_chunks))

                for p_items in p_results:
                    for p_wi in (p_items or []):
                        if p_wi and isinstance(p_wi, dict) and "id" in p_wi:
                            p_id = p_wi["id"]
                            found_ids.add(p_id)
                            active_db_ids.add(p_id)
                            p_fields = p_wi.get("fields", {})
                            p_assigned = p_fields.get("System.AssignedTo", {})
                            p_assigned_name = p_assigned.get("displayName", "") if isinstance(p_assigned, dict) else str(p_assigned or "")
                            cache_db.save_work_item(
                                p_id,
                                p_fields.get("System.Title"),
                                p_fields.get("System.WorkItemType"),
                                p_fields.get("System.State"),
                                p_assigned_name,
                                p_fields.get("System.ChangedDate"),
                                p_wi,
                                deleted=0
                            )
                            summary["synced"] += 1
                            grandparent_id = _extract_parent_id(p_wi)
                            if grandparent_id:
                                next_level_parents.add(grandparent_id)
            except Exception as p_err:
                if is_connection_error(p_err):
                    logger.error("Lost connection to repository server while fetching parent work items: %s", p_err)
                    raise AzureServerConnectionError(f"Lost connection to repository server: {p_err}", original_error=p_err) from p_err
                logger.warning(" - sync_work_items: error fetching missing parent items: %s", p_err)
                break
            missing_parents = (next_level_parents - found_ids) - active_db_ids

        # Auto-discover and pre-fill major milestones from work item tags
        try:
            if hasattr(cache_db, "discover_and_prefill_milestones_from_work_items"):
                cache_db.discover_and_prefill_milestones_from_work_items()
        except Exception as ms_err:
            logger.debug("Could not prefill milestones from work item tags: %s", ms_err)

        # Auto-discover and cache Area Path settings for the project
        try:
            area_settings = self.get_project_area_path_settings(project_id=target_proj)
            if area_settings and hasattr(cache_db, "set_area_path_settings"):
                existing_rules = cache_db.get_config("area_path_rules")
                if not existing_rules or force_full_sync:
                    cache_db.set_area_path_settings(
                        enabled=True,
                        default_area=area_settings.get("default_area"),
                        rules=area_settings.get("rules"),
                        all_areas=area_settings.get("all_areas")
                    )
                else:
                    cache_db.set_area_path_settings(
                        all_areas=area_settings.get("all_areas")
                    )
        except Exception as a_err:
            logger.debug("Could not auto-discover area path settings during sync: %s", a_err)

        unchanged_str = f", {summary.get('unchanged', 0)} already up-to-date" if summary.get("unchanged") else ""
        _notify(
            f"Work items sync completed: {summary.get('synced', 0)} synced, {summary.get('deleted', 0)} marked deleted{unchanged_str}, {summary.get('errors', 0)} errors",
            total_items, total_items
        )

        return summary

    def GetRecentActivityData(self, project_id=None):
        """
        Retrieves and groups recent work item activities by their state.

        Args:
            project_id (str, optional): Filter by project ID. Defaults to None.

        Returns:
            dict: Dictionary grouping recent activities by state (e.g. {'Done': [...]}).
        """
        try:
            recent_activities = self.get_recent_work_items()
            activity_obj = {}
            for activity in recent_activities:
                activity["activityDate"] = UpdateDateString(activity.get("activityDate"))
                activity["changedDate"] = UpdateDateString(activity.get("changedDate"))
                if project_id and project_id != activity.get("teamProject"):
                    continue
                state = activity.get("state")
                if not state:
                    continue
                if state not in activity_obj:
                    activity_obj[state] = []
                activity_obj[state].append(activity)
            return activity_obj
        except Exception as e:
            logger.error("Error in GetRecentActivityData: %s", e)
            return {}

    def GetTFSPullRequest(self, pr_list):
        """
        Retrieves pull request details for a list of pull request IDs in parallel.

        Args:
            pr_list (list): List of pull request IDs.

        Returns:
            list: List of pull request detail dictionaries.
        """
        if not pr_list:
            return []
        prs = []
        max_workers = min(10, len(pr_list))
        if max_workers <= 1:
            for pr_id in pr_list:
                try:
                    pr = self.get_pull_request(pr_id)
                    if pr:
                        prs.append(pr)
                    else:
                        logger.warning(" - GetTFSPullRequest: !%s err no such PR id", pr_id)
                except Exception as e:
                    logger.error(" - GetTFSPullRequest: !%s err %s", pr_id, e)
            return prs

        def _fetch_one(pr_id):
            try:
                pr = self.get_pull_request(pr_id)
                if not pr:
                    logger.warning(" - GetTFSPullRequest: !%s err no such PR id", pr_id)
                return pr
            except Exception as e:
                logger.error(" - GetTFSPullRequest: !%s err %s", pr_id, e)
                return None

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            for pr in executor.map(_fetch_one, pr_list):
                if pr:
                    prs.append(pr)
        return prs

    def ParseSubmodules(self, repo, project_id, branch_name=None, fetch_item_info=True):
        """
        Parses the `.gitmodules` file in a repository to find submodule mappings and queries their metadata.

        Args:
            repo (dict): Repository info dictionary (containing 'id' and 'name').
            project_id (str): The project ID or name.
            branch_name (str, optional): Specific branch name to read `.gitmodules` from.
            fetch_item_info (bool, optional): Whether to query per-submodule item metadata. Defaults to True.

        Returns:
            list: List of parsed submodules with name, path, url, and metadata info.
        """
        submodules = []
        params = {"$format": "text"}
        if branch_name:
            clean_branch = str(branch_name).replace("refs/heads/", "").strip()
            if clean_branch:
                params["versionDescriptor.version"] = clean_branch
                params["versionDescriptor.versionType"] = "branch"
        try:
            # GET {projectID}/_apis/git/repositories/{repositoryId}/items?path={path}&$format=text&api-version=6.0
            try:
                content = self.get_repository_items(
                    project_id, repo['id'], ".gitmodules", params=params, raw_text=True, suppress_error_log=True
                )
            except TypeError:
                content = self.get_repository_items(
                    project_id, repo['id'], ".gitmodules", params=params, raw_text=True
                )
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return submodules
            raise e
        except Exception:
            return submodules

        if content and isinstance(content, str):
            submodule = {"name": "", "path": "", "url": ""}
            for raw_line in content.splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or line.startswith(";"):
                    continue
                sec_match = re.match(r'^\[submodule\s+"([^"]+)"\]', line, re.IGNORECASE)
                if sec_match:
                    if submodule.get("url", "") != "":
                        path = submodule.get("path", "").strip().strip("/")
                        if fetch_item_info and path:
                            try:
                                info = self.get_repository_items(project_id, repo['id'], path)
                                submodule["info"] = info
                            except Exception as e:
                                logger.error("Error getting submodule info for %s: %s", path, e)
                                submodule["info"] = {"commitId": ""}
                        else:
                            submodule.setdefault("info", {"commitId": ""})
                        submodule["path"] = path
                        if not submodule.get("name"):
                            submodule["name"] = path
                        submodules.append(submodule)
                    submodule = {"name": sec_match.group(1).strip(), "path": "", "url": ""}
                    continue

                kv = line.split("=", 1)
                if len(kv) < 2:
                    if submodule.get("url", "") != "":
                        path = submodule.get("path", "").strip().strip("/")
                        if fetch_item_info and path:
                            try:
                                info = self.get_repository_items(project_id, repo['id'], path)
                                submodule["info"] = info
                            except Exception as e:
                                logger.error("Error getting submodule info for %s: %s", path, e)
                                submodule["info"] = {"commitId": ""}
                        else:
                            submodule.setdefault("info", {"commitId": ""})
                        submodule["path"] = path
                        if not submodule.get("name"):
                            submodule["name"] = path
                        submodules.append(submodule)
                    submodule = {"name": "", "path": "", "url": ""}
                    continue
                key = kv[0].strip()
                val = kv[1].strip()
                submodule[key] = val

            if submodule.get("url", "") != "":
                path = submodule.get("path", "").strip().strip("/")
                if fetch_item_info and path:
                    try:
                        info = self.get_repository_items(project_id, repo['id'], path)
                        submodule["info"] = info
                    except Exception as e:
                        logger.error("Error getting submodule info for %s: %s", path, e)
                        submodule["info"] = {"commitId": ""}
                else:
                    submodule.setdefault("info", {"commitId": ""})
                submodule["path"] = path
                if not submodule.get("name"):
                    submodule["name"] = path
                submodules.append(submodule)

        return submodules

    def _should_skip_repo(self, repo, filter_repos):
        """Checks if the repository should be ignored or skipped."""
        is_disabled = repo.get("isDisabled", False)
        if is_disabled:
            return True
        repo_name = repo.get("name", "")
        if filter_repos and repo_name in filter_repos:
            logger.info("-- Repo: %s ignored by environment", repo_name)
            return True
        if repo_name and ("CANCEL" in repo_name or "DEPRECATE" in repo_name):
            return True
        return False

    def _get_cached_repo_if_up_to_date(self, project_id, repo, cache_db):
        """
        Checks if cached repository details are up to date via latest push ID comparison.
        Always synchronizes and updates PR states first before retrieving and returning the cached repo.
        """
        if cache_db is None:
            return None, None
        repo_id = repo["id"]
        repo_name = repo.get("name", "")
        try:
            pushes = self.get_pushes(project_id, repo_id)
            if pushes:
                remote_push_id = pushes[0].get("pushId")
                cached_push_id = cache_db.get_last_push_id(repo_id)
                if remote_push_id is not None and remote_push_id == cached_push_id:
                    # Check and synchronize PR states (open PR updates, new PRs) before loading cached state
                    self._refresh_active_prs(project_id, repo_id, repo_name, cache_db)
                    cached_repo = cache_db.get_cached_repository(repo_id, repo_name)
                    if cached_repo:
                        logger.info("  -- Repo %s is up to date (Push ID: %s). Skipping remote query.", repo_name, remote_push_id)
                        return cached_repo, remote_push_id
                return None, remote_push_id
        except Exception as e:
            logger.warning("  -- Failed to check push ID for %s: %s", repo_name, e)
        return None, None

    def _fetch_new_prs_incremental(self, project_id, repo, cache_db, cancel_token=None, top=100):
        """
        Incrementally discovers new or updated PRs for a repository from TFS by querying active,
        recently completed, and remaining PRs, and upserting them to the SQLite database cache.

        Args:
            project_id (str): The project ID or name.
            repo (dict): Repository metadata dictionary (must contain 'id').
            cache_db: The database cache instance.
            cancel_token (callable/object, optional): Cancellation check.
            top (int, optional): Page size. Defaults to 100.

        Returns:
            int: Number of new or updated PRs saved to the database cache.
        """
        from utils import normalize_pr_status
        repo_id = repo["id"]
        repo_name = repo.get("name", "")
        known_ids = set()
        if cache_db:
            try:
                known_ids = set(cache_db.get_pr_ids_for_repo(repo_id))
            except Exception:
                known_ids = set()

        new_count = 0

        def _is_cancelled():
            if not cancel_token:
                return False
            if callable(cancel_token):
                return cancel_token()
            return getattr(cancel_token, "is_cancelled", lambda: False)()

        # 1. Fetch all ACTIVE PRs (ensures newly opened PRs and open PR state changes are captured)
        skip = 0
        while not _is_cancelled():
            try:
                page = self.get_pull_requests(project_id, repo_id, status="active", top=top, skip=skip)
            except Exception as e:
                logger.debug("Error querying active PRs for repo %s (skip=%s): %s", repo_name, skip, e)
                break

            if not page:
                break

            for pr in page:
                pr_id = int(pr.get("pullRequestId") or pr.get("id") or 0)
                if not pr.get("repository"):
                    pr["repository"] = repo
                _enrich_pr(pr, normalize_pr_status)
                if pr_id not in known_ids:
                    known_ids.add(pr_id)
                    new_count += 1
                if cache_db:
                    cache_db.save_single_pull_request(pr)

            if len(page) < top:
                break
            skip += len(page)
            if skip >= 1000:
                break

        # 2. Fetch COMPLETED PRs ordered by completion date desc (ensures PRs merged recently are captured)
        skip = 0
        consecutive_known_completed_pages = 0
        while not _is_cancelled():
            try:
                page = self.get_pull_requests(project_id, repo_id, status="completed", top=top, skip=skip)
            except Exception as e:
                logger.debug("Error querying completed PRs for repo %s (skip=%s): %s", repo_name, skip, e)
                break

            if not page:
                break

            page_new_or_updated = 0
            for pr in page:
                pr_id = int(pr.get("pullRequestId") or pr.get("id") or 0)
                if not pr.get("repository"):
                    pr["repository"] = repo
                _enrich_pr(pr, normalize_pr_status)

                is_new = pr_id not in known_ids
                if is_new:
                    known_ids.add(pr_id)
                    new_count += 1
                    page_new_or_updated += 1
                if cache_db:
                    cache_db.save_single_pull_request(pr)

            if len(page) < top:
                break

            if page_new_or_updated == 0:
                consecutive_known_completed_pages += 1
                if consecutive_known_completed_pages >= 2:
                    break
            else:
                consecutive_known_completed_pages = 0

            skip += len(page)
            if skip >= 2000:
                break

        # 3. Fallback scan for any status="all" PRs if repository was empty or for initial sync
        if len(known_ids) == 0:
            skip = 0
            while not _is_cancelled():
                try:
                    page = self.get_pull_requests(project_id, repo_id, status="all", top=top, skip=skip)
                except Exception as e:
                    logger.debug("Error querying all PRs for repo %s (skip=%s): %s", repo_name, skip, e)
                    break

                if not page:
                    break

                for pr in page:
                    pr_id = int(pr.get("pullRequestId") or pr.get("id") or 0)
                    if not pr.get("repository"):
                        pr["repository"] = repo
                    _enrich_pr(pr, normalize_pr_status)
                    if pr_id not in known_ids:
                        known_ids.add(pr_id)
                        new_count += 1
                    if cache_db:
                        cache_db.save_single_pull_request(pr)

                if len(page) < top:
                    break
                skip += len(page)
                if skip >= 2000:
                    break

        return new_count

    def _safe_get_pr(self, pr_id, project_id=None, repo_id=None):
        """
        Safely invokes get_pull_request with repo-level args and falls back to single-arg call for mock compatibility.
        """
        if project_id and repo_id:
            try:
                return self.get_pull_request(pr_id, project_id=project_id, repo_id=repo_id)
            except TypeError:
                pass
        return self.get_pull_request(pr_id)

    def _refresh_active_prs(self, project_id, repo_id, repo_name, cache_db):
        """
        Re-syncs pull requests for a repository from TFS into the cache DB:
        1. Refreshes all PRs currently stored as active in SQLite in parallel (detects completion/abandonment).
        2. Incrementally searches for any newly created PRs until hitting latest known PR ID.

        Args:
            project_id (str): The project ID or name.
            repo_id (str): The repository ID.
            repo_name (str): The repository name (for logging).
            cache_db: The database cache instance.

        Returns:
            bool: True if any PR was added or updated in the cache.
        """
        from utils import normalize_pr_status
        has_changes = False
        try:
            # 1. Re-fetch every PR currently stored as active in the DB in parallel to capture closures & changes.
            active_db_prs = cache_db.get_active_pull_requests(repo_id) if cache_db else []
            if active_db_prs:
                def _refresh_pr(db_pr):
                    pr_id_str = str(db_pr.get("id"))
                    try:
                        updated_pr = self._safe_get_pr(pr_id_str, project_id=project_id, repo_id=repo_id)
                        if updated_pr:
                            if not updated_pr.get("repository"):
                                updated_pr["repository"] = {"id": repo_id, "name": repo_name}
                            _enrich_pr(updated_pr, normalize_pr_status)
                            return updated_pr
                    except Exception as ex:
                        logger.warning("Could not refresh active PR #%s: %s", pr_id_str, ex)
                    return None

                workers = min(8, len(active_db_prs))
                with ThreadPoolExecutor(max_workers=workers) as executor:
                    for updated_pr in executor.map(_refresh_pr, active_db_prs):
                        if updated_pr:
                            if cache_db:
                                cache_db.save_single_pull_request(updated_pr)
                            has_changes = True
                            logger.info("  -- PR #%s in %s refreshed: %s", updated_pr.get("id"), repo_name, updated_pr.get("status"))

            # 2. Incremental scan for new PRs stopping at max_known_pr_id
            repo_dict = {"id": repo_id, "name": repo_name}
            new_prs_count = self._fetch_new_prs_incremental(project_id, repo_dict, cache_db)
            if new_prs_count > 0:
                has_changes = True

            # 3. Update tag references for this repository
            try:
                tags_filtered, _, _ = self._process_tags(project_id, repo_dict, filter_version_tags_format=False)
                if cache_db and tags_filtered:
                    cache_db.save_tags(repo_id, tags_filtered)
            except Exception as tag_err:
                logger.debug("Could not update tag references for %s during active PR refresh: %s", repo_name, tag_err)

        except Exception as e:
            logger.warning("  -- Failed to refresh active PRs for %s: %s", repo_name, e)
        return has_changes

    def _process_branches(self, project_id, repo, branches):
        """Processes branch references in parallel, updates latest commit details, and returns whether 'dev' exists."""
        b_we_have_dev_branch = False
        repo_id = repo["id"]
        default_branch = repo.get("defaultBranch", "").replace("refs/heads/", "") if repo.get("defaultBranch") else None

        def _enrich_branch(branch):
            try:
                latest_commit = self.get_commit(project_id, repo_id, branch['objectId'])
                branch["LatestCommit"] = latest_commit
            except Exception as e:
                logger.error("Error fetching commit %s for branch %s: %s", branch['objectId'], branch.get('name'), e)
                branch["LatestCommit"] = {}

            branch["FriendlyName"] = branch.get("name", "").replace("refs/heads/", "")
            branch["CommitId"] = branch.get("objectId", "")[:7]

            committer_info = branch["LatestCommit"].get("committer", {})
            commit_date_raw = committer_info.get("date")
            branch["CommitDateObj"] = parse_iso_datetime(commit_date_raw)
            branch["CommitDate"] = UpdateDateString(branch["CommitDateObj"])
            branch["Committer"] = committer_info.get("name", "")

            comment_complete = branch["LatestCommit"].get("comment", "").replace("\n", " ")
            branch["CommentComplete"] = comment_complete
            branch["Comment"] = comment_complete[:46] + "..." if len(comment_complete) > 46 else comment_complete

            if default_branch:
                if branch["FriendlyName"] != default_branch:
                    try:
                        diff = self.get_diff(project_id, repo_id, default_branch, branch['FriendlyName'])
                        ahead = diff.get("aheadCount", 0)
                        behind = diff.get("behindCount", 0)
                        branch["Ahead"] = ahead
                        branch["Behind"] = behind
                        branch["Stats"] = {"aheadCount": ahead, "behindCount": behind}
                    except Exception as e:
                        logger.error("Error getting diff for branch %s against %s: %s", branch['FriendlyName'], default_branch, e)
                        branch["Ahead"] = 0
                        branch["Behind"] = 0
                        branch["Stats"] = {"aheadCount": -1, "behindCount": -1}
                else:
                    branch["Ahead"] = 0
                    branch["Behind"] = 0
                    branch["Stats"] = {"aheadCount": 0, "behindCount": 0}
            else:
                branch["Ahead"] = 0
                branch["Behind"] = 0
                branch["Stats"] = {"aheadCount": 0, "behindCount": 0}
            return branch

        if len(branches) > 1:
            workers = min(8, len(branches))
            with ThreadPoolExecutor(max_workers=workers) as executor:
                list(executor.map(_enrich_branch, branches))
        elif len(branches) == 1:
            _enrich_branch(branches[0])

        for branch in branches:
            if branch.get("FriendlyName") == "dev":
                b_we_have_dev_branch = True

            last_commit_raw_date = repo.get("LastCommitRawDate")
            commit_date_obj = branch.get("CommitDateObj")
            if commit_date_obj and (not last_commit_raw_date or commit_date_obj > last_commit_raw_date):
                repo["LastCommitRawDate"] = commit_date_obj
                repo["LatestCommit"] = branch.get("CommitId")
                repo["CommitDate"] = branch.get("CommitDate")
                repo["Committer"] = branch.get("Committer")
                repo["Comment"] = branch.get("Comment")

        branches.sort(key=lambda x: x.get("CommitDate", ""))
        return b_we_have_dev_branch

    def _process_tags(self, project_id, repo, filter_version_tags_format):
        """Filters tags, extracts annotated and lightweight tag information in parallel, and returns stable/unstable lists."""
        tags_filtered = []
        last_stable_tag = ""
        last_unstable_tag = ""
        repo_id = repo["id"]
        repo_name = repo.get("name", "")

        tags = []
        try:
            tags = self.get_repository_refs(project_id, repo_id, "tags/")
        except Exception as e:
            logger.error("Error fetching tags for %s: %s", repo_name, e)
            return tags_filtered, last_stable_tag, last_unstable_tag

        candidate_tags = []
        for tag in tags:
            tag["FriendlyName"] = tag.get("name", "").replace("refs/tags/", "")
            if filter_version_tags_format and not (tag["FriendlyName"].startswith("v") or tag["FriendlyName"].startswith("V")):
                logger.debug("  -- Ignore Tag %s -> missing 'v'", tag.get('name'))
                continue

            sem = parse_semver_tuple(tag["FriendlyName"])
            if filter_version_tags_format and sem == (0, 0, 0):
                logger.debug("  -- Ignore Tag %s -> cannot parse semver", tag['FriendlyName'])
                continue

            # Classify stable vs unstable by minor version parity (odd = unstable, even = stable)
            if sem != (0, 0, 0):
                minor = sem[1]
                if minor % 2:
                    tag["unstable"] = True
                    tag["stable"] = False
                else:
                    tag["unstable"] = False
                    tag["stable"] = True
            else:
                tag["unstable"] = False
                tag["stable"] = True

            candidate_tags.append(tag)

        def _enrich_tag(tag):
            # 1. Try fetching annotated tag info
            tag_object_id = tag.get("objectId", "")
            peeled_id = tag.get("peeledObjectId", "")
            # If peeledObjectId is provided and matches objectId, it is guaranteed to be a lightweight tag
            is_definitely_lightweight = bool(peeled_id and peeled_id == tag_object_id)
            if not is_definitely_lightweight:
                try:
                    tag["addinfo"] = self.get_annotated_tag(project_id, repo_id, tag_object_id)
                    if tag["addinfo"]:
                        try:
                            tag["CommitId"] = tag["addinfo"]["taggedObject"]["objectId"][:7]
                        except Exception:
                            tag["CommitId"] = (peeled_id or tag_object_id)[:7]
                except Exception:
                    tag["addinfo"] = None
            else:
                tag["addinfo"] = None

            if tag.get("addinfo"):
                try:
                    tagged_by = tag["addinfo"].get("taggedBy", {})
                    date_str = tagged_by.get("date")
                    tag_date_obj = parse_iso_datetime(date_str)
                    if tag_date_obj:
                        tag_date_obj = tag_date_obj + timedelta(hours=1)
                        tag["CommitDateObj"] = tag_date_obj
                        tag["CommitDate"] = UpdateDateString(tag_date_obj)
                    tag["Committer"] = tagged_by.get("name", "")
                    tag["CommentComplete"] = tag["addinfo"].get("message", "").replace("\n", " ")
                    if len(tag["CommentComplete"]) > 50:
                        tag["Comment"] = tag["CommentComplete"][:46] + "..."
                    else:
                        tag["Comment"] = tag["CommentComplete"]
                except Exception as e:
                    logger.error("Error parsing annotated tag info for %s: %s", tag['FriendlyName'], e)

            # 2. If lightweight tag or annotated tag lacks commit details, fetch commit directly
            if not tag.get("CommitDate") or not tag.get("CommitId"):
                commit_sha = tag.get("peeledObjectId") or tag_object_id
                if commit_sha:
                    tag["CommitId"] = commit_sha[:7]
                    try:
                        commit = self.get_commit(project_id, repo_id, commit_sha)
                        if commit and isinstance(commit, dict):
                            committer_info = commit.get("committer") or commit.get("author") or {}
                            date_str = committer_info.get("date")
                            tag_date_obj = parse_iso_datetime(date_str)
                            if tag_date_obj:
                                tag["CommitDateObj"] = tag_date_obj
                                tag["CommitDate"] = UpdateDateString(tag_date_obj)
                            tag["Committer"] = committer_info.get("name") or (tag.get("creator", {}) or {}).get("displayName", "")
                            comment_raw = (commit.get("comment") or "").replace("\n", " ")
                            tag["CommentComplete"] = comment_raw
                            if len(comment_raw) > 50:
                                tag["Comment"] = comment_raw[:46] + "..."
                            else:
                                tag["Comment"] = comment_raw
                    except Exception as ce:
                        logger.debug("Could not fetch commit details for lightweight tag %s in %s: %s", tag['FriendlyName'], repo_name, ce)
            return tag

        if len(candidate_tags) > 1:
            workers = min(10, len(candidate_tags))
            with ThreadPoolExecutor(max_workers=workers) as executor:
                tags_filtered = list(executor.map(_enrich_tag, candidate_tags))
        elif len(candidate_tags) == 1:
            tags_filtered = [_enrich_tag(candidate_tags[0])]
        else:
            tags_filtered = []

        # Sort tags descending by CommitDate and SemVer
        tags_filtered.sort(
            key=lambda x: (x.get("CommitDate") or "1970-01-01", parse_semver_tuple(x.get("FriendlyName", ""))),
            reverse=True
        )

        for t in tags_filtered:
            if t.get("stable") and not last_stable_tag:
                last_stable_tag = t["FriendlyName"]
            elif t.get("unstable") and not last_unstable_tag:
                last_unstable_tag = t["FriendlyName"]
            if last_stable_tag and last_unstable_tag:
                break

        if tags_filtered:
            repo["LatestTag"] = tags_filtered[0]
        else:
            repo["LatestTag"] = {"FriendlyName": "", "CommitDate": ""}

        return tags_filtered, last_stable_tag, last_unstable_tag

    def _process_pushes_and_prs(self, project_id, repo, cache_db=None):
        """
        Fetches active and merged/completed Pull Requests directly in bulk via Azure DevOps REST API.
        Queries active and recently completed PRs directly to avoid missing recent merges.
        """
        dev_prs = []
        stable_prs = []
        repo_id = repo["id"]
        repo_name = repo.get("name", "")

        from utils import normalize_pr_status
        all_prs = []
        seen_ids = set()
        top = 100

        # 1. Fetch all active PRs
        skip = 0
        while True:
            try:
                page = self.get_pull_requests(project_id, repo_id, status="active", top=top, skip=skip)
            except Exception as e:
                logger.debug("Error fetching active pull requests for %s (skip=%s): %s", repo_name, skip, e)
                break

            if not page:
                break

            for pr in page:
                pr_id = str(pr.get("pullRequestId") or pr.get("id") or "")
                if pr_id and pr_id not in seen_ids:
                    seen_ids.add(pr_id)
                    if not pr.get("repository"):
                        pr["repository"] = repo
                    _enrich_pr(pr, normalize_pr_status)
                    all_prs.append(pr)

            if len(page) < top:
                break
            skip += len(page)
            if skip >= 1000:
                break

        # 2. Fetch recently completed PRs
        skip = 0
        while True:
            try:
                page = self.get_pull_requests(project_id, repo_id, status="completed", top=top, skip=skip)
            except Exception as e:
                logger.debug("Error fetching completed pull requests for %s (skip=%s): %s", repo_name, skip, e)
                break

            if not page:
                break

            for pr in page:
                pr_id = str(pr.get("pullRequestId") or pr.get("id") or "")
                if pr_id and pr_id not in seen_ids:
                    seen_ids.add(pr_id)
                    if not pr.get("repository"):
                        pr["repository"] = repo
                    _enrich_pr(pr, normalize_pr_status)
                    all_prs.append(pr)

            if len(page) < top:
                break
            skip += len(page)
            if skip >= 1000:
                break

        # 3. Check pushes / active DB cache for any extra PR references not returned by bulk query
        extra_pr_ids = []
        if cache_db is not None:
            try:
                active_db_prs = cache_db.get_active_pull_requests(repo_id)
                for db_pr in active_db_prs:
                    p_id_str = str(db_pr.get("id"))
                    if p_id_str and p_id_str not in seen_ids and p_id_str not in extra_pr_ids:
                        extra_pr_ids.append(p_id_str)
            except Exception as e:
                logger.debug("Could not query active PRs from DB for %s: %s", repo_name, e)

        try:
            pushes = self.get_pushes(project_id, repo_id)
            for push_meta in (pushes or []):
                try:
                    push_detail = self.get_push_detail(project_id, repo_id, push_meta['pushId'])
                    ref_updates = push_detail.get("refUpdates", [])
                    for ref_up in ref_updates:
                        match = re.search(r"refs/pull/(\d+)/merge", ref_up.get("name", ""))
                        if match:
                            pr_id_str = match.group(1)
                            if pr_id_str not in seen_ids and pr_id_str not in extra_pr_ids:
                                extra_pr_ids.append(pr_id_str)
                except Exception:
                    pass
        except Exception:
            pass

        if extra_pr_ids:
            def _fetch_extra_pr(extra_id):
                try:
                    extra_pr = self._safe_get_pr(extra_id, project_id=project_id, repo_id=repo_id)
                    if extra_pr:
                        if not extra_pr.get("repository"):
                            extra_pr["repository"] = repo
                        _enrich_pr(extra_pr, normalize_pr_status)
                        return (str(extra_id), extra_pr)
                except Exception as e:
                    logger.debug("Error fetching extra PR %s: %s", extra_id, e)
                return (str(extra_id), None)

            extra_workers = min(8, len(extra_pr_ids))
            with ThreadPoolExecutor(max_workers=extra_workers) as executor:
                for extra_id_str, extra_pr in executor.map(_fetch_extra_pr, extra_pr_ids):
                    if extra_pr:
                        all_prs.append(extra_pr)
                        seen_ids.add(extra_id_str)

        # Fallback to local DB cache if API returned nothing or had an error
        if not all_prs and cache_db is not None:
            try:
                cached_prs = cache_db.get_prs_for_repo(repo_id)
                for pr in cached_prs:
                    _enrich_pr(pr, normalize_pr_status)
                    all_prs.append(pr)
            except Exception as e:
                logger.debug("Could not read cached PRs for %s: %s", repo_name, e)

        for pr in all_prs:
            target_ref = pr.get("targetRefName", "").lower()
            if "dev" in target_ref:
                dev_prs.append(pr)
            else:
                stable_prs.append(pr)

        return dev_prs, stable_prs

    def sync_pull_requests(self, cache_db, project_id=None, filter_repos="", progress_callback=None, cancel_token=None):
        """
        Directly synchronizes pull request states between TFS and SQLite database.
        Phase 1: Refreshes all PRs currently recorded as active in SQLite in parallel (detects completion/abandonment).
        Phase 2: Incrementally scans for new/updated PRs across all repositories in parallel.
        """
        if not cache_db:
            return {"synced": 0, "updated": 0, "new": 0, "errors": 0}

        def _is_cancelled():
            if not cancel_token:
                return False
            if callable(cancel_token):
                return cancel_token()
            return getattr(cancel_token, "is_cancelled", lambda: False)()

        def _report(pct, msg):
            if not progress_callback:
                return
            try:
                progress_callback(pct, msg)
            except TypeError:
                try:
                    progress_callback(msg)
                except Exception:
                    pass

        proj = project_id or getattr(self, "project_id", "")
        summary = {"synced": 0, "updated": 0, "new": 0, "errors": 0, "tags_synced": 0}
        from utils import normalize_pr_status

        # Phase 1: Re-check all PRs currently stored in SQLite as active in parallel
        active_db_prs = cache_db.get_active_pull_requests()
        total_active = len(active_db_prs)
        _report(5, f"Reconciling {total_active} active pull requests...")

        if total_active > 0:
            def _check_live_pr(db_pr):
                pr_id = str(db_pr.get("id"))
                repo_id = db_pr.get("repo_id")
                try:
                    live_pr = self._safe_get_pr(pr_id, project_id=proj, repo_id=repo_id)
                    return (db_pr, live_pr, None)
                except Exception as e:
                    return (db_pr, None, e)

            max_workers = min(8, total_active)
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = [executor.submit(_check_live_pr, p) for p in active_db_prs]
                for idx, fut in enumerate(as_completed(futures)):
                    if _is_cancelled():
                        logger.info("Cancellation requested in sync_pull_requests Phase 1")
                        return summary
                    db_pr, live_pr, err = fut.result()
                    pr_id = str(db_pr.get("id"))
                    if err:
                        if is_connection_error(err):
                            logger.error("Lost connection to repository server while reconciling active PR #%s: %s", pr_id, err)
                            raise AzureServerConnectionError(f"Lost connection to repository server: {err}", original_error=err) from err
                        logger.warning("Could not sync status for active PR #%s: %s", pr_id, err)
                        summary["errors"] += 1
                    elif live_pr:
                        _enrich_pr(live_pr, normalize_pr_status)
                        old_st = normalize_pr_status(db_pr.get("status"))
                        if old_st != live_pr["status"]:
                            logger.info("PR #%s status changed: %s -> %s", pr_id, old_st, live_pr["status"])
                            summary["updated"] += 1

                        cache_db.save_single_pull_request(live_pr)
                        summary["synced"] += 1

                    pct = int(5 + ((idx + 1) / total_active) * 25)
                    _report(pct, f"Reconciling active PRs ({idx + 1}/{total_active})...")

        # Phase 2: Incremental Scan for New PRs & Tag References across enabled repositories in parallel
        if proj and not _is_cancelled():
            try:
                repos = self.get_repositories(proj)
                if cache_db and hasattr(cache_db, "reconcile_deleted_repositories"):
                    try:
                        active_names = [r.get("name") for r in repos if r.get("name")]
                        active_ids = [r.get("id") for r in repos if r.get("id")]
                        cache_db.reconcile_deleted_repositories(proj, active_names, active_ids)
                    except Exception as e:
                        logger.warning("Error reconciling deleted repositories in sync_pull_requests: %s", e)
                enabled = [r for r in repos if not self._should_skip_repo(r, filter_repos)]
                total_repos = len(enabled)

                def _scan_repo_sync(repo):
                    repo_name = repo.get("name", "")
                    repo_id = repo.get("id", "")
                    tags_synced = 0
                    try:
                        tags_filtered, _, _ = self._process_tags(proj, repo, filter_version_tags_format=False)
                        if cache_db and tags_filtered:
                            cache_db.save_tags(repo_id, tags_filtered)
                            tags_synced = len(tags_filtered)
                    except Exception as e:
                        if is_connection_error(e):
                            raise AzureServerConnectionError(f"Lost connection to repository server: {e}", original_error=e) from e
                        logger.debug("Could not update tag references for %s during PR sync: %s", repo_name, e)

                    new_count = self._fetch_new_prs_incremental(proj, repo, cache_db, cancel_token=cancel_token)
                    return (repo_name, new_count, tags_synced)

                if total_repos > 0:
                    max_repo_workers = min(6, total_repos)
                    with ThreadPoolExecutor(max_workers=max_repo_workers) as executor:
                        futures = {executor.submit(_scan_repo_sync, r): r for r in enabled}
                        for idx, fut in enumerate(as_completed(futures)):
                            if _is_cancelled():
                                logger.info("Cancellation requested in sync_pull_requests Phase 2")
                                return summary
                            try:
                                repo_name, new_count, tags_synced = fut.result()
                                summary["new"] += new_count
                                summary["synced"] += new_count
                                summary["tags_synced"] += tags_synced
                                pct = int(30 + ((idx + 1) / total_repos) * 65)
                                _report(pct, f"Scanned repo {repo_name} ({idx + 1}/{total_repos})...")
                            except Exception as e:
                                if is_connection_error(e):
                                    logger.error("Lost connection to repository server in sync_pull_requests: %s", e)
                                    raise AzureServerConnectionError(f"Lost connection to repository server: {e}", original_error=e) from e
                                logger.warning("Could not incrementally fetch new PRs: %s", e)
                                summary["errors"] += 1
            except Exception as e:
                if is_connection_error(e):
                    logger.error("Lost connection to repository server in sync_pull_requests: %s", e)
                    raise AzureServerConnectionError(f"Lost connection to repository server: {e}", original_error=e) from e
                logger.warning("Could not incrementally fetch new PRs for project %s: %s", proj, e)
                summary["errors"] += 1

        _report(100, "PR synchronization finished")
        return summary

    def GetTFSRepositories(
        self,
        project_id,
        filter_version_tags_format=False,
        filter_repos="",
        cache_db=None,
        progress_callback=None,
        cancel_token=None,
        max_workers=10
    ):
        """
        Retrieves all repositories, branches, tags, pushes, pull requests, and submodules for a project in parallel,
        aggregating them into a structured dict. Uses SQLite cache database for fast sync.

        Args:
            project_id (str): The project ID or name.
            filter_version_tags_format (bool, optional): If True, filters out tags not matching tag philosophy. Defaults to False.
            filter_repos (str/list, optional): Filter repositories list. Defaults to "".
            cache_db (AzureDevOpsCache, optional): The database cache manager. Defaults to None.
            progress_callback (callable, optional): Callback with (percent, message) or (message, current, total).
            cancel_token (callable/object, optional): Cancellation check.
            max_workers (int, optional): Max parallel threads. Defaults to 10.

        Returns:
            dict: A detailed map of repository names to their aggregated info (branches, tags, PRs, submodules, etc.).
        """
        try:
            repos = self.get_repositories(project_id)
            if cache_db and hasattr(cache_db, "_connection") and repos:
                try:
                    disabled_ids = [
                        (str(r["id"]),)
                        for r in repos
                        if isinstance(r, dict) and r.get("id") and r.get("isDisabled")
                    ]
                    if disabled_ids:
                        with cache_db._connection() as conn:
                            conn.executemany(
                                "UPDATE repositories SET is_disabled = 1 WHERE id = ?",
                                disabled_ids,
                            )
                except Exception as e:
                    logger.debug("Error syncing disabled repository flags to cache: %s", e)
            if cache_db and hasattr(cache_db, "reconcile_deleted_repositories"):
                try:
                    active_names = [r.get("name") for r in repos if r.get("name")]
                    active_ids = [r.get("id") for r in repos if r.get("id")]
                    deleted_repos = cache_db.reconcile_deleted_repositories(project_id, active_names, active_ids)
                    if deleted_repos:
                        logger.info("Marked %d repository/repositories as DELETED (no longer in TFS): %s", len(deleted_repos), ", ".join(deleted_repos))
                except Exception as e:
                    logger.warning("Error reconciling deleted repositories: %s", e)
        except Exception as e:
            if is_connection_error(e):
                logger.error("Lost connection to repository server while fetching repositories: %s", e)
                raise AzureServerConnectionError(f"Lost connection to repository server: {e}", original_error=e) from e
            logger.error("Error fetching repositories: %s", e)
            return {}

        enabled_repos = [r for r in repos if not self._should_skip_repo(r, filter_repos)]
        total = len(enabled_repos)
        if total == 0:
            return {}

        def _is_cancelled():
            if not cancel_token:
                return False
            if callable(cancel_token):
                return cancel_token()
            return getattr(cancel_token, "is_cancelled", lambda: False)()

        def _report_prog(current, repo_name):
            if not progress_callback:
                return
            pct = int((current / total) * 100) if total > 0 else 0
            msg = f"Syncing repo {repo_name} ({current}/{total})..."
            try:
                progress_callback(pct, msg)
            except TypeError:
                try:
                    progress_callback(msg, current, total)
                except Exception:
                    pass

        def _fetch_repo_worker(repo):
            if _is_cancelled():
                return None
            repo_name = repo.get("name", "")
            repo_id = repo["id"]

            # Delta Sync Check
            cached_repo, remote_push_id = self._get_cached_repo_if_up_to_date(project_id, repo, cache_db)
            if cached_repo:
                return (repo_name, cached_repo, None)

            # Load branches
            branches = []
            try:
                branches = self.get_repository_refs(project_id, repo_id, "heads/")
            except Exception as e:
                if is_connection_error(e):
                    raise AzureServerConnectionError(f"Lost connection to repository server: {e}", original_error=e) from e
                logger.error("Error fetching branches for %s: %s", repo_name, e)

            b_we_have_dev_branch = self._process_branches(project_id, repo, branches)

            # Load tags
            tags_filtered, last_stable_tag, last_unstable_tag = self._process_tags(
                project_id, repo, filter_version_tags_format
            )

            # Load PRs directly in bulk
            dev_prs, stable_prs = self._process_pushes_and_prs(project_id, repo, cache_db=cache_db)

            # Load recent commits
            commits = []
            try:
                commits = self.get_commits(project_id, repo_id, limit=200)
            except Exception as e:
                if is_connection_error(e):
                    raise AzureServerConnectionError(f"Lost connection to repository server: {e}", original_error=e) from e
                logger.debug("Could not fetch commits for %s: %s", repo_name, e)

            submodules = []
            repo_data = {
                "info": repo,
                "branches": branches,
                "tags": tags_filtered,
                "commits": commits,
                "submodules": submodules,
                "devPRs": dev_prs,
                "stablePRs": stable_prs,
                "StableTag": last_stable_tag,
                "UnstableTag": last_unstable_tag
            }

            db_payload = {
                "project_id": project_id,
                "repo": repo,
                "repo_id": repo_id,
                "remote_push_id": remote_push_id,
                "branches": branches,
                "tags": tags_filtered,
                "commits": commits,
                "submodules": submodules,
                "prs": dev_prs + stable_prs
            }

            return (repo_name, repo_data, db_payload)

        result = {}
        completed_count = 0
        from concurrent.futures import ThreadPoolExecutor, as_completed

        with ThreadPoolExecutor(max_workers=min(max_workers, max(1, total))) as executor:
            future_to_repo = {executor.submit(_fetch_repo_worker, repo): repo for repo in enabled_repos}
            for future in as_completed(future_to_repo):
                if _is_cancelled():
                    logger.info("Cancellation requested in GetTFSRepositories. Stopping execution.")
                    executor.shutdown(wait=False, cancel_futures=True)
                    break

                repo = future_to_repo[future]
                repo_name = repo.get("name", "")
                completed_count += 1
                _report_prog(completed_count, repo_name)

                try:
                    res = future.result()
                    if res:
                        r_name, r_data, db_payload = res
                        result[r_name] = r_data
                        if cache_db is not None and db_payload is not None:
                            try:
                                cache_db.save_repository(db_payload["project_id"], db_payload["repo"], db_payload["remote_push_id"])
                                cache_db.save_branches(db_payload["repo_id"], db_payload["branches"])
                                cache_db.save_tags(db_payload["repo_id"], db_payload["tags"])
                                if db_payload.get("commits"):
                                    cache_db.save_commits(db_payload["repo_id"], db_payload["commits"])
                                cache_db.save_submodules(db_payload["repo_id"], db_payload["submodules"])
                                cache_db.save_pull_requests(db_payload["repo_id"], db_payload["prs"])
                            except Exception as e:
                                logger.error("  -- Failed to write %s cache to database: %s", r_name, e)
                except Exception as e:
                    if is_connection_error(e):
                        logger.error("Lost connection to repository server while processing repository %s: %s", repo_name, e)
                        executor.shutdown(wait=False, cancel_futures=True)
                        raise AzureServerConnectionError(f"Lost connection to repository server: {e}", original_error=e) from e
                    logger.error("Error processing repository %s: %s", repo_name, e)

        return result


    def GetTagsAndContainingBranches(self, project_id, repo_id):
        """
        Reads all tags from a repository and detects which branch(es) contain them.

        Args:
            project_id (str): The project ID or name.
            repo_id (str): The repository ID or name.

        Returns:
            list: A list of dicts, each with 'tag_name', 'commit_id', and 'branches' (list of branch names).
        """
        logger.info("Fetching tags and branches to map tags to their branches...")
        try:
            tags_refs = self.get_repository_refs(project_id, repo_id, "tags/")
            branches_refs = self.get_repository_refs(project_id, repo_id, "heads/")
        except Exception as e:
            logger.error("Failed to retrieve tags or branches for repository %s: %s", repo_id, e)
            return []

        # Map branch_name -> latest commit_id (branch tip)
        branch_tips = {}
        for b in branches_refs:
            b_name = b.get("name", "").replace("refs/heads/", "")
            b_commit = b.get("objectId")
            if b_name and b_commit:
                branch_tips[b_name] = b_commit

        # Pre-fetch recent commit history for each branch in parallel
        branch_histories = {}
        branch_names = list(branch_tips.keys())
        if branch_names:
            def _fetch_branch_history(b_name):
                try:
                    commits = self.get_commits(project_id, repo_id, branch_name=b_name, limit=100)
                    return (b_name, {c.get("commitId") for c in commits if c.get("commitId")})
                except Exception as e:
                    logger.error("Error fetching commit history for branch %s: %s", b_name, e)
                    return (b_name, set())

            workers = min(10, len(branch_names))
            with ThreadPoolExecutor(max_workers=workers) as executor:
                for b_name, shas in executor.map(_fetch_branch_history, branch_names):
                    branch_histories[b_name] = shas

        results = []
        for tag in tags_refs:
            tag_name = tag.get("name", "").replace("refs/tags/", "")
            tag_commit = tag.get("objectId")

            containing_branches = []
            # 1. Check if it matches a branch tip directly
            for b_name, tip_commit in branch_tips.items():
                if tip_commit == tag_commit:
                    containing_branches.append(b_name)

            # 2. Check recent commit history of each branch
            if not containing_branches:
                for b_name, history in branch_histories.items():
                    if tag_commit in history:
                        containing_branches.append(b_name)

            results.append({
                "tag_name": tag_name,
                "commit_id": tag_commit,
                "branches": containing_branches
            })

        return results

    def prepare_weekly_iterations(self, project_id, deadline=None, start_from=None, parent_path=None, sync_to_tfs=True, cache_db=None):
        """
        Prepares weekly iterations following the 'week-YYWW' schematic in advance up until
        a given deadline or milestone date. Optionally creates missing classification nodes on TFS/Azure DevOps
        and saves them into the local SQLite cache database.

        Args:
            project_id (str): The project ID or name.
            deadline (date/datetime/str, optional): Target deadline date/week.
            start_from (date/datetime/str, optional): Start date/week. Defaults to current week.
            parent_path (str, optional): Parent iteration path for nested iterations.
            sync_to_tfs (bool, optional): Whether to create nodes on TFS. Defaults to True.
            cache_db (AzureDevOpsCache, optional): SQLite cache DB instance.

        Returns:
            dict: Summary containing generated iterations and server creation results.
        """
        generated = generate_weekly_iterations_advance(
            start_date_or_week=start_from,
            deadline=deadline
        )
        if not generated:
            return {"total_generated": 0, "created_on_server": 0, "iterations": []}

        existing_names = set()
        if sync_to_tfs:
            try:
                tree = self.get_classification_nodes(project_id, structure_group="iterations")
                def _collect_names(node):
                    if not node or not isinstance(node, dict):
                        return
                    if "name" in node:
                        existing_names.add(node["name"].strip().lower())
                    for child in node.get("children", []):
                        _collect_names(child)
                _collect_names(tree)
            except Exception as e:
                logger.warning("Could not retrieve existing classification nodes for project %s: %s", project_id, e)

        created_count = 0
        results = []

        for item in generated:
            name = item["sprint_name"]
            is_synced = 0
            if sync_to_tfs:
                if name.lower() not in existing_names:
                    try:
                        res = self.create_classification_node(
                            project_id,
                            name,
                            structure_group="iterations",
                            start_date=item["start_date"],
                            finish_date=item["end_date"],
                            parent_path=parent_path
                        )
                        created_count += 1
                        is_synced = 1
                        existing_names.add(name.lower())
                        logger.info("Created iteration node %s on server for project %s", name, project_id)
                    except Exception as e:
                        logger.error("Failed to create iteration node %s on TFS: %s", name, e)
                else:
                    is_synced = 1

            full_path = f"{project_id}\\{name}" if not parent_path else f"{project_id}\\{parent_path.strip('/')}\\{name}"
            item["iteration_path"] = full_path
            item["is_server_synced"] = is_synced

            if cache_db:
                try:
                    cache_db.save_cached_iteration(
                        project=project_id,
                        name=name,
                        path=full_path,
                        start_date=item["start_date"],
                        end_date=item["end_date"],
                        year=item["year"],
                        week=item["week"],
                        is_synced=is_synced
                    )
                except Exception as e:
                    logger.error("Failed to save cached iteration %s: %s", name, e)

            results.append(item)

        return {
            "total_generated": len(results),
            "created_on_server": created_count,
            "iterations": results
        }

    def get_project_area_path_settings(self, project_id=None, team_name=None):
        """
        Retrieves the configured Area Path settings for a project and team.
        Attempts to read team field values (teamsettings/teamfieldvalues) and classification nodes.
        Returns a dictionary with default_area, rules list, and all discovered area paths.
        """
        target_proj = project_id or getattr(self, "project_id", "") or "default"
        team = team_name or getattr(self, "team_name", None)

        default_area = ""
        rules = []
        all_areas = []
        had_permission_error = False

        # 1. Try team field values
        try:
            tfv = self.get_team_field_values(target_proj, team_id_or_name=team)
            if tfv and isinstance(tfv, dict):
                default_area = tfv.get("defaultValue") or ""
                for v in tfv.get("values", []):
                    val_path = v.get("value") or ""
                    inc_children = bool(v.get("includeChildren", True))
                    if val_path:
                        clean_p = val_path.replace("/", "\\")
                        rules.append({
                            "value": clean_p,
                            "path": clean_p,
                            "include_children": inc_children,
                            "includeChildren": inc_children
                        })
        except Exception as e:
            err_msg = str(e)
            if "401" in err_msg or "403" in err_msg or "Unauthorized" in err_msg or "Forbidden" in err_msg or "Authentication" in err_msg:
                had_permission_error = True
            logger.info("Could not retrieve team field values for project %s, team %s: %s", target_proj, team, e)

        # If specific team failed and team was specified, try without team (project default team)
        if not rules and team:
            try:
                tfv = self.get_team_field_values(target_proj, team_id_or_name=None)
                if tfv and isinstance(tfv, dict):
                    default_area = tfv.get("defaultValue") or ""
                    for v in tfv.get("values", []):
                        val_path = v.get("value") or ""
                        inc_children = bool(v.get("includeChildren", True))
                        if val_path:
                            clean_p = val_path.replace("/", "\\")
                            rules.append({
                                "value": clean_p,
                                "path": clean_p,
                                "include_children": inc_children,
                                "includeChildren": inc_children
                            })
            except Exception as e:
                err_msg = str(e)
                if "401" in err_msg or "403" in err_msg or "Unauthorized" in err_msg or "Forbidden" in err_msg:
                    had_permission_error = True
                logger.info("Could not retrieve default team field values for project %s: %s", target_proj, e)

        # 2. Retrieve classification nodes for areas (hierarchy tree)
        try:
            tree = self.get_classification_nodes(target_proj, structure_group="areas", depth=10)
            if tree and isinstance(tree, dict):
                def _collect(n, prefix=""):
                    name = n.get("name", "")
                    curr = f"{prefix}\\{name}" if prefix else name
                    res = [curr] if curr else []
                    for c in n.get("children", []) or []:
                        res.extend(_collect(c, curr))
                    return res
                all_areas = _collect(tree)
        except Exception as e:
            err_msg = str(e)
            if "401" in err_msg or "403" in err_msg or "Unauthorized" in err_msg or "Forbidden" in err_msg:
                had_permission_error = True
            logger.info("Could not retrieve classification nodes for areas in project %s: %s", target_proj, e)

        # Fallback if no rules found from team settings
        if not rules and all_areas:
            root_area = all_areas[0]
            rules.append({
                "value": root_area,
                "path": root_area,
                "include_children": True,
                "includeChildren": True
            })
            if not default_area:
                default_area = root_area
        elif not rules:
            rules.append({
                "value": target_proj,
                "path": target_proj,
                "include_children": True,
                "includeChildren": True
            })
            if not default_area:
                default_area = target_proj

        def_val = default_area or target_proj
        disc_areas = all_areas or [target_proj]
        return {
            "enabled": True,
            "filter_enabled": True,
            "default_area": def_val,
            "default_value": def_val,
            "rules": rules,
            "all_areas": disc_areas,
            "all_discovered": disc_areas,
            "had_permission_error": had_permission_error
        }

    def create_repository_tag(self, project_id, repo_id_or_name, tag_name, branch_name="dev", message="", cache_db=None, fast_cache_update=False):
        """
        Creates a Git tag on the target branch (default 'dev') in Azure DevOps / TFS and updates local cache.

        Args:
            project_id (str): Azure DevOps project ID or name.
            repo_id_or_name (str): Repository ID (GUID) or repository name.
            tag_name (str): Tag name to create (e.g. 'v01.02.2638').
            branch_name (str, optional): Target branch to tag (e.g. 'dev', 'main'). Defaults to 'dev'.
            message (str, optional): Tag annotation message / description.
            cache_db (AzureDevOpsCache, optional): Database cache instance to update upon success.
            fast_cache_update (bool, optional): If True, resolve repo ID from cache_db first and persist
                only the created tag via cache_db.save_single_tag() instead of a full sync_single_repository().

        Returns:
            dict: Dictionary with success status, details, and message.
        """
        clean_tag = tag_name.strip().replace("refs/tags/", "")
        if not clean_tag:
            raise ValueError("Tag name cannot be empty.")

        repo_id = str(repo_id_or_name).strip()
        repo_name = repo_id
        resolved_from_cache = False

        if fast_cache_update and cache_db and hasattr(cache_db, "_connection"):
            try:
                with cache_db._connection() as conn:
                    row = conn.execute(
                        "SELECT id, name FROM repositories WHERE LOWER(name) = LOWER(?) OR LOWER(id) = LOWER(?) LIMIT 1",
                        (repo_id, repo_id),
                    ).fetchone()
                    if row is not None:
                        try:
                            cand_id, cand_name = row["id"], row["name"]
                        except (TypeError, KeyError, IndexError):
                            cand_id, cand_name = row[0], row[1]
                        if isinstance(cand_id, str) and cand_id:
                            repo_id = cand_id
                            repo_name = cand_name if isinstance(cand_name, str) and cand_name else repo_id
                            resolved_from_cache = True
            except Exception as e:
                logger.debug(f"Could not query repos from local cache to resolve repo ID: {e}")

        # Resolve repo ID if name was provided
        if not resolved_from_cache:
            try:
                repos = self.get_repositories(project_id)
                for r in repos:
                    if r.get("name", "").lower() == repo_id.lower() or r.get("id", "").lower() == repo_id.lower():
                        repo_id = r.get("id")
                        repo_name = r.get("name")
                        break
            except Exception as e:
                logger.debug(f"Could not query repos from server to resolve repo ID: {e}")

        clean_branch = branch_name.strip().replace("refs/heads/", "")
        commit_id = self.get_branch_commit_id(project_id, repo_id, clean_branch)

        if not commit_id:
            # Try variations like develop if dev was specified
            if clean_branch.lower() == "dev":
                for alt in ("develop", "development", "main", "master"):
                    alt_cid = self.get_branch_commit_id(project_id, repo_id, alt)
                    if alt_cid:
                        commit_id = alt_cid
                        clean_branch = alt
                        break

        # Fallback to local cache for branch SHA if server branch query didn't resolve
        if not commit_id and cache_db:
            try:
                cached_branches = cache_db.get_branches(repo_id)
                for b in cached_branches:
                    b_name = (b.get("name") or "").replace("refs/heads/", "")
                    if b_name.lower() == clean_branch.lower() and b.get("commit_id"):
                        commit_id = b["commit_id"]
                        break
            except Exception:
                pass

        if not commit_id:
            raise RuntimeError(
                f"Could not resolve commit SHA for branch '{branch_name}' in repository '{repo_name}'. "
                f"Please ensure the branch exists on the server."
            )

        tag_comment = message or f"Tag Day release {clean_tag} from branch '{clean_branch}'"
        target_ref_object_id = commit_id
        created_tag_obj = None

        # 1. Try creating annotated tag object first
        # Azure DevOps POST /annotatedtags API creates the Git annotated tag object AND publishes refs/tags/<clean_tag> in one operation.
        try:
            annotated_tag_obj = self.create_annotated_tag(
                project_id,
                repo_id,
                clean_tag,
                commit_id,
                message=tag_comment
            )
            if annotated_tag_obj and isinstance(annotated_tag_obj, dict) and annotated_tag_obj.get("objectId"):
                target_ref_object_id = annotated_tag_obj["objectId"]
                created_tag_obj = annotated_tag_obj
                logger.info("Successfully created and published annotated tag %s on repo %s (target commit %s)", clean_tag, repo_name, commit_id[:8])
        except Exception as e:
            logger.warning("Annotated tag object creation failed for %s on %s: %s. Falling back to direct commit ref creation...", clean_tag, repo_name, e)

        # 2. Fallback: If annotated tag was not created, publish lightweight tag reference (refs/tags/<clean_tag>)
        if not created_tag_obj:
            try:
                created_ref_obj = self.create_tag_ref(
                    project_id,
                    repo_id,
                    clean_tag,
                    target_ref_object_id
                )
                created_tag_obj = created_ref_obj
                logger.info("Successfully created and published lightweight tag refs/tags/%s on repo %s (branch '%s', commit %s)", clean_tag, repo_name, clean_branch, commit_id[:8])
            except Exception as ref_err:
                logger.error("Failed to create tag reference refs/tags/%s on repo %s: %s", clean_tag, repo_name, ref_err)
                raise RuntimeError(f"Failed to create tag '{clean_tag}' on TFS / Azure DevOps: {ref_err}") from ref_err

        # Update local cache and auto-sync repository tags, branches, and references
        if cache_db:
            if fast_cache_update:
                try:
                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    cache_db.save_single_tag(
                        repo_id=repo_id,
                        tag_name=clean_tag,
                        commit_id=commit_id,
                        commit_date=now_str,
                        committer="GUI User",
                        comment=tag_comment
                    )
                except Exception as db_err:
                    logger.warning("Failed to save newly created tag into local cache DB: %s", db_err)
            else:
                try:
                    self.sync_single_repository(project_id, repo_id, cache_db=cache_db)
                except Exception as sync_err:
                    logger.warning("Failed to auto-sync repository '%s' after tag creation: %s. Saving single tag fallback...", repo_name, sync_err)
                    try:
                        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        cache_db.save_single_tag(
                            repo_id=repo_id,
                            tag_name=clean_tag,
                            commit_id=commit_id,
                            commit_date=now_str,
                            committer="GUI User",
                            comment=tag_comment
                        )
                    except Exception as db_err:
                        logger.warning("Failed to save newly created tag into local cache DB: %s", db_err)

        return {
            "success": True,
            "repo_id": repo_id,
            "repo_name": repo_name,
            "tag_name": clean_tag,
            "branch_name": clean_branch,
            "commit_id": commit_id,
            "message": tag_comment,
            "created_tag": created_tag_obj
        }

    def sync_single_repository(self, project_id, repo_id_or_name, cache_db=None):
        """
        Synchronizes all tags, branches, references, and PRs for a single repository
        from Azure DevOps / TFS into the local cache database.

        Args:
            project_id (str): The Azure DevOps project ID or name.
            repo_id_or_name (str): Repository ID or repository name.
            cache_db (AzureDevOpsCache, optional): The database cache instance.

        Returns:
            dict: The refreshed repository data structure.
        """
        repos = self.get_repositories(project_id)
        if not repos:
            return None

        target_repo = None
        for r in repos:
            if r.get("id") == repo_id_or_name or r.get("name") == repo_id_or_name:
                target_repo = r
                break

        if not target_repo:
            logger.warning("sync_single_repository: Could not find repository %s in project %s", repo_id_or_name, project_id)
            return None

        repo_id = target_repo["id"]
        repo_name = target_repo.get("name", "")

        # 1. Fetch and process branches / branch references
        branches = []
        try:
            branches = self.get_repository_refs(project_id, repo_id, "heads/")
            self._process_branches(project_id, target_repo, branches)
        except Exception as e:
            logger.warning("Could not refresh branches for %s: %s", repo_name, e)

        # 2. Fetch and process tags / tag references
        tags_filtered = []
        try:
            tags_filtered, last_stable, last_unstable = self._process_tags(
                project_id, target_repo, filter_version_tags_format=False
            )
        except Exception as e:
            logger.warning("Could not refresh tags for %s: %s", repo_name, e)

        # 3. Incrementally fetch/refresh PRs
        prs = []
        try:
            dev_prs, stable_prs = self._process_pushes_and_prs(project_id, target_repo, cache_db=cache_db)
            prs = dev_prs + stable_prs
        except Exception as e:
            logger.warning("Could not refresh PRs for %s: %s", repo_name, e)

        # 4. Fetch recent commits
        commits = []
        try:
            commits = self.get_commits(project_id, repo_id, limit=200)
        except Exception as e:
            logger.warning("Could not refresh commits for %s: %s", repo_name, e)

        # 5. Save everything to SQLite cache
        if cache_db:
            try:
                cache_db.save_repository(project_id, target_repo)
                if branches:
                    cache_db.save_branches(repo_id, branches)
                if tags_filtered:
                    cache_db.save_tags(repo_id, tags_filtered)
                if commits:
                    cache_db.save_commits(repo_id, commits)
                if prs:
                    cache_db.save_pull_requests(repo_id, prs)
                logger.info("Successfully synced repository %s (%d tags, %d branches, %d commits, %d PRs) to cache",
                            repo_name, len(tags_filtered), len(branches), len(commits), len(prs))
            except Exception as db_err:
                logger.warning("Failed writing synced repo %s to database: %s", repo_name, db_err)

        return {
            "info": target_repo,
            "branches": branches,
            "tags": tags_filtered,
            "commits": commits,
            "prs": prs
        }

    def sync_commits(
        self,
        cache_db,
        project_id=None,
        filter_repos="",
        top=200,
        progress_callback=None,
        cancel_token=None,
        max_workers=6
    ):
        """
        Synchronizes recent Git commits across all enabled repositories into the SQLite cache.

        Args:
            cache_db: The database cache instance.
            project_id (str, optional): Project ID.
            filter_repos (str/list, optional): Repositories filter.
            top (int, optional): Max commits per repository. Defaults to 200.
            progress_callback (callable, optional): Callback with (percentage, message).
            cancel_token (callable/object, optional): Cancellation check.
            max_workers (int, optional): Thread pool size. Defaults to 6.

        Returns:
            dict: Summary with synced count, repos scanned, and errors.
        """
        if not cache_db:
            return {"synced": 0, "repos_scanned": 0, "errors": 0}

        proj = project_id or getattr(self, "project_id", "")
        summary = {"synced": 0, "repos_scanned": 0, "errors": 0}

        def _is_cancelled():
            if not cancel_token:
                return False
            if callable(cancel_token):
                return cancel_token()
            return getattr(cancel_token, "is_cancelled", lambda: False)()

        def _report(pct, msg):
            if progress_callback:
                try:
                    progress_callback(pct, msg)
                except Exception:
                    pass

        try:
            repos = self.get_repositories(proj)
            enabled = [r for r in repos if not self._should_skip_repo(r, filter_repos)]
            total = len(enabled)

            from concurrent.futures import ThreadPoolExecutor, as_completed

            def _fetch_repo_commits(repo):
                repo_id = repo["id"]
                repo_name = repo.get("name", "")
                try:
                    commits = self.get_commits(proj, repo_id, limit=top)
                    if commits:
                        cache_db.save_commits(repo_id, commits)
                        return (repo_name, len(commits), None)
                    return (repo_name, 0, None)
                except Exception as e:
                    return (repo_name, 0, e)

            if total > 0:
                with ThreadPoolExecutor(max_workers=min(max_workers, total)) as executor:
                    futures = {executor.submit(_fetch_repo_commits, r): r for r in enabled}
                    for idx, fut in enumerate(as_completed(futures)):
                        if _is_cancelled():
                            logger.info("Cancellation requested in sync_commits")
                            break
                        repo_name, count, err = fut.result()
                        summary["repos_scanned"] += 1
                        if err:
                            if is_connection_error(err):
                                raise AzureServerConnectionError(f"Lost connection to repository server: {err}", original_error=err) from err
                            logger.warning("Could not sync commits for %s: %s", repo_name, err)
                            summary["errors"] += 1
                        else:
                            summary["synced"] += count
                        pct = int(((idx + 1) / total) * 100)
                        _report(pct, f"Synced commits for {repo_name} ({idx + 1}/{total})...")
        except Exception as e:
            if is_connection_error(e):
                raise AzureServerConnectionError(f"Lost connection to repository server: {e}", original_error=e) from e
            logger.error("Error syncing repository commits: %s", e)
            summary["errors"] += 1

        logger.info("Git commits sync completed: %d commits across %d repositories (%d errors)",
                    summary["synced"], summary["repos_scanned"], summary["errors"])
        return summary



