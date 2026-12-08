"""Guest-only RGW fixture. Never print command output, exception payloads, or keys."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

CLI = "/snap/bin/microceph"
CEPH = "/snap/bin/microceph.ceph"
ENTITY = "client.radosgw.gateway"
UNIT = "snap.microceph.rgw.service"
DAEMON = "snap.microceph.daemon.service"
DATA_KEYRING = Path("/var/snap/microceph/common/data/radosgw/ceph-radosgw.gateway/keyring")
CONF_KEYRING = Path("/var/snap/microceph/current/conf/ceph.client.radosgw.gateway.keyring")
STATE = Path("/run/microceph-gateway-review")
BASELINE_KEY = STATE / "baseline.key"
BASELINE_INVOCATION = STATE / "baseline-invocation"
ATTEMPT = STATE / "reload-attempt"
DROP_IN = Path(f"/run/systemd/system/{UNIT}.d/90-review-fault.conf")
PORT = 8080
BUCKET = "gateway-review"
OBJECT = "probe.txt"
CONTENT = b"shared gateway rotation probe\n"
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class ProbeError(Exception):
    """The fixture or probe could not establish the test preconditions."""


class NoObservation(Exception):
    """The intended action was exercised without the desired outcome."""


def require(condition, message):
    if not condition:
        raise ProbeError(message)


def observe(condition, message):
    if not condition:
        raise NoObservation(message)


def run(*args, timeout=25):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def checked(*args, message, timeout=25):
    result = run(*args, timeout=timeout)
    require(result.returncode == 0, message)
    return result.stdout


def join():
    token = sys.stdin.readline().strip()
    require(token, "fixture: cluster add did not supply a join token")
    checked(CLI, "cluster", "join", token, timeout=300, message="fixture: cluster join failed")
    print("fixture: member joined")


def active_key():
    key = checked(CEPH, "auth", "get-key", ENTITY, message="could not read active gateway credential").strip()
    require(key, "monitor returned an empty gateway credential")
    return key


def local_key(path):
    entity = None
    for line in path.read_text().splitlines():
        line = line.strip()
        if line.startswith("[") and line.endswith("]"):
            entity = line[1:-1]
        elif entity == ENTITY:
            label, _, value = line.partition("=")
            if label.strip() == "key" and value.strip():
                return value.strip()
    raise ProbeError("could not find the gateway credential in an on-disk keyring")


def pending_key_exists():
    raw = checked(CEPH, "auth", "dump-keys", "-f", "json", message="could not inspect pending-key metadata")
    dump = json.loads(raw)
    data = dump.get("keys", dump)["data"]
    for item in data["secrets"]:
        if item["entity"]["type_str"] == "client" and item["entity"]["id"] == "radosgw.gateway":
            pending = item["auth"].get("pending_key", {})
            return pending.get("type_str") not in (None, "", "none")
    raise ProbeError("monitor credential metadata did not include the gateway identity")


def read_object():
    try:
        with HTTP.open(f"http://127.0.0.1:{PORT}/{BUCKET}/{OBJECT}", timeout=2) as response:
            return response.status == 200 and response.read(len(CONTENT) + 1) == CONTENT
    except (OSError, urllib.error.URLError):
        return False


def listener_open():
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=1):
            return True
    except OSError:
        return False


def wait_for(predicate, seconds):
    deadline = time.monotonic() + seconds
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)


def seed_object():
    require(wait_for(listener_open, 60), "fixture: gateway port never opened for S3 setup")
    raw = checked(
        "/snap/bin/microceph.radosgw-admin", "user", "create", "--uid=gateway-review",
        "--display-name=Gateway rotation review", timeout=20, message="fixture: could not create S3 user",
    )
    key = json.loads(raw)["keys"][0]
    cfg = STATE / "s3cfg"
    cfg.write_text(f"[default]\naccess_key = {key['access_key']}\nsecret_key = {key['secret_key']}\n")
    source = STATE / OBJECT
    source.write_bytes(CONTENT)
    s3 = ("s3cmd", "-c", str(cfg), "--no-ssl", f"--host=127.0.0.1:{PORT}",
          f"--host-bucket=127.0.0.1:{PORT}/%(bucket)")
    checked(*s3, "mb", f"s3://{BUCKET}", message="fixture: S3 bucket creation failed")
    checked(*s3, "put", "-P", str(source), f"s3://{BUCKET}/{OBJECT}", message="fixture: S3 object upload failed")
    require(read_object(), "fixture: the seeded object was not readable")
    print("fixture: seeded and read the real S3 object")


def unit_property(unit, property_name):
    return checked("systemctl", "show", unit, "--property", property_name, "--value",
                   message="could not inspect the guest systemd unit").strip()


def live_invocation():
    if unit_property(UNIT, "ActiveState") == "active":
        if int(unit_property(UNIT, "MainPID")) > 0:
            return unit_property(UNIT, "InvocationID")
    return ""


def read_from_fresh_gateway(previous):
    invocation = live_invocation()
    return bool(invocation and invocation != previous and read_object() and live_invocation() == invocation)


def restart_and_probe():
    previous = live_invocation()
    checked("systemctl", "stop", UNIT, timeout=45, message="could not stop the prior gateway invocation")
    require(not live_invocation() and not listener_open(), "old gateway invocation is still serving after stop")
    started = run("systemctl", "start", UNIT)
    observe(started.returncode == 0, "gateway start was rejected")
    observe(wait_for(lambda: read_from_fresh_gateway(previous), 40),
            "no fresh gateway invocation served the S3 object")
    print("fresh local gateway invocation served the expected object")


def check_monitor():
    checked(CEPH, "status", message="admin monitor command failed outside the gateway fault")
    print("admin monitor command succeeded independently of the gateway fault")


def establish_baseline():
    current = active_key()
    require(local_key(DATA_KEYRING) == local_key(CONF_KEYRING) == current,
            "fixture: gateway files do not both use the current monitor credential")
    require(not pending_key_exists(), "fixture: monitor already has a pending gateway credential")
    try:
        restart_and_probe()
    except NoObservation as error:
        raise ProbeError("fixture: baseline gateway did not serve on a fresh start") from error
    BASELINE_KEY.write_text(current)
    BASELINE_INVOCATION.write_text(live_invocation())


def daemon_mount_namespace(*args, message):
    pid = int(unit_property(DAEMON, "MainPID"))
    require(pid > 0, "fault setup: MicroCeph control daemon is not running")
    return checked("nsenter", "-t", str(pid), "-m", "--", *args, message=message)


def check_bound_keyring():
    # Use the exact writer target, after verifying it is a mount point and its
    # original bytes are readable. Even an unexpected successful rename would
    # replace it only with a private copy of the same original bytes.
    daemon_mount_namespace("findmnt", "--mountpoint", str(DATA_KEYRING), message="fault setup: keyring is not bind-mounted")
    pid = int(unit_property(DAEMON, "MainPID"))
    original = DATA_KEYRING.read_bytes()
    with tempfile.NamedTemporaryFile(dir=DATA_KEYRING.parent, delete=False) as source:
        source.write(original)
    try:
        # Linux checks whether the destination is a mount point in the caller's
        # namespace. A rename via /proc/PID/root from outside is not equivalent.
        result = run("nsenter", "-t", str(pid), "-m", "--", "env", "LC_ALL=C",
                     "mv", "-fT", "--", source.name, str(DATA_KEYRING))
        require(result.returncode != 0 and "Device or resource busy" in result.stderr,
                "fault setup: replacement did not fail with EBUSY")
    finally:
        Path(source.name).unlink(missing_ok=True)
    require(DATA_KEYRING.read_bytes() == original, "fault setup: original keyring bytes changed")


def arm_stage_fault():
    daemon_mount_namespace("mount", "--bind", str(DATA_KEYRING), str(DATA_KEYRING),
                           message="fault setup: could not bind the keyring in the daemon namespace")
    try:
        check_bound_keyring()
        require(local_key(CONF_KEYRING) == BASELINE_KEY.read_text() and read_object(),
                "fault setup: bind changed the current credential or stopped the gateway")
    except ProbeError:
        remove_stage_fault()
        raise
    print("fault setup: exact keyring replacement returned EBUSY; the original is still readable")


def remove_stage_fault():
    daemon_mount_namespace("umount", str(DATA_KEYRING), message="could not remove the keyring bind mount")
    require(local_key(DATA_KEYRING) == local_key(CONF_KEYRING) == BASELINE_KEY.read_text(),
            "stage fault did not leave the original on-disk credentials intact")
    print("repair: removed the keyring bind mount without modifying the credential")


def rotate():
    result = run(CLI, "auth", "rotate", "--client", ENTITY, "--key-type", "aes256k", timeout=135)
    raw = checked(CLI, "auth", "status", "--json", message="could not query the rotation's terminal state")
    return result, json.loads(raw)


def matching_block(result, status, reason):
    return (result.returncode == 3 and status["state"] == "blocked" and status["stage"] == "rotate_clients"
            and status["target_key_type"] == "aes256k" and reason in status.get("blocker", ""))


def expect_stage_block():
    result, status = rotate()
    require(matching_block(result, status, f"failed to stage pending keyring for {ENTITY}"),
            "fault not exercised: rotation did not block at shared gateway staging")
    blocker = status["blocker"]
    require(str(DATA_KEYRING) in blocker and "device or resource busy" in blocker.lower(),
            "fault not exercised: the reported stage error was not the injected keyring replacement failure")
    require(pending_key_exists() and active_key() == BASELINE_KEY.read_text(),
            "fault not isolated: the monitor did not retain the original active key and a pending replacement")
    require(local_key(DATA_KEYRING) == local_key(CONF_KEYRING) == BASELINE_KEY.read_text(),
            "fault not isolated: the coordinator did not retain its original on-disk key")
    print("rotation blocked at the coordinator's stage write; monitor still has an uncommitted replacement")


def describe_early_stage():
    # The coordinator reaches its own write only after the sole remote RGW
    # acknowledged. Observe whether staging also exposed the pending key on
    # the live path; keeping it off the live path is a valid implementation.
    require(active_key() == BASELINE_KEY.read_text() and pending_key_exists(),
            "stage correlation: the monitor did not retain the original and pending credentials")
    raw = checked(CEPH, "auth", "get-or-create-pending", ENTITY, "-f", "json",
                  message="stage correlation: could not read the already pending credential")

    def strings_at_key(value, name):
        if isinstance(value, dict):
            if isinstance(value.get(name), str):
                yield value[name]
            for child in value.values():
                yield from strings_at_key(child, name)
        if isinstance(value, list):
            for child in value:
                yield from strings_at_key(child, name)

    pending = next(strings_at_key(json.loads(raw), "pending_key"), "")
    require(pending, "stage correlation: the monitor did not return the pending credential")
    actual = local_key(DATA_KEYRING)
    if actual == pending:
        print("earlier gateway live keyring contains the exact pending credential")
    else:
        require(actual == BASELINE_KEY.read_text(), "stage correlation: earlier gateway holds an unrelated credential")
        print("earlier gateway live keyring still contains the original credential")


def describe_stage_outcome():
    state = "retained" if active_key() == BASELINE_KEY.read_text() else "retired"
    print(f"after fresh gateway starts, monitor {state} the unstaged gateway's original credential")


def local_committed():
    current = active_key()
    if current == BASELINE_KEY.read_text() or pending_key_exists():
        return False
    try:
        return local_key(DATA_KEYRING) == local_key(CONF_KEYRING) == current
    except (FileNotFoundError, ProbeError):
        return False


def resume_rotation():
    result, status = rotate()
    observe(result.returncode == 0 and status["state"] == "completed" and status["stage"] == "finish_safely"
            and status["target_key_type"] == "aes256k" and not status.get("blocker")
            and f"Successfully rotated key for {ENTITY}" in result.stdout,
            "repair retry did not reach completed gateway rotation")
    print("repair retry completed gateway rotation")


def check_committed():
    require(local_committed(), "fault not isolated: both local keyring paths must hold the committed replacement")
    print("both on-disk keyring paths hold the committed replacement")


def fresh_committed_gateway():
    # Exercise the real process even if the resume left mismatched keyrings.
    committed = local_committed()
    restart_and_probe()
    observe(committed, "gateway served, but its on-disk keyrings were not both the committed replacement")


def install_reload_fault():
    DROP_IN.parent.mkdir(parents=True, exist_ok=True)
    ATTEMPT.unlink(missing_ok=True)
    with DROP_IN.open("x") as out:
        out.write(f"[Service]\nExecStartPre=/usr/bin/touch {ATTEMPT}\nExecStartPre=/usr/bin/false\nRestart=no\n")
    checked("systemctl", "daemon-reload", message="fault setup: could not load the gateway unit override")


def remove_reload_fault():
    DROP_IN.unlink(missing_ok=True)
    checked("systemctl", "daemon-reload", message="could not remove the gateway unit override")
    checked("systemctl", "reset-failed", UNIT, message="could not reset the repaired gateway unit")


def check_reload_fault():
    require(ATTEMPT.is_file() and unit_property(UNIT, "ActiveState") == "failed" and not listener_open(),
            "fault not exercised: injected ExecStartPre did not fail the remote service start")
    print("remote ExecStartPre was reached and the service is failed with no listener")


def arm_reload_fault():
    install_reload_fault()
    try:
        result = run("snap", "restart", "--reload", "microceph.rgw", timeout=70)
        require(result.returncode != 0, "fault setup: snap restart unexpectedly succeeded")
        check_reload_fault()
    finally:
        remove_reload_fault()
    try:
        restart_and_probe()
    except NoObservation as error:
        raise ProbeError("fault setup: gateway did not recover after the rehearsal") from error
    install_reload_fault()
    require(not ATTEMPT.exists() and read_object(), "fault setup: arming the override interrupted the live remote gateway")
    print("fault setup: remote restart failure was rehearsed and rearmed while RGW serves normally")


def expect_reload_block():
    result, status = rotate()
    require(matching_block(result, status, f"failed to activate rotated credential for {ENTITY}")
            and "failed to reload service rgw" in status["blocker"],
            "fault not exercised: rotation did not report a gateway reload blocker after commit")
    print("rotation reported the injected activation failure after commit")


def probe_rotation_restart():
    previous = BASELINE_INVOCATION.read_text()
    observe(wait_for(lambda: read_from_fresh_gateway(previous), 20),
            "rotation did not leave a fresh coordinator gateway serving the object")
    print("rotation restarted the coordinator and its new invocation served the object")


def main():
    os.umask(0o077)
    STATE.mkdir(mode=0o700, exist_ok=True)
    actions = (
        join, check_monitor, seed_object, establish_baseline, restart_and_probe, fresh_committed_gateway,
        arm_stage_fault, remove_stage_fault, expect_stage_block, describe_early_stage,
        describe_stage_outcome, resume_rotation, arm_reload_fault, check_reload_fault, remove_reload_fault,
        expect_reload_block, check_committed, probe_rotation_restart,
    )
    action = {fn.__name__.replace("_", "-"): fn for fn in actions}.get(sys.argv[1])
    require(action, "unknown gateway probe action")
    action()


if __name__ == "__main__":
    try:
        main()
    except NoObservation as error:
        print(f"observed: {error}")
        sys.exit(10)
    except ProbeError as error:
        print(f"probe prerequisite: {error}")
        sys.exit(2)
    except Exception as error:
        # Exception payloads can carry command arguments or raw auth JSON.
        print(f"probe could not run: {type(error).__name__}")
        sys.exit(2)
