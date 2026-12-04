#!/usr/bin/env python3
"""Copy Assets attribute "Site" to "Site (New)" for object type 64.

Dry-run is default. Set APPLY = True (or pass --apply) to write changes.
Credentials are read from ../.env (JIRA_BASE_URL, JIRA_USERNAME, JIRA_API_TOKEN).
"""

from __future__ import annotations

import argparse
import csv
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import requests
from requests.auth import HTTPBasicAuth


SOURCE_OBJECT_TYPE_ID = "134"  # object-schema/15?typeId=134
TARGET_OBJECT_TYPE_ID = "64"   # object-schema/9?typeId=64
LOCATION_OBJECT_TYPE_ID = "209"  # object-schema/9?typeId=209
SOURCE_ATTRIBUTE_NAME = "Site"
TARGET_ATTRIBUTE_NAME = "Site (New)"
APPLY = True  # ❗ CHANGE TO True TO APPLY UPDATES

# Same workspace values already used across existing scripts in ./Assets
DEFAULT_CLOUD_ID = "DEFAULT_CLOUD_ID "
DEFAULT_WORKSPACE_ID = "DEFAULT_WORKSPACE_ID"

REQUEST_TIMEOUT = 60
MAX_RETRIES = 5
# Some Assets tenants ignore startAt and always return up to 25 objects per AQL query.
AQL_FETCH_LIMIT = 25
OBJECT_ID_MAX = 2_000_000
INITIAL_BUCKET_SIZE = 20_000
RANGE_COUNT_WORKERS = 8
RANGE_FETCH_WORKERS = 8
UPDATE_WORKERS = 10


def normalize_name(value: str) -> str:
    return " ".join(str(value).strip().casefold().split())


