#!/usr/bin/env python3
"""
cloudrun_fix_min_and_billing_with_csv.py

This script (no CLI version):
- Lists Cloud Run services in a project and regions using direct REST calls (AuthorizedSession)
- Inspects each service for `autoscaling.knative.dev/minScale` and `run.googleapis.com/cpu-throttling`
- Saves a CSV report of all services and whether they are candidates for update
- Optionally updates services that have min>0 AND are not using request-based billing

This version fixes an issue where the Cloud Run REST list endpoint sometimes returns
service resources under the key `items` (Knative-style) instead of `services` (Cloud Run
fully-managed). The listing function now accepts both and will properly detect services
returned in either shape.

CONFIG: Edit the variables in the CONFIG block below. This script does NOT read CLI args.

CONFIG variables (edit before running):
    PROJECT = "gke-elastic-394012"    # <-- set to your project id
    APPLY = False
    REGIONS = ['us-central1']          # limit to specific regions for faster runs, or None for all
    OUTPUT_CSV = "cloudrun_services_report.csv"

    # Two-level control
    UPDATION = False
    TEST_MODE = True
    TEST_INSTANCE_NAME = "travel-agent"

DEBUGGING / TROUBLESHOOTING TIPS:
- The script now prints which credentials are used and includes a fallback check using
  `gcloud auth print-access-token` to help compare credential scopes.

Run:
  edit the CONFIG variables in this file, then:
  python cloudrun_fix_min_and_billing_with_csv.py

"""

import copy
import csv
import os
import traceback
from datetime import datetime
import os
from dotenv import load_dotenv


load_dotenv(override= True)

try:
    from google.auth import default
    from google.auth.transport.requests import AuthorizedSession
    # googleapiclient imports kept but not required for listing; ok if present
    from googleapiclient import discovery
    from googleapiclient.errors import HttpError
except Exception as e:
    print("ERROR: required Google libraries are not installed or not importable:", e)
    print("Install required packages with pip (recommended in a virtualenv):")
    print("  python3 -m pip install --upgrade pip")
    print("  python3 -m pip install google-auth google-auth-httplib2 google-api-python-client")
    raise

# ------------------------
# CONFIG: set these values directly in the file
# ------------------------
PROJECT = os.getenv('PROJECT_ID')  # <-- EDIT: required
APPLY = False
REGIONS = ['us-central1']
OUTPUT_CSV = "cloudrun_services_report.csv"

# Two-level control
UPDATION = False
TEST_MODE = True
TEST_INSTANCE_NAME = "travel-agent"

# Debug flag
VERBOSE = True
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
    session = AuthorizedSession(creds)
    return session


def find_locations_http(session, project):
    base = f"https://run.googleapis.com/v1/projects/{project}/locations"
    locs = []
    params = {}
    while True:
        resp = session.get(base, params=params)
        if resp.status_code == 403:
            print(f"Warning: permission denied listing locations for project {project}: {resp.status_code} {resp.text}")
            return locs
        if resp.status_code != 200:
            print(f"Warning: failed to list locations for project {project}: {resp.status_code} {resp.text}")
            return locs
        data = resp.json()
        for L in data.get("locations", []):
            name = L.get("name", "")
            region = name.split("/")[-1] if name else None
            if region:
                locs.append(region)
        token = data.get("nextPageToken")
        if not token:
            break
        params["pageToken"] = token
    return locs


def _call_services_with_bearer(bearer_token, project, region):
    """Helper: call the services REST endpoint using an explicit bearer token (for fallback/debug)."""
    import requests
    url = f"https://run.googleapis.com/v1/projects/{project}/locations/{region}/services"
    headers = {"Authorization": f"Bearer {bearer_token}"}
    r = requests.get(url, headers=headers, timeout=30)
    return r


def _get_gcloud_token():
    """Try to get an access token from gcloud. Returns token or None."""
    try:
        import subprocess
        tok = subprocess.check_output(["gcloud", "auth", "print-access-token"], stderr=subprocess.DEVNULL)
        return tok.decode().strip()
    except Exception:
        return None


