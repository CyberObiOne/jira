"""Delete attachments from issues in selected projects without deleting issues."""

import csv
import logging
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from threading import Event

from RestoreAndDelete import CleanupError, OUTPUT_DIR, client_from_env


PROJECT_KEYS = ["APIIO", "COSP"]
APPLY = True
MAX_WORKERS = 5
FIELDS = "project,attachment"
logger = logging.getLogger(__name__)


def numeric_id(value):
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        raise CleanupError("Invalid Jira ID; stopping.")
    return value


def validate_keys(keys):
    if not keys or any(
        not isinstance(key, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key)
        for key in keys
    ) or len(keys) != len(set(keys)):
        raise CleanupError("PROJECT_KEYS must contain unique uppercase Jira project keys.")
    return keys


def validate_issue(issue, keys):
    try:
        numeric_id(issue["id"])
        fields = issue["fields"]
        if fields["project"]["key"] not in keys:
            raise CleanupError("Issue outside selected projects; stopping.")
        if not issue["key"] or not isinstance(fields["attachment"], list):
            raise CleanupError("Missing issue key or attachment list.")
        for attachment in fields["attachment"]:
            numeric_id(attachment["id"])
    except (KeyError, TypeError) as exc:
        raise CleanupError("Incomplete Jira issue response; stopping.") from exc
    return issue


def fetch_issues(client, keys):
    issues = []
    seen_ids = set()
    seen_tokens = set()
    params = {
        "jql": "project in (" + ",".join(f'"{key}"' for key in keys) + ") ORDER BY key",
        "fields": FIELDS, "maxResults": 100, "failFast": "true",
    }
    while True:
        page = client.request("GET", "/search/jql", params)
        if page.get("warnings") or page.get("warningMessages"):
            raise CleanupError("Jira search returned warnings; results may be incomplete.")
        if not isinstance(page.get("issues"), list):
            raise CleanupError("Invalid issue search page.")
        for issue in page["issues"]:
            validate_issue(issue, keys)
            if issue["id"] in seen_ids:
                raise CleanupError("Duplicate issue in search; stopping.")
            seen_ids.add(issue["id"])
            issues.append(issue)
        token = page.get("nextPageToken")
        if not token:
            if page.get("isLast") is False:
                raise CleanupError("Search continuation token is missing.")
            return issues
        if not isinstance(token, str) or token in seen_tokens:
            raise CleanupError("Invalid or repeated search continuation token.")
        seen_tokens.add(token)
        params = dict(params, nextPageToken=token)


def build_plan(issues):
    return [
        (issue, attachment)
        for issue in issues
        for attachment in issue["fields"]["attachment"]
    ]


def fresh_issue(client, issue, keys):
    current = validate_issue(
        client.request("GET", f"/issue/{issue['id']}", {"fields": FIELDS}), keys,
    )
    if (
        current["id"] != issue["id"]
        or current["fields"]["project"]["key"] != issue["fields"]["project"]["key"]
    ):
        raise CleanupError(f"{issue['key']}: issue or project changed; stopping.")
    return current


def save_plan(plan, output_dir):
    path = output_dir / (
        "jira_attachment_cleanup_plan_"
        + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + ".csv"
    )
    with path.open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["action", "issue_id", "issue_key", "attachment_id"])
        for issue, attachment in plan:
            writer.writerow([
                "DELETE_ATTACHMENT", issue["id"], issue["key"], attachment["id"],
            ])
    return path


def run_workers(executor, items, action, stop, max_workers):
    def execute(item):
        if stop.is_set():
            return
        try:
            action(item)
        except Exception:
            stop.set()
            logger.exception("Worker failed; stopping further operations.")
            raise

    iterator = iter(items)
    while True:
        batch = []
        for _ in range(max_workers):
            try:
                batch.append(next(iterator))
            except StopIteration:
                break
        if not batch:
            return
        futures = []
        try:
            for item in batch:
                futures.append(executor.submit(execute, item))
            for future in as_completed(futures):
                future.result()
        except BaseException:
            stop.set()
            for future in futures:
                future.cancel()
            raise


def execute_plan(client, keys, attachments, max_workers):
    stop = Event()

    def delete_attachments(group):
        issue, planned = group
        for attachment in planned:
            if stop.is_set():
                return
            current = fresh_issue(client, issue, keys)
            if attachment["id"] not in {a["id"] for a in current["fields"]["attachment"]}:
                raise CleanupError(f"{issue['key']}: attachment list changed; stopping.")
            if stop.is_set():
                return
            logger.warning("DELETING ATTACHMENT %s ON %s", attachment["id"], issue["key"])
            client.request("DELETE", f"/attachment/{attachment['id']}", expected=204)
            logger.warning("DELETED ATTACHMENT %s ON %s", attachment["id"], issue["key"])

    grouped = {}
    for issue, attachment in attachments:
        if issue["id"] not in grouped:
            grouped[issue["id"]] = (issue, [])
        grouped[issue["id"]][1].append(attachment)
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="jira-cleanup") as executor:
        run_workers(executor, grouped.values(), delete_attachments, stop, max_workers)


def run_cleanup(
    client, keys, apply=False, output_dir=OUTPUT_DIR, confirm=input, max_workers=MAX_WORKERS,
):
    if isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers < 1:
        raise CleanupError("MAX_WORKERS must be a positive integer.")
    keys = validate_keys(keys)
    client.authenticate()
    for key in keys:
        project = client.request("GET", f"/project/{key}")
        if project.get("key") != key or project.get("archived") or project.get("deleted"):
            raise CleanupError(f"{key}: project must be accessible and live.")
        permissions = client.request(
            "GET", "/mypermissions",
            {"projectKey": key, "permissions": "BROWSE_PROJECTS,DELETE_ALL_ATTACHMENTS"},
        ).get("permissions", {})
        for permission in ("BROWSE_PROJECTS", "DELETE_ALL_ATTACHMENTS"):
            if permissions.get(permission, {}).get("havePermission") is not True:
                raise CleanupError(f"{key}: missing {permission} permission.")
    plan = build_plan(fetch_issues(client, keys))
    report = save_plan(plan, output_dir)
    logger.info(
        "Projects: %s; attachments to delete: %s; report: %s",
        ", ".join(keys), len(plan), report,
    )
    if not apply:
        logger.info("DRY-RUN: nothing changed. Review the report before setting APPLY=True.")
        return
    if not plan:
        logger.info("No eligible actions.")
        return
    phrase = (
        f"DELETE {len(plan)} ATTACHMENTS "
        f"IN {','.join(keys)} ON {client.base_url}"
    )
    logger.warning("PERMANENT deletion: attachments cannot be restored from a recycle bin.")
    if confirm(f"Type exactly '{phrase}' to continue: ").strip() != phrase:
        raise CleanupError("Confirmation did not match; nothing changed.")
    logger.info("Executing with MAX_WORKERS=%s", max_workers)
    execute_plan(client, keys, plan, max_workers)


def main():
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(OUTPUT_DIR / "jira_attachment_cleanup.log", encoding="utf-8"),
        ],
    )
    try:
        run_cleanup(client_from_env(), PROJECT_KEYS, APPLY, max_workers=MAX_WORKERS)
    except (CleanupError, OSError, ValueError, EOFError) as exc:
        logger.error(
            "%s Run stopped; earlier actions are not rolled back. "
            "Check Jira and the log before retrying.", exc,
        )
        return 1
    except KeyboardInterrupt:
        logger.error("Interrupted; check Jira if a write was in progress.")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