def load_dotenv(dotenv_path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not dotenv_path.exists():
        return result
    for line in dotenv_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        result[key.strip()] = value.strip()
    return result


def get_setting(key: str, env_file: dict[str, str], default: str = "") -> str:
    value = os.environ.get(key)
    if value is not None and value.strip():
        return value.strip()
    return env_file.get(key, default).strip()


def as_objects(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("objectEntries", "values", "objects", "results", "entries"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def request_with_retry(
    session: requests.Session, method: str, url: str, json_payload: dict[str, Any] | None = None
) -> requests.Response:
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = session.request(method, url, json=json_payload, timeout=REQUEST_TIMEOUT)
        except (requests.Timeout, requests.ConnectionError):
            if attempt == MAX_RETRIES:
                raise
            time.sleep(attempt * 2)
            continue

        if response.status_code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
            retry_after = response.headers.get("Retry-After", "")
            delay = int(retry_after) if retry_after.isdigit() else attempt * 2
            time.sleep(delay)
            continue

        return response

    raise RuntimeError(f"Request failed after retries: {method} {url}")


def assert_ok(response: requests.Response, context: str) -> None:
    if response.status_code < 400:
        return
    snippet = (response.text or "").strip().replace("\n", " ")
    if len(snippet) > 400:
        snippet = snippet[:400] + "..."
    raise RuntimeError(f"{context} failed ({response.status_code}): {snippet}")


def get_total_count_for_aql(session: requests.Session, base_url: str, aql: str) -> int:
    response = request_with_retry(
        session, "POST", f"{base_url}/object/aql/totalcount", {"qlQuery": aql}
    )
    assert_ok(response, f"AQL totalcount {aql!r}")
    data = response.json()
    if isinstance(data, dict):
        data = next((data.get(key) for key in ("totalCount", "total", "count") if key in data), None)
    if isinstance(data, bool) or data is None:
        raise ValueError(f"Invalid total count for {aql!r}: {data!r}")
    count = int(data)
    if count < 0:
        raise ValueError(f"Negative total count for {aql!r}: {count}")
    return count


def fetch_all_by_aql(session: requests.Session, base_url: str, aql: str) -> list[dict[str, Any]]:
    expected = get_total_count_for_aql(session, base_url, aql)
    if expected == 0:
        return []

    upper = OBJECT_ID_MAX
    while True:
        bounded = get_total_count_for_aql(
            session, base_url, f"{aql} AND objectId >= 1 AND objectId <= {upper}"
        )
        if bounded == expected:
            break
        if bounded > expected:
            raise RuntimeError(f"Inconsistent AQL counts for {aql!r}")
        upper *= 2

    pending: list[tuple[int, int]] = [
        (start, min(start + INITIAL_BUCKET_SIZE - 1, upper))
        for start in range(1, upper + 1, INITIAL_BUCKET_SIZE)
    ]
    safe_ranges: list[tuple[int, int, int]] = []
    with ThreadPoolExecutor(max_workers=RANGE_COUNT_WORKERS) as executor:
        while pending:
            futures = {
                executor.submit(
                    get_total_count_for_aql,
                    session,
                    base_url,
                    f"{aql} AND objectId >= {start} AND objectId <= {end}",
                ): (start, end)
                for start, end in pending
            }
            pending = []
            for future in as_completed(futures):
                start, end = futures[future]
                count = future.result()
                if count == 0:
                    continue
                if count <= AQL_FETCH_LIMIT:
                    safe_ranges.append((start, end, count))
                    continue
                if start == end:
                    raise RuntimeError(f"Cannot split overflowing objectId range {start}-{end} for {aql!r}")
                mid = (start + end) // 2
                pending.append((start, mid))
                pending.append((mid + 1, end))

    if sum(count for _, _, count in safe_ranges) != expected:
        raise RuntimeError(f"Range counts do not match expected total for {aql!r}")

    by_id: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=RANGE_FETCH_WORKERS) as executor:
        futures = {
            executor.submit(
                request_with_retry,
                session,
                "POST",
                f"{base_url}/object/aql",
                {
                    "qlQuery": f"{aql} AND objectId >= {start} AND objectId <= {end}",
                    "includeAttributes": True,
                    "maxResults": AQL_FETCH_LIMIT,
                },
            ): (start, end, count)
            for start, end, count in safe_ranges
        }
        for future in as_completed(futures):
            start, end, count = futures[future]
            response = future.result()
            range_aql = f"{aql} AND objectId >= {start} AND objectId <= {end}"
            assert_ok(response, f"AQL query {range_aql!r}")
            batch = as_objects(response.json())
            ids = [str(obj.get("id", "")).strip() for obj in batch]
            if (
                len(batch) != count
                or len(set(ids)) != count
                or any(not item.isdigit() or not start <= int(item) <= end for item in ids)
            ):
                raise RuntimeError(f"Incomplete/invalid AQL response for range {start}-{end}")
            for obj in batch:
                object_id = str(obj.get("id", "")).strip()
                if object_id in by_id:
                    raise RuntimeError(f"Duplicate object in merged results: {object_id}")
                by_id[object_id] = obj

    if len(by_id) != expected:
        raise RuntimeError(f"Collected {len(by_id)} objects, expected {expected} for {aql!r}")

    return sorted(by_id.values(), key=lambda item: int(str(item.get("id", "0"))))


def fetch_object_type_attributes(
    session: requests.Session, base_url: str, object_type_id: str
) -> list[dict[str, Any]]:
    response = request_with_retry(session, "GET", f"{base_url}/objecttype/{object_type_id}/attributes")
    assert_ok(response, f"Loading attributes for object type {object_type_id}")
    return as_objects(response.json())


def find_attribute_definition(
    attributes: list[dict[str, Any]], attribute_name: str
) -> dict[str, Any] | None:
    target = normalize_name(attribute_name)
    for attr in attributes:
        name = str(attr.get("name", "")).strip()
        if normalize_name(name) == target:
            return attr
    return None


def get_attribute_values(
    obj: dict[str, Any],
    attribute_name: str | None = None,
    attribute_id: str | None = None,
) -> list[dict[str, Any]]:
    target = normalize_name(attribute_name) if attribute_name else ""
    target_attr_id = str(attribute_id or "").strip()
    for attr in obj.get("attributes", []):
        ota = attr.get("objectTypeAttribute") or {}
        name = str(ota.get("name", "")).strip()
        attr_id = str(
            attr.get("objectTypeAttributeId")
            or ota.get("id")
            or ota.get("objectTypeAttributeId")
            or ""
        ).strip()
        by_id = bool(target_attr_id and attr_id == target_attr_id)
        by_name = bool(target and normalize_name(name) == target)
        if by_id or by_name:
            values = attr.get("objectAttributeValues", [])
            if isinstance(values, list):
                return [value for value in values if isinstance(value, dict)]
            return []
    return []


def get_object_name(obj: dict[str, Any]) -> str:
    label = str(obj.get("label", "")).strip()
    if label:
        return label
    values = get_attribute_values(obj, "Name")
    for value in values:
        text = str(value.get("value", "")).strip()
        if text:
            return text
    return ""


def extract_reference_names(values: list[dict[str, Any]]) -> list[str]:
    result: list[str] = []
    for value in values:
        ref = value.get("referencedObject") or {}
        for candidate in (
            ref.get("label"),
            ref.get("name"),
            value.get("displayValue"),
            value.get("searchValue"),
            value.get("value"),
        ):
            if candidate is None:
                continue
            text = str(candidate).strip()
            if text:
                result.append(text)
                break
    deduped: list[str] = []
    seen: set[str] = set()
    for item in result:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return deduped


def extract_reference_ids(values: list[dict[str, Any]]) -> list[str]:
    result: list[str] = []
    for value in values:
        ref = value.get("referencedObject") or {}
        for candidate in (ref.get("id"), ref.get("objectId"), value.get("value")):
            if candidate is None:
                continue
            text = str(candidate).strip()
            if text.isdigit():
                result.append(text)
                break
    deduped: list[str] = []
    seen: set[str] = set()
    for item in result:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return deduped


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Force apply updates")
    parser.add_argument(
        "--report",
        default="site_to_site_new_report.csv",
        help="Output CSV report path (default: site_to_site_new_report.csv)",
    )
    args = parser.parse_args()

    root = Path(__file__).resolve().parents[1]
    env_file = load_dotenv(root / ".env")

    jira_base_url = get_setting("JIRA_BASE_URL", env_file).rstrip("/")
    jira_username = get_setting("JIRA_USERNAME", env_file)
    jira_api_token = get_setting("JIRA_API_TOKEN", env_file)

    if not jira_base_url or not jira_username or not jira_api_token:
        raise ValueError("Missing JIRA_BASE_URL/JIRA_USERNAME/JIRA_API_TOKEN in environment or .env")

    cloud_id = get_setting("ASSETS_CLOUD_ID", env_file, DEFAULT_CLOUD_ID)
    workspace_id = get_setting("ASSETS_WORKSPACE_ID", env_file, DEFAULT_WORKSPACE_ID)
    assets_base_url = (
        f"https://api.atlassian.com/ex/jira/{cloud_id}/jsm/assets/workspace/{workspace_id}/v1"
    )

    session = requests.Session()
    session.auth = HTTPBasicAuth(jira_username, jira_api_token)
    session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})

    target_attributes = fetch_object_type_attributes(session, assets_base_url, TARGET_OBJECT_TYPE_ID)
    source_attr = find_attribute_definition(target_attributes, SOURCE_ATTRIBUTE_NAME)
    target_attr = find_attribute_definition(target_attributes, TARGET_ATTRIBUTE_NAME)
    if source_attr is None:
        available = ", ".join(sorted(str(attr.get("name", "")).strip() for attr in target_attributes))
        raise ValueError(
            f"Attribute {SOURCE_ATTRIBUTE_NAME!r} not found on object type {TARGET_OBJECT_TYPE_ID}. "
            f"Available attributes: {available}"
        )
    if target_attr is None:
        available = ", ".join(sorted(str(attr.get("name", "")).strip() for attr in target_attributes))
        raise ValueError(
            f"Attribute {TARGET_ATTRIBUTE_NAME!r} not found on object type {TARGET_OBJECT_TYPE_ID}. "
            f"Available attributes: {available}"
        )
    target_attr_id = str(target_attr.get("id") or "")
    if not target_attr_id:
        raise ValueError(f"Attribute {TARGET_ATTRIBUTE_NAME!r} has no id")
    source_attr_id = str(source_attr.get("id") or "")
    if not source_attr_id:
        raise ValueError(f"Attribute {SOURCE_ATTRIBUTE_NAME!r} has no id")

    source_sites = fetch_all_by_aql(session, assets_base_url, f"objectTypeId = {SOURCE_OBJECT_TYPE_ID}")
    source_names = {get_object_name(obj) for obj in source_sites if get_object_name(obj)}

    locations = fetch_all_by_aql(session, assets_base_url, f"objectTypeId = {LOCATION_OBJECT_TYPE_ID}")
    location_by_name: dict[str, dict[str, Any]] = {}
    duplicate_location_names: set[str] = set()
    for location in locations:
        name = get_object_name(location)
        if not name:
            continue
        if name in location_by_name:
            duplicate_location_names.add(name)
            continue
        location_by_name[name] = location

    targets = fetch_all_by_aql(session, assets_base_url, f"objectTypeId = {TARGET_OBJECT_TYPE_ID}")

    report_rows: list[dict[str, str]] = []
    pending_updates: list[tuple[int, str, dict[str, Any]]] = []
    missing_location_names: set[str] = set()
    missing_source_names: set[str] = set()

    apply_updates = APPLY or args.apply
    mode = "APPLY" if apply_updates else "DRY_RUN"
    print(f"Mode: {mode}")
    print(f"Targets: {len(targets)} | Source sites: {len(source_sites)} | Locations: {len(locations)}")

    for obj in targets:
        object_id = str(obj.get("id", "")).strip()
        object_key = str(obj.get("objectKey", "")).strip()
        object_label = str(obj.get("label", "")).strip()

        source_values = get_attribute_values(
            obj,
            attribute_name=SOURCE_ATTRIBUTE_NAME,
            attribute_id=source_attr_id,
        )
        source_site_names = extract_reference_names(source_values)
        site_name = source_site_names[0] if source_site_names else ""
        current_target_values = get_attribute_values(
            obj,
            attribute_name=TARGET_ATTRIBUTE_NAME,
            attribute_id=target_attr_id,
        )
        current_target_ids = extract_reference_ids(current_target_values)
        current_target_names = extract_reference_names(current_target_values)
        current_target_names_normalized = {
            normalize_name(name) for name in current_target_names if name.strip()
        }

        action = "skip-empty-source"
        reason = ""
        mapped_location_id = ""
        mapped_location_label = ""

        if not site_name:
            reason = "Site is empty"
        elif site_name in duplicate_location_names:
            action = "skip-duplicate-location-name"
            reason = f"Multiple location objects named {site_name!r}"
            missing_location_names.add(site_name)
        else:
            location = location_by_name.get(site_name)
            if location is None:
                action = "skip-location-not-found"
                reason = f"No location in type {LOCATION_OBJECT_TYPE_ID} named {site_name!r}"
                missing_location_names.add(site_name)
            else:
                mapped_location_id = str(location.get("id", "")).strip()
                mapped_location_label = str(location.get("label", "")).strip()
                if site_name not in source_names:
                    missing_source_names.add(site_name)
                    action = "skip-source-not-found"
                    reason = f"No source object in type {SOURCE_OBJECT_TYPE_ID} named {site_name!r}"
                elif current_target_ids == [mapped_location_id]:
                    action = "skip-already-set"
                    reason = "Site (New) already set"
                elif normalize_name(site_name) in current_target_names_normalized:
                    action = "skip-already-set-by-name"
                    reason = "Site (New) already set to the same location name"
                else:
                    payload = {
                        "objectTypeId": TARGET_OBJECT_TYPE_ID,
                        "attributes": [
                            {
                                "objectTypeAttributeId": target_attr_id,
                                "objectAttributeValues": [{"value": mapped_location_id}],
                            }
                        ],
                    }
                    if apply_updates:
                        action = "pending-update"
                        pending_updates.append((len(report_rows), object_id, payload))
                    else:
                        action = "dry-run-update"

        report_rows.append(
            {
                "target_object_id": object_id,
                "target_object_key": object_key,
                "target_label": object_label,
                "site_name": site_name,
                "mapped_location_id": mapped_location_id,
                "mapped_location_label": mapped_location_label,
                "current_site_new_ids": ";".join(current_target_ids),
                "action": action,
                "reason": reason,
            }
        )

    if apply_updates and pending_updates:
        with ThreadPoolExecutor(max_workers=UPDATE_WORKERS) as executor:
            futures = {
                executor.submit(
                    request_with_retry,
                    session,
                    "PUT",
                    f"{assets_base_url}/object/{object_id}",
                    payload,
                ): row_index
                for row_index, object_id, payload in pending_updates
            }
            for future in as_completed(futures):
                row_index = futures[future]
                response = future.result()
                if response.status_code < 400:
                    report_rows[row_index]["action"] = "updated"
                    report_rows[row_index]["reason"] = ""
                else:
                    report_rows[row_index]["action"] = "error"
                    snippet = (response.text or "").strip().replace("\n", " ")
                    report_rows[row_index]["reason"] = f"HTTP {response.status_code}: {snippet[:200]}"

    summary: dict[str, int] = {}
    for row in report_rows:
        action_name = row["action"]
        summary[action_name] = summary.get(action_name, 0) + 1

    report_path = Path(args.report)
    if not report_path.is_absolute():
        report_path = Path(__file__).resolve().parent / report_path

    with report_path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=[
                "target_object_id",
                "target_object_key",
                "target_label",
                "site_name",
                "mapped_location_id",
                "mapped_location_label",
                "current_site_new_ids",
                "action",
                "reason",
            ],
        )
        writer.writeheader()
        writer.writerows(report_rows)

    print("")
    print("Summary:")
    for action_name in sorted(summary):
        print(f"  {action_name}: {summary[action_name]}")
    print(f"Report: {report_path}")
    if missing_location_names:
        print(
            f"Missing/ambiguous location names ({len(missing_location_names)}): "
            + ", ".join(sorted(missing_location_names))
        )
    if missing_source_names:
        print(
            f"Missing in source type {SOURCE_OBJECT_TYPE_ID} ({len(missing_source_names)}): "
            + ", ".join(sorted(missing_source_names))
        )


if __name__ == "__main__":
    main()