def list_services_in_region_http(session, project, region):
    """List services in a given region using REST and pagination.

    The Cloud Run REST API may return resources under the key `services` (Cloud Run fully-managed)
    or `items` (Knative/Serving-style). We detect both and return a unified list.

    On unexpected empty results the function emits a debug snippet and attempts a fallback call using
    `gcloud`'s access token if available to help identify credential differences.
    """
    base = f"https://run.googleapis.com/v1/projects/{project}/locations/{region}/services"
    out = []
    params = {}
    while True:
        resp = session.get(base, params=params)
        # handle common errors gracefully
        if resp.status_code == 404:
            if VERBOSE:
                print(f"HTTP 404 listing services in {region}: {resp.text}")
            return out
        if resp.status_code == 403:
            print(f"Warning: permission denied listing services in {region} for project {project}: {resp.status_code} {resp.text}")
            return out
        if resp.status_code != 200:
            print(f"Warning: failed to list services in {region} for project {project}: {resp.status_code} {resp.text}")
            return out
        try:
            data = resp.json()
        except Exception:
            print(f"Warning: got non-JSON response listing services in {region}: {resp.status_code} {resp.text}")
            return out

        # Accept either key: 'services' or 'items'
        if 'services' in data:
            items = data.get('services', []) or []
        elif 'items' in data:
            items = data.get('items', []) or []
        else:
            items = []

        if VERBOSE and not items:
            body = str(data)
            snippet = (body[:1500] + '...') if len(body) > 1500 else body
            print(f"Debug: listing services in {region} returned 200 but no services. Response body snippet: {snippet}")

            # Fallback attempt: try using gcloud access token (if available) to compare
            gtoken = _get_gcloud_token()
            if gtoken:
                try:
                    print("Debug: attempting fallback call using 'gcloud auth print-access-token' token...")
                    r2 = _call_services_with_bearer(gtoken, project, region)
                    print(f"Fallback response status: {r2.status_code}")
                    try:
                        j2 = r2.json()
                        s2 = j2.get('services') or j2.get('items') or []
                        snippet2 = str(j2)[:1000]
                    except Exception:
                        s2 = None
                        snippet2 = r2.text[:1000]
                    print(f"Fallback returned {len(s2) if isinstance(s2, list) else 'N/A'} services. Response snippet: {snippet2}")
                    if isinstance(s2, list) and s2:
                        print("Fallback succeeded and returned services — this indicates the AuthorizedSession credentials differ from gcloud's active credentials.")
                    else:
                        print("Fallback did not return services. This suggests services are not visible via the Cloud Run v1 REST path for this project/region.")
                except Exception as e:
                    print(f"Fallback attempt with gcloud token failed: {e}")
            else:
                if VERBOSE:
                    print("Debug: no gcloud token available for fallback (gcloud not found or not logged in).")

        out.extend(items)
        token = data.get("nextPageToken")
        if not token:
            break
        params["pageToken"] = token
    return out


# --- add this function to list revisions in a region (call once per region) ---
def list_revisions_in_region_http(session, project, region):
    """Return list of revision resources in a region (handles pagination)."""
    base = f"https://run.googleapis.com/v1/projects/{project}/locations/{region}/revisions"
    out = []
    params = {}
    while True:
        resp = session.get(base, params=params)
        if resp.status_code == 404:
            return out
        if resp.status_code == 403:
            print(f"Warning: permission denied listing revisions in {region}: {resp.status_code} {resp.text}")
            return out
        if resp.status_code != 200:
            print(f"Warning: failed to list revisions in {region}: {resp.status_code} {resp.text}")
            return out
        try:
            data = resp.json()
        except Exception:
            print(f"Warning: non-JSON response listing revisions in {region}")
            return out
        # In some envs the list may be under 'revisions' or 'items'
        if 'revisions' in data:
            items = data.get('revisions', []) or []
        elif 'items' in data:
            items = data.get('items', []) or []
        else:
            items = []
        out.extend(items)
        token = data.get("nextPageToken")
        if not token:
            break
        params["pageToken"] = token
    return out


