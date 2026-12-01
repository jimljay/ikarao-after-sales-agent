"""Read-only deployment preflight. Never creates indexes or cloud resources."""
import argparse
import json
import subprocess
from pathlib import Path


def missing_indexes(existing, required):
    missing = []
    for wanted in required:
        fields = [(v["fieldPath"], v["order"]) for v in wanted["fields"]]
        matched = False
        for row in existing:
            actual = [(v.get("fieldPath"), v.get("order")) for v in row.get("fields", []) if v.get("fieldPath") != "__name__"]
            if ("/collectionGroups/" + wanted["collectionGroup"] + "/indexes/") in row.get("name", "") and row.get("state") == "READY" and row.get("queryScope") == wanted["queryScope"] and actual == fields:
                matched = True
                break
        if not matched:
            missing.append(wanted)
    return missing


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", required=True)
    args = parser.parse_args()
    expected = json.loads((Path(__file__).resolve().parent.parent / "firestore.indexes.json").read_text())["indexes"]
    response = subprocess.run(["gcloud", "firestore", "indexes", "composite", "list", "--project", args.project,
                               "--database=(default)", "--format=json"], capture_output=True, text=True, check=True)
    missing = missing_indexes(json.loads(response.stdout), expected)
    if missing:
        print("Firestore indexes are missing or not READY. Deploy firestore.indexes.json first:")
        print("firebase deploy --only firestore:indexes --project " + args.project)
        print("Wait until the indexes are READY, then rerun deploy.sh.")
        raise SystemExit(1)
    print("Required Firestore indexes are READY.")


if __name__ == "__main__":
    main()
