"""Check the workflow's inventory and reconcile every binary with nextest JUnit."""
import collections
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def inventory(out):
    workflow = Path(".github/workflows/repository-gates.yml").read_text()
    groups = re.findall(r"^\s*tests=\(\n(.*?)^\s*\)$", workflow, re.M | re.S)
    if len(groups) != 1:
        raise ValueError("cannot identify the workflow regression list")
    required = groups[0].split()
    listed = set((out / "lib-list.txt").read_text().splitlines())
    missing = [name for name in required if f"{name}: test" not in listed]
    (out / "required.json").write_text(json.dumps(required, indent=2))
    if not required or missing:
        raise ValueError(f"missing required tests: {missing}")
    print(f"Verified {len(required)} required library tests")


def reconcile(out):
    suites = json.loads((out / "inventory.json").read_text())["rust-suites"]
    expected = {}
    problems = []
    for binary, suite in suites.items():
        if suite.get("status", "listed") != "listed":
            problems.append(f"unlisted suite {binary}")
        for name, meta in suite["testcases"].items():
            expected[binary, name] = "skipped" if meta["ignored"] else "missing"
    if not expected:
        problems.append("empty test inventory")
    executed = {}
    for suite in ET.parse(out / "nextest.xml").iter("testsuite"):
        for case in suite.findall("testcase"):
            key = (suite.attrib["name"], case.attrib["name"])
            if key not in expected or key in executed:
                problems.append(f"unexpected or duplicate {key}")
            result = "passed"
            for tag in ("error", "failure", "skipped"):
                node = case.find(tag)
                if node is not None:
                    kind = node.get("type", "").lower()
                    result = "skipped" if tag == "skipped" else (
                        "timeout" if "timeout" in kind else "failed")
                    break
            executed[key] = result
    for name in json.loads((out / "required.json").read_text()):
        if executed.get(("mega2", name)) != "passed":
            problems.append(f"required library test not passed: {name}")
    for key, result in executed.items():
        if result == "skipped" and expected.get(key) != "skipped":
            problems.append(f"unexpected skip {key}")
    results = {**expected, **executed}
    seam = (out / "seam.log").read_text()
    matches = re.findall(r"^test (\S+) \.\.\. (ok|FAILED|ignored)", seam, re.M)
    for name, status in matches:
        results["seam", name] = {"ok": "passed", "FAILED": "failed", "ignored": "skipped"}[status]
    if not matches or not all(any(t in n for n, _ in matches)
                              for t in ("trace_typed_", "typed_offline_import::")):
        problems.append("incomplete seam selection")
    totals = collections.Counter(passed=0, failed=0, skipped=0, timeout=0, missing=0)
    by_binary = {binary: collections.Counter() for binary in suites}
    with (out / "cases.tsv").open("w") as data:
        for (binary, name), status in sorted(results.items()):
            by_binary.setdefault(binary, collections.Counter())[status] += 1
            totals[status] += 1
            print(binary, name, status, sep="\t", file=data)
    summary = {"inventory": len(expected), "observed": len(executed), "seam": len(matches),
               "total": sum(totals.values()), "counts": totals, "by_binary": by_binary,
               "problems": problems}
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print("Repository gates", dict(totals), "inventory errors", len(problems))
    return int(bool(problems or totals["missing"] or totals["timeout"] or totals["failed"]))


if __name__ == "__main__":
    sys.exit({"inventory": inventory, "reconcile": reconcile}[sys.argv[1]](Path(sys.argv[2])))