# --- replace old inspection function with this one ---
def inspect_service_effective_config(svc, revisions_by_name):
    """
    Determine effective min_scale and request_billing for a service.

    Precedence:
      1. Revisions that have traffic (service.status.traffic) -> check those revisions' annotations
         (if multiple traffic targets, prefer the one with >0 traffic; we compute the max minScale among
          traffic-holding revisions since multiple revisions could be receiving traffic).
      2. If no traffic entries or no revision found, fall back to service.spec.template.metadata.annotations.
      3. If nothing present, min_scale=0 and request_billing=False (assume instance-based).
    Returns dict: { 'min_scale': int, 'request_billing': bool, 'cpu_throttling_annotation': str_or_None,
                    'source': 'revision'|'template'|'none', 'revision_names': [..] }
    """
    # helper to read annotations from a resource safely
    def read_ann(obj):
        ann = nested_get(obj, "spec", "template", "metadata", "annotations", default={})
        if not ann:
            ann = nested_get(obj, "metadata", "annotations", default={})
        return ann or {}

    # 1) Check traffic entries on service.status.traffic
    traffic = nested_get(svc, "status", "traffic", default=[]) or []
    revs_to_check = []
    for t in traffic:
        # a traffic entry may have revisionName or tag or latestRevision
        rev_name = t.get("revisionName")
        if rev_name:
            revs_to_check.append((rev_name, t.get("percent", 0)))
        elif t.get("latestRevision"):
            pass

    min_values = []
    request_billing_flags = []
    revision_names_used = []
    cpu_throttle_ann_values = []
    used_source = None

    for rev_name, pct in revs_to_check:
        rev = revisions_by_name.get(rev_name)
        if not rev:
            continue
        ann = read_ann(rev)
        min_raw = ann.get("autoscaling.knative.dev/minScale")
        try:
            min_val = int(min_raw) if min_raw is not None else 0
        except Exception:
            try:
                min_val = int(str(min_raw))
            except Exception:
                min_val = 0
        min_values.append(min_val)
        cpu_throttle = ann.get("run.googleapis.com/cpu-throttling")
        cpu_throttle_ann_values.append(cpu_throttle)
        request_billing_flags.append(str(cpu_throttle).lower() == "true")
        revision_names_used.append(rev_name)
        used_source = "revision"

    if min_values:
        effective_min = max(min_values)
        effective_request_billing = any(request_billing_flags)
        # Choose a representative cpu_throttling annotation value if present (prefer 'true' if any)
        cpu_ann = None
        if any(v is not None for v in cpu_throttle_ann_values):
            # prioritize 'true' if any, else first non-None
            if any(str(v).lower() == 'true' for v in cpu_throttle_ann_values if v is not None):
                cpu_ann = 'true'
            else:
                for v in cpu_throttle_ann_values:
                    if v is not None:
                        cpu_ann = str(v)
                        break
        return {
            "min_scale": effective_min,
            "request_billing": effective_request_billing,
            "cpu_throttling_annotation": cpu_ann,
            "source": used_source,
            "revision_names": revision_names_used,
        }

    # 2) fall back to service template annotations
    svc_ann = read_ann(svc)
    min_raw = svc_ann.get("autoscaling.knative.dev/minScale")
    try:
        min_val = int(min_raw) if min_raw is not None else 0
    except Exception:
        try:
            min_val = int(str(min_raw))
        except Exception:
            min_val = 0
    cpu_throttle = svc_ann.get("run.googleapis.com/cpu-throttling")
    cpu_throttle_ann = cpu_throttle if cpu_throttle is not None else None
    request_billing_flag = str(cpu_throttle).lower() == "true"
    if svc_ann:
        return {
            "min_scale": min_val,
            "request_billing": request_billing_flag,
            "cpu_throttling_annotation": cpu_throttle_ann,
            "source": "template",
            "revision_names": [],
        }

    return {"min_scale": 0, "request_billing": False, "cpu_throttling_annotation": None, "source": "none", "revision_names": []}



