"""DiOS-owned white-box joint checks against installed No.N+1 packages."""
import argparse
from importlib.metadata import version
import json
import os
from pathlib import Path
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "integrations/non1"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=["workforce-registry", "directory-bridge"], required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--test", action="append", help="Run only a selected migrated joint test")
    parser.add_argument("--native-image", help="Existing Docker image; enables the original native acceptance cases")
    args = parser.parse_args()
    manifest = json.loads((FIXTURES / "coverage-map.json").read_text())
    names = sorted({Path(row["source"]).stem + "." + row["class"]
                    for row in manifest["test_ownership"]
                    if row["owner"] == "DiOS" and f"/{args.suite}/" in row["source"]})
    names = [name for name in names if name != "test_workitem_joint_native.WorkItemNativeTests"]
    if args.suite == "directory-bridge":
        names.append("test_principal_updates")
    if args.native_image:
        os.environ["DIOS_WORKITEM_TEST_IMAGE"] = args.native_image
        if args.suite == "workforce-registry":
            names += ["test_workitem_joint_native.WorkItemNativeTests",
                      "test_management.NativeManagementTests.check_actual_container_process_session_and_artifact",
                      "test_employee_lifecycle.FiveNativeEmployees.check_five_independent_processes"]
    if args.test:
        if any(not any(item == name or item.startswith(name + ".") for name in names) for item in args.test):
            parser.error("Selected test is outside this joint suite")
        names = args.test
    # These are DiOS-owned internals. No No.N+1 source checkout is loaded.
    os.environ["DIOS_SOURCE"] = str(ROOT)
    os.environ["PYTHONPATH"] = str(ROOT / "backend")
    sys.path[:0] = [str(FIXTURES / args.suite / "tests"), str(ROOT / "backend"),
                   str(ROOT / "backend/tests"), str(ROOT / "sdk/python/tests")]
    suite = unittest.TestLoader().loadTestsFromNames(names)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    started = time.time()
    with (output / "tests.log").open("w", encoding="utf-8") as stream:
        result = unittest.TextTestRunner(stream=stream, verbosity=2).run(suite)
    report = {
        "result": "PASS" if result.wasSuccessful() and result.testsRun and not result.skipped else "FAIL",
        "suite": "DiOS-owned No.N+1 joint qualification", "selection": names,
        "tests_run": result.testsRun, "skipped": len(result.skipped),
        "duration_seconds": round(time.time() - started, 3),
        "packages": {name: version(name) for name in ("dios-sdk", "dios-workforce-registry", "dios-directory-bridge")},
        "test_source_revision": manifest["source_revision"],
        "coverage_map": "integrations/non1/coverage-map.json",
        "conditions": "real DiOS API and E2AG; installed application; isolated synthetic identities and state",
        "not_qualified": ["live customer workflow or directory", "physical-node failure"],
    }
    if not args.native_image:
        report["not_qualified"].append("native Docker cases; require --native-image")
    (output / "result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("result", "tests_run", "skipped", "duration_seconds")}))
    if report["result"] != "PASS":
        print((output / "tests.log").read_text())
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
