*** Settings ***
Documentation    Single-node, consumer-visible CephX review regressions. Each test owns a fresh VM.
Resource         ../resources/microceph_harness.resource
Test Teardown    Delete Client Review VM
Test Tags        single-node    auth    rotation    lxd    integration

*** Test Cases ***
Documented NFS Export Survives Full CephX Rotation
    [Documentation]    Accept a migrated and usable export, or an explicit manual blocker that leaves it usable.
    [Tags]    review-2
    [Setup]    Prepare Client Review VM    nfs
    Install NFS Review Client
    Check Client Rotation Contract    2

Authorized Legacy AES Full Rotation Completes Or Refuses Safely
    [Documentation]    An allowed aes target must complete or be explicitly rejected before changing credentials, policy, or running daemons.
    [Tags]    review-4
    [Setup]    Prepare Client Review VM    aes
    Check Client Rotation Contract    4

Missing Key Type Does Not Lock Out Corrected Rotation
    [Documentation]    Submit the corrected CLI command immediately after validation rejects the first one, with the real dqlite lock enabled.
    [Tags]    review-5
    [Setup]    Prepare Client Review VM    lock
    Check Client Rotation Contract    5

Operator Bootstrap Client Retains Working Credential
    [Documentation]    A fresh backup client using the unchanged, operator-held keyring must still read its object after full rotation.
    [Tags]    review-8
    [Setup]    Prepare Client Review VM    bootstrap
    Check Client Rotation Contract    8

*** Keywords ***
Prepare Client Review VM
    [Arguments]    ${case}
    ${nonce}=    Evaluate    uuid.uuid4().hex[:12]    modules=uuid
    ${instance}=    Set Variable    microceph-cephx-review-${case}-${nonce}
    Set Test Variable    \${REVIEW_CLIENT_VM}    ${instance}
    Launch Outer Test VM    vm_name=${instance}
    Copy Snap To VM
    Install And Bootstrap MicroCeph
    IF    $case in ('nfs', 'bootstrap')
        # RADOS and CephFS need writable replicated pools, not merely an up OSD.
        Run In VM And Check    sudo microceph disk add loop,1G,3    180
        Wait For OSD Count Up In    3
    ELSE
        Run In VM And Check    sudo microceph disk add loop,5G,1    120
        Wait For OSD Count Up In    1
    END
    ${copy}=    Run Process    lxc    file    push    ${CURDIR}/client_rotation.py    ${instance}/root/client_rotation.py    timeout=60s    on_timeout=kill
    Should Be Equal As Integers    ${copy.rc}    0    msg=INFRA: could not install the client review scenarios in the guest.

Install NFS Review Client
    Run In VM And Check    sudo apt-get update    120
    Run In VM And Check    sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y nfs-common    300

Check Client Rotation Contract
    [Arguments]    ${issue}
    ${result}=    Run In VM    sudo python3 /root/client_rotation.py ${issue}    1000
    ${message}=    Set Variable    ${result.stdout.strip()}
    IF    $result.rc == 1 and $message.startswith('REVIEW-' + $issue + ':')
        Fail    ${message}
    END
    IF    $result.rc == 2 and $message.startswith('INFRA:')
        Fail    ${message}
    END
    Should Be True    $result.rc == 0 and $message.startswith('PASS:')    msg=INFRA: guest scenario did not return a recognized result.

Delete Client Review VM
    # No generic teardown: it collects daemon logs that may contain credentials and detaches host loops.
    ${instance}=    Get Variable Value    \${REVIEW_CLIENT_VM}    ${EMPTY}
    IF    $instance
        Run Process    lxc    delete    --force    ${instance}    timeout=90s    on_timeout=kill
        ${remaining}=    Run Process    lxc    list    ${instance}    --format    csv    -c    n    timeout=30s    on_timeout=kill
        Should Be True    $remaining.rc == 0 and $instance not in $remaining.stdout.splitlines()    msg=INFRA: could not confirm deletion of the review VM.
    END