def prepare_updated_service(svc):
    svc2 = copy.deepcopy(svc)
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
    dirname = os.path.dirname(output_path)
    if dirname and not os.path.exists(dirname):
        os.makedirs(dirname)
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=headers)
        writer.writeheader()
        for r in rows:
            writer.writerow(r)


def main():
    if not PROJECT:
        raise SystemExit("Please set PROJECT in the script before running.")

    print(f"Starting run at {datetime.utcnow().isoformat()}Z")

    # Print config summary
    print(f"PROJECT={PROJECT}, APPLY={APPLY}, REGIONS={REGIONS}, OUTPUT_CSV={OUTPUT_CSV}")
    print(f"UPDATION={UPDATION}, TEST_MODE={TEST_MODE}, TEST_INSTANCE_NAME='{TEST_INSTANCE_NAME}'")

    # Authenticated session and credential introspection for debugging
    session = get_authed_session()
    try:
        creds, _ = default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        cred_info = getattr(creds, 'service_account_email', None) or getattr(creds, 'client_email', None) or creds.__class__.__name__
        print(f"Using credentials: {cred_info}")
    except Exception:
        print("Using credentials: <unknown - failed to introspect>")

    # Determine regions
    if REGIONS is None:
        print(f"Listing available Cloud Run locations for project {PROJECT}")
        regions = find_locations_http(session, PROJECT)
        print(f"Found regions: {regions}")
    else:
        regions = REGIONS

    all_rows = []
    to_update = []

    for region in regions:
        print(f"=== region {region} ===")
        svcs = list_services_in_region_http(session, PROJECT, region)
        if not svcs:
            print(f"no services in {region}")
            continue

        # List revisions once per region and build a map
        revisions = list_revisions_in_region_http(session, PROJECT, region)
        revisions_by_name = {rev.get("metadata", {}).get("name"): rev for rev in revisions}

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
                "config_source": info.get("source"),
                "revisions_reported": ";".join(info.get("revision_names", [])) if info.get("revision_names") else "",
            }
            all_rows.append(row)
            print(f"Service: {svc_name}  min={info['min_scale']}  request_billing={info['request_billing']}  candidate={candidate}  source={info.get('source')}")
            if candidate:
                to_update.append((region, svc_name, full_name, svc))

    headers = [
        "project",
        "region",
        "service_name",
        "full_name",
        "min_scale",
        "cpu_throttling_annotation",
        "request_billing",
        "candidate_to_update",
        "config_source",
        "revisions_reported",
    ]
    print(f"Writing CSV report to {OUTPUT_CSV} ({len(all_rows)} rows)")
    write_csv(OUTPUT_CSV, all_rows, headers)

    if not to_update:
        print("No candidates found for update. Exiting.")
        return

    print(f"Candidates to change (min>0 and not request-billing): {len(to_update)}")
    for region, name, full, svc in to_update:
        print(f"  - {name} @ {region}")

    if not APPLY:
        print("APPLY is False — dry-run only. No updates will be performed.")
        return

    if not UPDATION:
        print("UPDATION flag is False - skipping all updates (even though APPLY=True).")
        return

    for region, name, full_name, svc in to_update:
        if TEST_MODE:
            if not matches_test_instance(name, region, TEST_INSTANCE_NAME):
                print(f"Skipping {name}@{region} because TEST_MODE is enabled and it doesn't match TEST_INSTANCE_NAME")
                continue
        print(f"Updating {name} in {region} ...")
        updated = prepare_updated_service(svc)
        try:
            op = replace_service_http(session, full_name, updated)
            op_id = nested_get(op, "metadata", "name") or op.get("name") if isinstance(op, dict) else str(op)
            print(f"Update returned: {op_id}")
        except Exception as e:
            print(f"ERROR updating {name}: {e}")
            traceback.print_exc()
            continue

    print("Update run complete.")


if __name__ == "__main__":
    main()
