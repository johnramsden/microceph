"""Run one PR 897 contract and write a shareable, secret-free evidence file."""

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[2]
BASE = "ebb975c30db3dfb8a5e50184ab9fcc4223817f53"
# Keep expectations independent of implementation details or secret-bearing output.
ROBOT = {
    "1-stage": ("review-gateway", "Partial staging preserves access; both gateways authenticate after repair and resume."),
    "1-reload": ("review-gateway", "A remote restart failure does not skip activation on healthy gateways."),
    "2": ("review-clients", "A CephFS NFS export is not deployed as if its identity hash were a member name."),
    "4": ("review-clients", "An authorized AES full rotation completes or is rejected before disruption."),
    "5": ("review-clients", "A corrected rotation request is accepted immediately after a validation error."),
    "8": ("review-clients", "An external bootstrap-prefixed credential retains access or is reported for manual rotation."),
}
GO = {
    "1-foreign": (("TestReviewGatewayActivationRejectsForeignSession",), "A fresh session from another gateway does not acknowledge local credential uptake."),
    "7": (("TestReviewAuthStatusPreservesSavedBlockerWhenCephUnavailable", "TestReviewAuthStatusKeepsRecordReadFailureFatal"), "Saved recovery information survives a live inventory failure; a record read error is still fatal."),
    "9": (("TestReviewAuthRotationResumeSkipsAcknowledgedMemberAfterInterruption",), "A resumed rotation does not restart an already acknowledged member after a simulated interruption."),
}
GO_OBSERVATIONS = {
    "expected saved rotation status with live key information unavailable; observed a fatal status error",
    "expected resume to skip the acknowledged member; observed a repeated member restart request",
    "expected local gateway activation to fail without a local authenticated session; observed activation acknowledgement",
}


def robot_observations(marker):
    # Whitelist literal assertions from the tests, not arbitrary guest output.
    suites = ROOT / "tests" / "robot"
    if marker.startswith("REVIEW-1-"):
        source = (suites / "review-gateway/gateway_rotation.robot").read_text()
        return re.findall(r"msg=(" + re.escape(marker) + r"[^\n]+)", source)
    tree = ast.parse((suites / "review-clients/client_rotation.py").read_text())
    return [
        marker + " " + node.args[0].value for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == "ContractError" and isinstance(node.args[0], ast.Constant)
    ]


def robot_result(xml, rc, tag, marker):
    if not xml.is_file():
        return "INCONCLUSIVE", "Robot produced no result XML (runner or setup failure)."
    root = ET.parse(xml).getroot()
    tests = root.findall(".//test")
    if len(tests) != 1 or tag not in [t.text for t in tests[0].findall("tag")]:
        return "INCONCLUSIVE", "The requested tag did not select exactly one case."
    status = tests[0].find("status")
    if status is not None and status.get("status") == "PASS" and rc == 0:
        return "PASS", "All case assertions and setup/teardown passed."
    if rc != 1 or status is None or status.get("status") != "FAIL":
        return "INCONCLUSIVE", "Runner, suite, or teardown did not complete normally."
    failures = root.findall(".//kw[@type='SETUP']/status[@status='FAIL']") + root.findall(".//kw[@type='TEARDOWN']/status[@status='FAIL']")
    if failures:
        return "INCONCLUSIVE", "Setup or teardown failed, not a clean contract result."
    message = status.text or ""
    observed = [text for text in robot_observations(marker) if text in message]
    if observed:
        return "FAIL", " ".join(observed)
    return "INCONCLUSIVE", "Failure before or outside the contract assertion (including fixture and fault-injection checks)."


