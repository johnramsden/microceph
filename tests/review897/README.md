# CephX rotation review evidence

This test-only branch exercises the contracts proposed in the review of https://github.com/canonical/microceph/pull/897 against [the reviewed code](https://github.com/canonical/microceph/pull/897/commits/ebb975c30db3dfb8a5e50184ab9fcc4223817f53). A failure in a named assertion is evidence for that specific contract, not a demonstration of all its possible consequences. No production fixes are included.

| Case | What it checks | Environment |
| --- | --- | --- |
| `1-stage` | Force a partial shared-gateway handover; restart an earlier consumer; check the other member and verify fresh access after repair and resume. | Multi-member snap deployment |
| `1-reload` | A failed remote gateway restart must not prevent a healthy coordinator gateway from loading the committed key. | Multi-member snap deployment |
| `1-foreign` | A different gateway’s new authenticated session must not count as a successful local restart. | Go fixture with simulated service and monitor responses |
| `2` | An NFS export created through the documented CephFS command must not require acknowledgement from a member named after its identity hash. | Single-node snap with NFS export |
| `4` | On a cluster explicitly allowing legacy AES, full AES rotation must complete or refuse before making disruptive changes. | Single-node snap |
| `5` | An invalid request must release the real daemon’s database lock so an immediately corrected request can start. | Single-node snap |
| `7` | A live key-inventory failure must not hide the saved blocker. A failure to read the rotation record itself is still fatal. | Go database fixture with injected inventory failure |
| `8` | An operator-owned `client.bootstrap-*` identity must not silently lose its key. This is a proposed contract pending confirmation of the reserved namespace. | Single-node snap |
| `9` | After interruption during a subsequent member operation, resume must not request a second restart from an already acknowledged member. | Go database fixture with simulated interruption, not a live coordinator crash |

Review points 3 (OSD outage warning) and 6 (single-operator guidance) request documentation, not behavior changes. They intentionally have no failing tests. The stopped-gateway upgrade check and daemon keyring write failure are outside this branch’s scope.

## Fork CI

The branch version of the existing `tests.yml` workflow uses standard hosted runners, builds the snap, and runs one job per case with `fail-fast: false`. It is manually dispatched, not a push trigger. After you push the branch to `johnramsden/microceph`, run:

```sh
gh workflow run tests.yml --repo johnramsden/microceph --ref review/cephx-rotation-regressions
gh run list --repo johnramsden/microceph --workflow tests.yml --branch review/cephx-rotation-regressions
```

Link the individual job for each review comment. Download its `review-CASE` artifact for a plain-text attachment. These artifacts expire after 30 days. The text contains the test checkout, reviewed baseline, command, expectation, observation and exit status; live runs also include the snap checksum. Never attach raw Robot XML, daemon logs, cluster tokens or keyrings.

## Local baseline observations

All nine cases reached their designated failure on the reviewed production code: six live snap cases and three Go fixtures. The live runs used the `snaps` artifact from https://github.com/canonical/microceph/actions/runs/47426002272 (SHA-256 `d1b3e0e429c64e876364d76d2937afb3e224307a1f998e52a08f49f95c2d75a4`). The Go cases simulate external dependencies; they are not three additional cluster outages.

For `1-stage`, the remote gateway's live keyring contained the pending key. Its fresh process served the test object, the monitor retired the old credential, and the unstaged coordinator could not serve the same object after a fresh start. The independent monitor check still worked. After the write fault was removed, **one retry completed and fresh processes on both gateways served the object with the committed key**. This demonstrates an availability gap and a working recovery in this scenario, not an irreversible loss or a guarantee that retry will fix an unrepaired fault.

For `1-reload`, both gateway keyrings already held the committed replacement when the remote restart failed. Rotation did not bring up a fresh coordinator process; the repaired remote served the object on its next start. This is evidence of a skipped healthy consumer, not proof that its old process immediately stopped serving existing requests.

## Local runs

Use the repository’s normal Go/cgo and libdqlite build dependencies for the Go cases. For live cases, use a disposable LXD-capable host with enough disk and RAM, guest network access, `tox`, and a snap built from the code being reviewed. Tests create and remove dedicated `review` VMs; do not use deployment or production machines. Run only one live case at a time on a resource-constrained host. From the repository root:

```sh
python3 tests/review897/run.py 7 --output /tmp/review-7.txt
python3 tests/review897/run.py 5 --snap /path/to/microceph.snap --output /tmp/review-5.txt
```

`PASS` (exit 0) means the selected assertions passed. `FAIL` (exit 1) means the identified contract failed. `INCONCLUSIVE` (exit 2) means a dependency, setup, fault injection, control, or unclassified assertion failed: do not report it as a reproduced bug. If a workflow job is skipped or fails before the runner starts, it has no test verdict. To debug locally, use `--private-dir` pointing at a **new** directory; it retains sensitive logs and must not be published. To exercise a candidate fix, apply the test-only changes to that revision and use its snap, not the original build.
