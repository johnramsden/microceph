"""Run the real snap CLIs in a disposable guest; only emit sanitized verdicts."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


CEPH = "microceph.ceph"
MICROCEPH = "microceph"
SNAP_COMMON = Path("/var/snap/microceph/common")
SNAP_CONF = Path("/var/snap/microceph/current/conf")
LEGACY_HEALTH_CHECK = "AUTH_INSECURE_SERVICE_KEY_TYPE"
ROTATION_TIMEOUT = 360
NFS_CLUSTER = "review-cluster"
NFS_VOLUME = "export-vol"
NFS_EXPORT = "/review-share"


class InfrastructureError(Exception):
    pass


class ContractError(Exception):
    pass


def run(*args, label, timeout=30):
    # Even apparently safe CLI errors can embed Ceph command output. Never forward
    # subprocess output, exceptions, or key material across the guest boundary.
    try:
        return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise InfrastructureError(f"{label} timed out.") from None
    except OSError:
        raise InfrastructureError(f"could not launch {label}.") from None


def require(*args, label, timeout=30):
    result = run(*args, label=label, timeout=timeout)
    if result.returncode:
        raise InfrastructureError(f"{label} failed (exit {result.returncode}).")
    return result.stdout


def json_query(*args, label):
    try:
        return json.loads(require(*args, label=label))
    except ValueError:
        raise InfrastructureError(f"{label} did not return JSON.") from None


def output(result):
    return result.stdout + "\n" + result.stderr


def rotate(*args):
    return run(MICROCEPH, "auth", "rotate", *args, label="rotation CLI", timeout=ROTATION_TIMEOUT)


def auth_status():
    return json_query(MICROCEPH, "auth", "status", "--json", label="rotation status lookup")


def rotation_record():
    # Read, never seed or remove, the singleton row served by the real daemon.
    sql = (
        "SELECT 'cephx-review:' || state || ':' || stage || ':' || "
        "coalesce(target_key_type, '') || ':' || (apply_lock_token != 0) "
        "AS rotation FROM auth_rotation WHERE id = 1"
    )
    raw = require(MICROCEPH, "cluster", "sql", sql, label="dqlite rotation record lookup")
    matches = re.findall(r"cephx-review:(idle|in_progress|blocked|completed|failed):([a-z_]*):([a-z0-9]*):([01])", raw)
    if len(matches) != 1:
        raise InfrastructureError("dqlite did not report exactly one recognizable rotation record.")
    return matches[0]


def cipher_policy():
    mon = json_query(CEPH, "mon", "dump", "-f", "json", label="monitor cipher policy lookup")

    def name(cipher):
        return cipher["name"] if isinstance(cipher, dict) else cipher

    allowed = mon["auth_allowed_ciphers"]
    if isinstance(allowed, str):
        allowed = allowed.split(",")
    return (
        frozenset(name(cipher).strip() for cipher in allowed),
        name(mon["auth_preferred_cipher"]),
        name(mon["auth_service_cipher"]),
        require(CEPH, "config", "get", "mon", "mon_auth_allow_insecure_key", label="legacy key policy lookup").strip(),
    )


def allow_legacy_keys():
    require(CEPH, "config", "set", "mon", "mon_auth_allow_insecure_key", "true", label="enable legacy key creation")
    require(CEPH, "mon", "set", "auth_allowed_ciphers", "aes,aes256k", label="allow both ciphers")
    allowed, preferred, _, creatable = cipher_policy()
    if allowed != {"aes", "aes256k"} or preferred != "aes256k" or creatable != "true":
        raise InfrastructureError("fixture did not retain the secure default with legacy key creation authorized.")


def set_preferred_cipher(cipher):
    require(CEPH, "mon", "set", "auth_preferred_cipher", cipher, label="set the fixture's preferred cipher")


def key_for(entity):
    return require(CEPH, "auth", "get-key", entity, label="active credential lookup").strip()


def mentions_manual_action(text, entity):
    return entity in text and re.search(r"\b(manual(?:ly)?|operator action)\b", text, re.IGNORECASE)


def nfs_roundtrip(directory, phase):
    # Use a fresh mount, not a retry from a still-connected client. The post-flight
    # also restarts Ganesha, so its FSAL must authenticate with the on-disk export.
    mountpoint = directory / "mount"
    mountpoint.mkdir(exist_ok=True)
    deadline = time.monotonic() + 100
    while time.monotonic() < deadline:
        mounted = run(
            "mount", "-t", "nfs", "-o", "vers=4.2,retry=0,soft,timeo=20,retrans=2",
            f"127.0.0.1:{NFS_EXPORT}", str(mountpoint), label="mount the NFS export", timeout=20,
        )
        if not mounted.returncode:
            break
        time.sleep(3)
    else:
        return False

    try:
        witness = mountpoint / "before"
        original = b"pre-rotation NFS witness\n"
        if phase == "before":
            witness.write_bytes(original)
        if witness.read_bytes() != original:
            return False
        if phase == "after":
            new_file = mountpoint / "after"
            new_file.write_bytes(b"post-rotation NFS write\n")
            if new_file.read_bytes() != b"post-rotation NFS write\n":
                return False
        return True
    except OSError:
        return False
    finally:
        require("umount", str(mountpoint), label="unmount the NFS export")


def nfs_export_contract():
    require(MICROCEPH, "enable", "nfs", "--cluster-id", NFS_CLUSTER, "--bind-address", "127.0.0.1",
            "--v4-min-version", "2", "--wait", label="enable Ganesha", timeout=120)
    require(CEPH, "fs", "volume", "create", NFS_VOLUME, label="create the CephFS volume", timeout=120)
    allow_legacy_keys()
    set_preferred_cipher("aes")
    # This is the documented public CephFS export command, not a fabricated identity.
    require(CEPH, "nfs", "export", "create", "cephfs", NFS_CLUSTER, NFS_EXPORT, NFS_VOLUME,
            label="create the documented CephFS export", timeout=120)
    set_preferred_cipher("aes256k")
    clients = auth_status()["client_distribution"]
    export_pattern = rf"client\.nfs\.{NFS_CLUSTER}\.{NFS_VOLUME}\.([a-f0-9]{{8}})"
    exports = [entity for entity in clients.get("aes", []) if re.fullmatch(export_pattern, entity)]
    if len(exports) != 1:
        raise InfrastructureError("the documented export did not create one legacy export credential distinct from Ganesha's.")
    entity = exports[0]
    member_hash = entity.rsplit(".", 1)[1]

    with tempfile.TemporaryDirectory(prefix="cephx-nfs-") as directory:
        if not nfs_roundtrip(Path(directory), "before"):
            raise InfrastructureError("the documented NFS export did not support baseline read/write.")
        result = rotate("--key-type", "aes256k")
        status = auth_status()
        report = "\n".join((output(result), status.get("blocker", ""), status.get("detail", "")))
        if re.search(rf"\bmember\s+['\"]?{member_hash}\b", report, re.IGNORECASE):
            raise ContractError("expected export migration or a manual blocker; rotation requested deployment from the export hash as a member.")
        completed = result.returncode == 0 and status["state"] == "completed"
        blocked = (
            result.returncode == 3
            and status["state"] == "blocked"
            and mentions_manual_action(status.get("blocker", ""), entity)
        )
        if not (completed or blocked):
            if status["stage"] == "rotate_clients" and entity in report:
                raise ContractError("expected export migration or a named manual blocker; rotation stopped while handling the export without one.")
            raise InfrastructureError("full rotation did not reach a result attributable to the NFS export.")
        if completed and entity not in status["client_distribution"].get("aes256k", []):
            raise ContractError("rotation reported completion without migrating the export to aes256k.")
        restarted = run("snap", "restart", "microceph.nfs", label="restart Ganesha", timeout=90)
        if restarted.returncode or not nfs_roundtrip(Path(directory), "after"):
            raise ContractError("expected the export to survive a fresh Ganesha start and NFS mount; baseline data or fresh writes became unavailable.")
        return "NFS export is usable after rotation completed." if completed else "named manual blocker left the NFS export usable."


def credentials():
    data = json_query(CEPH, "auth", "ls", "-f", "json", label="credential inventory")
    if isinstance(data, dict):
        data = data.get("auth_dump", data.get("auth"))
    if not isinstance(data, list) or not data:
        raise InfrastructureError("the credential inventory was empty or unrecognizable.")
    return {entry["entity"]: (entry["key"], entry.get("pending_key")) for entry in data}


def daemon_processes():
    # OSD rotation may replace individual processes without replacing its snap unit.
    return tuple(tuple(sorted(require("pgrep", "-x", "ceph-" + daemon, label="daemon process inventory").split()))
                 for daemon in ("mon", "mgr", "osd"))


def legacy_aes_contract():
    allow_legacy_keys()
    # Avoid a separate, documented admin-key blocker: only the full aes operation
    # after this setup is under test, and all comparisons use the post-setup state.
    set_preferred_cipher("aes")
    require(MICROCEPH, "auth", "rotate", "--client", "client.admin", "--key-type", "aes",
            label="preparing the admin credential", timeout=120)
    set_preferred_cipher("aes256k")
    before_status = auth_status()
    if "client.admin" not in before_status["client_distribution"].get("aes", []):
        raise InfrastructureError("the administrator key was not prepared on aes.")
    secure_daemons = set(before_status["service_distribution"].get("aes256k", []))
    if not secure_daemons:
        raise InfrastructureError("the fixture did not contain secure daemon credentials to rotate.")
    before = (credentials(), daemon_processes(), cipher_policy())
    before_record = rotation_record()
    if before_record[3] != "0":
        raise InfrastructureError("admin preparation did not leave an unlocked cluster.")

    result = rotate("--key-type", "aes")
    state, stage, target, locked = rotation_record()
    after_status = auth_status()
    after = (credentials(), daemon_processes(), cipher_policy())
    if result.returncode == 0:
        legacy_daemons = set(after_status["service_distribution"].get("aes", []))
        if state != "completed" or target != "aes" or not secure_daemons <= legacy_daemons or after[2][2] != "aes":
            raise ContractError("full aes rotation reported success without completing the daemon and service cipher change.")
        require(CEPH, "status", label="checking fresh cluster authentication after aes rotation")
        return "authorized legacy aes full rotation completed and authenticated."

    report = output(result) + "\n" + after_status.get("detail", "") + "\n" + after_status.get("blocker", "")
    if stage == "activate_and_check" and LEGACY_HEALTH_CHECK in report and before != after:
        raise ContractError("expected completion or pre-mutation refusal; daemon credentials changed and activation failed on the legacy-service warning.")
    policy_refusal = re.search(
        r"\b(?:aes|legacy ciphers?)\b.*\b(?:unsupported|not supported|not allowed|refused|rejected)\b"
        r"|\b(?:unsupported|refus\w*|reject\w*)\b.*\b(?:aes|legacy ciphers?)\b"
        r"|\b(?:requires?|only supports?)\s+['\"]?aes256k\b",
        report,
        re.IGNORECASE,
    )
    if policy_refusal:
        if before != after or state not in ("idle", "completed") or locked != "0":
            raise ContractError("expected a clean refusal before mutation; the rejected aes run changed credentials, policy, daemon processes, or left unfinished state.")
        return "full aes target explicitly refused without mutation."
    if before != after and stage in ("switch_service_auth", "prevent_insecure_keys", "rotate_clients", "finish_safely"):
        raise ContractError("full aes rotation changed the cluster but did not complete or reject before mutation.")
    raise InfrastructureError("full aes rotation did not complete or give a result attributable to legacy cipher support.")


def missing_key_type_contract():
    if rotation_record() != ("idle", "", "", "0"):
        raise InfrastructureError("fresh dqlite rotation record was not idle and unlocked.")
    invalid = rotate()
    if not invalid.returncode:
        raise ContractError("the bare full rotation succeeded without the required key type.")
    if "--key-type is required" not in output(invalid):
        raise InfrastructureError("the bare CLI command did not reach the daemon's missing-key-type validation.")
    # No status probe, delay, abort, restart or retry between the two CLI requests.
    corrected = rotate("--key-type", "aes256k")
    state, _, target, locked = rotation_record()
    if "another auth rotation operation is currently in progress" in output(corrected) and state == "idle" and locked == "1":
        raise ContractError("expected the corrected command to be accepted immediately; missing-key-type validation left the dqlite lock held with no rotation running.")
    accepted = corrected.returncode == 0 or "Rotation started (stage:" in corrected.stdout
    if not accepted or target != "aes256k" or state == "idle":
        raise InfrastructureError("the corrected CLI command did not establish a dqlite rotation record.")
    return "daemon accepted the corrected key type immediately after validation failed."


def bootstrap_backup_contract():
    entity = "client.bootstrap-backup"
    pool = "review-backup"
    object_name = "backup-witness"
    witness = b"operator backup data\n"
    require(CEPH, "osd", "pool", "create", pool, label="create the backup test pool")
    allow_legacy_keys()
    set_preferred_cipher("aes")
    keyring = require(CEPH, "auth", "get-or-create", entity, "mon", "allow r", "osd", f"allow rw pool={pool}",
                      label="create the operator backup identity")
    set_preferred_cipher("aes256k")
    if entity not in auth_status()["client_distribution"].get("aes", []):
        raise InfrastructureError("the operator backup identity was not minted on legacy aes.")
    original_key = key_for(entity)

    with tempfile.TemporaryDirectory(prefix="cephx-backup-", dir=SNAP_COMMON) as directory:
        work = Path(directory)
        saved = work / "operator.keyring"
        saved.write_text(keyring)
        payload = work / "input"
        payload.write_bytes(witness)
        backup = ("microceph.rados", "-c", str(SNAP_CONF / "ceph.conf"), "--name", entity,
                  "--keyring", str(saved), "-p", pool)
        require(*backup, "put", object_name, str(payload), label="write as the operator backup client")
        before_read = work / "before"
        require(*backup, "get", object_name, str(before_read), label="baseline fresh backup client read")
        if before_read.read_bytes() != witness:
            raise InfrastructureError("the backup client did not read its baseline object.")

        result = rotate("--key-type", "aes256k")
        status = auth_status()
        if status["state"] == "in_progress":
            raise InfrastructureError("the CLI stopped tracking the backup scenario while its rotation was still running.")
        client_ciphers = status["client_distribution"]
        if not any(entity in identities for identities in client_ciphers.values()):
            raise ContractError("expected the operator-held bootstrap identity to remain available; rotation removed it.")
        key_unchanged = key_for(entity) == original_key
        after_read = work / "after"
        probe = run(*backup, "get", object_name, str(after_read), label="fresh backup client read")
        if not key_unchanged and probe.returncode:
            raise ContractError("expected the operator-held bootstrap key to remain usable; rotation replaced it and a fresh backup client could not read.")
        report = "\n".join((output(result), status.get("blocker", ""), status.get("detail", "")))
        manual = result.returncode != 0 and mentions_manual_action(report, entity)
        refused = result.returncode != 0 and entity in report and re.search(r"\b(refus\w*|reject\w*|not managed|reserved)\b", report, re.I)
        completed = result.returncode == 0 and status["state"] == "completed"
        if not (completed or manual or refused):
            raise InfrastructureError("full rotation did not reach a result attributable to the operator backup identity.")
        if not key_unchanged or probe.returncode or after_read.read_bytes() != witness:
            raise ContractError("expected the unchanged operator key and readable backup data; the original backup credential no longer worked as before.")
        return "unchanged operator key still reads its backup object from a fresh client."


SCENARIOS = {
    "2": nfs_export_contract,
    "4": legacy_aes_contract,
    "5": missing_key_type_contract,
    "8": bootstrap_backup_contract,
}


def main():
    os.umask(0o077)
    issue = sys.argv[1] if len(sys.argv) == 2 else ""
    if issue not in SCENARIOS:
        print("INFRA: unknown client review scenario.")
        return 2
    try:
        verdict = SCENARIOS[issue]()
    except ContractError as err:
        print(f"REVIEW-{issue}: {err}")
        return 1
    except InfrastructureError as err:
        print(f"INFRA: {err}")
        return 2
    except (KeyError, TypeError, ValueError, OSError):
        # Do not print the exception or traceback: either may embed private data.
        print("INFRA: unexpected guest fixture state or output format.")
        return 2
    print(f"PASS: {verdict}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