def go_result(log, rc, tests, marker):
    states = {}
    marked = {}
    with log.open(errors="replace") as lines:
        for line in lines:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue  # Go can also emit compiler diagnostics on stderr.
            test = event.get("Test")
            if not test or test.split("/", 1)[0] not in tests:
                continue
            if event["Action"] in {"pass", "fail", "skip"}:
                states[test] = event["Action"]
            output = event.get("Output", "")
            if marker in output:
                # Each Go marker is followed by a fixed, credential-free assertion
                # string. Publish that string only if it exactly matches our list.
                message = output.partition(marker)[2].strip()
                if message in GO_OBSERVATIONS:
                    marked[test] = message
    if not all(t in states for t in tests):
        return "INCONCLUSIVE", "Build, fixture or test execution incomplete (missing test result)."
    if all(state == "pass" for state in states.values()) and rc == 0:
        return "PASS", "All selected Go contracts passed."
    failures = [t for t, state in states.items() if state == "fail"]
    if rc == 1 and marked and states[tests[0]] == "fail" and all(states[t] == "pass" for t in tests[1:]):
        # Failures propagate up the Go subtest tree; a broken sibling control
        # must not be counted as evidence just because the parent also failed.
        if all(any(m == t or m.startswith(t + "/") for m in marked) for t in failures):
            return "FAIL", "; ".join(sorted(set(marked.values())))
    return "INCONCLUSIVE", "Failure outside the designated assertion, including failure of a control case."


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=sorted(ROBOT.keys() | GO.keys()))
    parser.add_argument("--snap", type=Path, help="exact snap to install (required for Robot)")
    parser.add_argument("--output", type=Path, required=True, help="shareable text file")
    parser.add_argument("--private-dir", type=Path, help="local debugging only: retain raw results in a NEW directory; never publish")
    parser.add_argument("--variable", action="append", default=[], help="Robot variable, e.g. OUTER_VM_IMAGE:local-image")
    args = parser.parse_args()
    case = args.case
    marker = f"REVIEW-{case}:".upper()
    if case == "1-foreign":
        marker = "REVIEW-1-foreign:"
    if case in ROBOT and (args.snap is None or not args.snap.is_file()):
        parser.error("Robot requires --snap pointing to one actual file")
    if case in GO and (args.snap or args.variable):
        parser.error("--snap and --variable apply only to Robot cases")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="cephx-review-") as temp:
        private = Path(temp)
        if args.private_dir:
            private = args.private_dir.resolve()
            private.mkdir(mode=0o700, parents=True)  # Refuse stale results.
        log = private / "console.log"
        details = [f"Reviewed baseline: {BASE}", f"Test checkout: {revision}", f"Review case: {case}"]
        if os.getenv("GITHUB_RUN_ID"):
            details.append(f"CI run: https://github.com/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}")
        if case in ROBOT:
            suite, expectation = ROBOT[case]
            tag = "review-" + case
            cwd = ROOT
            cmd = ["tox", "-e", "robot", "--", "--test-suite", suite, "--include", tag, "--snap-path", str(args.snap.resolve()), "--outputdir", str(private), "--log", "NONE", "--report", "NONE"]
            for var in args.variable:
                cmd.extend(["--variable", var])
            with args.snap.open("rb") as snap:
                digest = hashlib.sha256()
                for block in iter(lambda: snap.read(1024 * 1024), b""):
                    digest.update(block)
            details.extend(["Environment: live disposable LXD VM(s), MicroCeph snap", f"Snap SHA256: {digest.hexdigest()}"])
        else:
            tests, expectation = GO[case]
            cwd = ROOT / "microceph"
            cmd = ["go", "test", "-json", "-count=1", "-tags=review897", "-run", "^(" + "|".join(tests) + ")$", "./ceph"]
            details.append("Environment: package-level Go regression, simulated dependencies (not a live cluster)")
        print(f"Running case {case}. Raw output stays private.", flush=True)
        try:
            with log.open("w") as raw:
                rc = subprocess.run(cmd, cwd=cwd, stdout=raw, stderr=subprocess.STDOUT, check=False).returncode
            if case in ROBOT:
                verdict, reason = robot_result(private / "output.xml", rc, tag, marker)
            else:
                verdict, reason = go_result(log, rc, tests, marker)
        except (OSError, ET.ParseError) as err:
            rc = None
            verdict, reason = "INCONCLUSIVE", f"Runner could not execute or parse results ({type(err).__name__})."
        # Never forward raw output: the cluster, Robot trace and teardown diagnostics can contain credentials.
        # Construct the public command from known arguments, not user-provided paths or variables.
        public_cmd = (f"tox -e robot -- --test-suite {suite} --include {tag} --snap-path SNAP" if case in ROBOT else shlex.join(cmd))
        details.extend(["Command: " + public_cmd, "Expected: " + expectation, f"Observed: {reason}", f"Runner exit: {rc}", "Result: " + verdict])
        text = "\n".join(details) + "\n"
        output.write_text(text)
        print(text, end="")
        return {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 2}[verdict]


if __name__ == "__main__":
    raise SystemExit(main())
