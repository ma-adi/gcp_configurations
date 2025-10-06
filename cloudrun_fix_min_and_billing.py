#!/usr/bin/env python3
"""
cloudrun_fix_min_and_billing_with_csv.py

Script (no CLI) to:
- List Cloud Run services in a project/region
- Detect min-instances and request-based billing
- Report CSV
- Optionally update min=0 + request-based billing

CONFIG: edit variables below.
"""

import copy
import csv
import json
import os
import traceback
from datetime import datetime
from dotenv import load_dotenv

try:
    from google.auth import default
    from google.auth.transport.requests import AuthorizedSession
except Exception as e:
    print("ERROR: required Google libraries are missing:", e)
    raise



load_dotenv(override=True)

# ------------------------
# CONFIG
# ------------------------
PROJECT = os.getenv("PROJECT_ID")
APPLY = True
REGIONS = ['us-central1']
OUTPUT_CSV = "cloudrun_services_report.csv"

# Two-level control
UPDATION = True
TEST_MODE = True
TEST_INSTANCE_NAME = "travel-agent"

VERBOSE = True
BACKUP_DIR = "backups"
# ------------------------


def nested_get(d, *keys, default=None):
    cur = d
    for k in keys:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k, default)
        if cur is default:
            return default
    return cur


def get_authed_session():
    creds, _ = default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    return AuthorizedSession(creds)


def _get_gcloud_token():
    try:
        import subprocess
        tok = subprocess.check_output(["gcloud", "auth", "print-access-token"], stderr=subprocess.DEVNULL)
        return tok.decode().strip()
    except Exception:
        return None


def _call_services_with_bearer(bearer_token, project, region):
    import requests
    url = f"https://run.googleapis.com/v1/projects/{project}/locations/{region}/services"
    headers = {"Authorization": f"Bearer {bearer_token}"}
    r = requests.get(url, headers=headers, timeout=30)
    return r


def list_services_in_region_http(session, project, region):
    """List Cloud Run services in region (REST, handles `items` or `services`)."""
    base = f"https://run.googleapis.com/v1/projects/{project}/locations/{region}/services"
    out = []
    params = {}
    while True:
        resp = session.get(base, params=params)
        if resp.status_code != 200:
            print(f"Warning: failed listing services in {region}: {resp.status_code} {resp.text}")
            return out
        data = resp.json()
        items = data.get("services") or data.get("items") or []
        if VERBOSE and not items:
            snippet = str(data)[:1000]
            print(f"Debug: no services in {region}, snippet={snippet}")
            token = _get_gcloud_token()
            if token:
                r2 = _call_services_with_bearer(token, project, region)
                print(f"Fallback status: {r2.status_code}, snippet={str(r2.json())[:500]}")
        out.extend(items)
        token = data.get("nextPageToken")
        if not token:
            break
        params["pageToken"] = token
    return out


def list_revisions_in_region_http(session, project, region):
    """List revisions in region (pagination)."""
    base = f"https://run.googleapis.com/v1/projects/{project}/locations/{region}/revisions"
    out = []
    params = {}
    while True:
        resp = session.get(base, params=params)
        if resp.status_code != 200:
            return out
        data = resp.json()
        items = data.get("revisions") or data.get("items") or []
        out.extend(items)
        token = data.get("nextPageToken")
        if not token:
            break
        params["pageToken"] = token
    return out


def inspect_service_effective_config(svc, revisions_by_name):
    """
    Return effective min_scale and request_billing.
    Checks service.metadata, traffic revisions, and spec.template.
    """
    def read_ann(obj):
        ann = nested_get(obj, "spec", "template", "metadata", "annotations", default={})
        if not ann:
            ann = nested_get(obj, "metadata", "annotations", default={})
        return ann or {}

    # 0) Service-level minScale (Knative/Cloud Run-on-GKE)
    svc_meta_ann = nested_get(svc, "metadata", "annotations", default={}) or {}
    svc_run_min = svc_meta_ann.get("run.googleapis.com/minScale")
    svc_cpu_throttle = svc_meta_ann.get("run.googleapis.com/cpu-throttling")
    if svc_run_min is not None:
        try:
            min_val = int(svc_run_min)
        except:
            min_val = 0
        return {
            "min_scale": min_val,
            "request_billing": str(svc_cpu_throttle).lower() == "true",
            "cpu_throttling_annotation": svc_cpu_throttle,
            "source": "service-metadata",
            "revision_names": [],
        }

    # 1) Revisions referenced in traffic
    traffic = nested_get(svc, "status", "traffic", default=[]) or []
    revs_to_check = []
    for t in traffic:
        rev_name = t.get("revisionName")
        if rev_name:
            revs_to_check.append((rev_name, t.get("percent", 0)))

    min_values = []
    request_flags = []
    for rev_name, pct in revs_to_check:
        rev = revisions_by_name.get(rev_name)
        if not rev:
            continue
        ann = read_ann(rev)
        min_raw = ann.get("autoscaling.knative.dev/minScale")
        try:
            min_val = int(min_raw) if min_raw else 0
        except:
            min_val = 0
        min_values.append(min_val)
        request_flags.append(str(ann.get("run.googleapis.com/cpu-throttling")).lower() == "true")

    if min_values:
        return {
            "min_scale": max(min_values),
            "request_billing": any(request_flags),
            "cpu_throttling_annotation": None,
            "source": "revision",
            "revision_names": [r[0] for r in revs_to_check],
        }

    # 2) Service template
    svc_ann = read_ann(svc)
    min_raw = svc_ann.get("autoscaling.knative.dev/minScale")
    try:
        min_val = int(min_raw) if min_raw else 0
    except:
        min_val = 0
    cpu_throttle = svc_ann.get("run.googleapis.com/cpu-throttling")
    return {
        "min_scale": min_val,
        "request_billing": str(cpu_throttle).lower() == "true",
        "cpu_throttling_annotation": cpu_throttle,
        "source": "template",
        "revision_names": [],
    }


def prepare_updated_service(svc):
    svc2 = copy.deepcopy(svc)
    # Service metadata
    meta_ann = svc2.setdefault("metadata", {}).setdefault("annotations", {})
    meta_ann["run.googleapis.com/minScale"] = "0"
    # Template annotations
    tmpl_meta = svc2.setdefault("spec", {}).setdefault("template", {}).setdefault("metadata", {})
    ann = tmpl_meta.setdefault("annotations", {})
    ann["autoscaling.knative.dev/minScale"] = "0"
    ann["run.googleapis.com/cpu-throttling"] = "true"
    return svc2


def replace_service_http(session, full_name, svc_body):
    url = f"https://run.googleapis.com/v1/{full_name}"
    resp = session.put(url, json=svc_body)
    if resp.status_code >= 400:
        raise RuntimeError(f"Failed to replace service {full_name}: {resp.status_code} {resp.text}")
    return resp.json()


def matches_test_instance(svc_name, region, test_name):
    if not test_name:
        return False
    if "@" in test_name:
        t_svc, t_region = test_name.split("@", 1)
        return svc_name == t_svc and region == t_region
    else:
        return svc_name == test_name


def write_csv(output_path, rows, headers):
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=headers)
        writer.writeheader()
        for r in rows:
            writer.writerow(r)


def backup_service_json(svc, region):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    name = nested_get(svc, "metadata", "name") or "unknown"
    ts = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    path = os.path.join(BACKUP_DIR, f"{name}-{region}-{ts}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(svc, f, indent=2)
    if VERBOSE:
        print(f"Backed up {name}@{region} to {path}")


def main():
    if not PROJECT:
        raise SystemExit("Please set PROJECT")

    print(f"Starting run at {datetime.utcnow().isoformat()}Z")
    print(f"PROJECT={PROJECT}, APPLY={APPLY}, REGIONS={REGIONS}, OUTPUT_CSV={OUTPUT_CSV}")
    print(f"UPDATION={UPDATION}, TEST_MODE={TEST_MODE}, TEST_INSTANCE_NAME='{TEST_INSTANCE_NAME}'")

    session = get_authed_session()
    creds, _ = default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    cred_info = getattr(creds, "service_account_email", None) or getattr(creds, "client_email", None) or creds.__class__.__name__
    print(f"Using credentials: {cred_info}")

    regions = REGIONS or []
    all_rows = []
    to_update = []

    for region in regions:
        print(f"=== region {region} ===")
        svcs = list_services_in_region_http(session, PROJECT, region)
        if not svcs:
            print(f"no services in {region}")
            continue
        revisions = list_revisions_in_region_http(session, PROJECT, region)
        revisions_by_name = { rev.get("metadata", {}).get("name"): rev for rev in revisions }
        for svc in svcs:
            svc_name = nested_get(svc, "metadata", "name") or "<unknown>"
            full_name = f"projects/{PROJECT}/locations/{region}/services/{svc_name}"
            info = inspect_service_effective_config(svc, revisions_by_name)
            candidate = info["min_scale"] > 0 and not info["request_billing"]
            row = {
                "project": PROJECT,
                "region": region,
                "service_name": svc_name,
                "full_name": full_name,
                "min_scale": info["min_scale"],
                "cpu_throttling_annotation": info.get("cpu_throttling_annotation"),
                "request_billing": info["request_billing"],
                "candidate_to_update": candidate,
                "config_source": info["source"],
                "revision_names": ",".join(info.get("revision_names") or []),
            }
            all_rows.append(row)
            print(f"Service: {svc_name}  min={info['min_scale']}  request_billing={info['request_billing']}  candidate={candidate}")
            if candidate:
                to_update.append((region, svc_name, full_name, svc))

    headers = ["project","region","service_name","full_name","min_scale","cpu_throttling_annotation","request_billing","candidate_to_update","config_source","revision_names"]
    print(f"Writing CSV report to {OUTPUT_CSV} ({len(all_rows)} rows)")
    write_csv(OUTPUT_CSV, all_rows, headers)

    if not to_update:
        print("No candidates found for update. Exiting.")
        return

    print(f"Candidates to change: {len(to_update)}")
    for region, name, full, svc in to_update:
        print(f"  - {name} @ {region}")

    if not APPLY:
        print("APPLY=False — dry run only")
        return
    if not UPDATION:
        print("UPDATION=False — skipping updates")
        return

    for region, name, full_name, svc in to_update:
        if TEST_MODE and not matches_test_instance(name, region, TEST_INSTANCE_NAME):
            print(f"Skipping {name}@{region} due to TEST_MODE")
            continue
        backup_service_json(svc, region)
        print(f"Updating {name}@{region} ...")
        updated = prepare_updated_service(svc)
        try:
            op = replace_service_http(session, full_name, updated)
            op_id = nested_get(op, "metadata", "name") or op.get("name") or str(op)
            print(f"Update returned: {op_id}")
        except Exception as e:
            print(f"ERROR updating {name}: {e}")
            traceback.print_exc()

    print("Update run complete.")


if __name__ == "__main__":
    main()
