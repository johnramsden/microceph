*** Settings ***
Documentation    Shared RGW CephX rotation on independent disposable members, verified through fresh gateway processes and real S3 object reads.
Resource         ../resources/microceph_harness.resource
Test Setup       Create Gateway Fixture
Test Teardown    Destroy Gateway Fixture
Test Tags        multi-node    auth    rotation    rgw    lxd    integration

*** Variables ***
${GATEWAY_PROBE}    /root/review_gateway.py
${RGW_VM_DISK}      12GiB

*** Test Cases ***
Test Failed Gateway Staging Preserves Fresh Authentication And Resumes
    [Documentation]    Break the coordinator's atomic keyring replacement after the remote gateway stages, restart the remote, and verify the unstaged coordinator can still freshly serve. Repair and exercise both consumers even if either safety check fails.
    [Tags]    review-1-stage
    Gateway Action    ${COORDINATOR}    arm-stage-fault
    TRY
        Gateway Action    ${COORDINATOR}    expect-stage-block    170
        # This is the only remote gateway. The failed local write is reached
        # only after it acknowledged staging, without committing the key.
        Gateway Action    ${REMOTE}    describe-early-stage
        ${early}=    Observe Gateway    ${REMOTE}    restart-and-probe
        ${unstaged}=    Observe Gateway    ${COORDINATOR}    restart-and-probe
        Gateway Action    ${WITNESS}    check-monitor
        Gateway Action    ${COORDINATOR}    describe-stage-outcome
    FINALLY
        Gateway Action    ${COORDINATOR}    remove-stage-fault
    END
    ${resumed}=    Observe Gateway    ${COORDINATOR}    resume-rotation    200
    ${coordinator}=    Observe Gateway    ${COORDINATOR}    fresh-committed-gateway
    ${remote}=    Observe Gateway    ${REMOTE}    fresh-committed-gateway
    Run Keyword And Continue On Failure    Should Be True    ${early}
    ...    msg=REVIEW-1-STAGE: Expected the staged gateway to serve after restart; no fresh object read succeeded.
    Run Keyword And Continue On Failure    Should Be True    ${unstaged}
    ...    msg=REVIEW-1-STAGE: Expected the unstaged gateway to serve after the earlier gateway restarted; no fresh object read succeeded.
    Run Keyword And Continue On Failure    Should Be True    ${resumed}
    ...    msg=REVIEW-1-STAGE: Expected repaired rotation to complete; no successful completion was observed.
    Run Keyword And Continue On Failure    Should Be True    ${coordinator}
    ...    msg=REVIEW-1-STAGE: Expected the coordinator to serve with its committed on-disk key after repair; no fresh committed-key object read succeeded.
    Run Keyword And Continue On Failure    Should Be True    ${remote}
    ...    msg=REVIEW-1-STAGE: Expected the remote gateway to serve with its committed on-disk key after repair; no fresh committed-key object read succeeded.

Test Gateway Reload Failure Does Not Skip Healthy Consumers
    [Documentation]    Reject only the remote gateway's service restart after both keyrings stage and the monitor commits. The coordinator must still restart and serve using the committed key; the remote must recover from its own keyring once repaired.
    [Tags]    review-1-reload
    Gateway Action    ${REMOTE}    arm-reload-fault    140
    TRY
        Gateway Action    ${COORDINATOR}    expect-reload-block    150
        Gateway Action    ${REMOTE}    check-reload-fault
        Gateway Action    ${REMOTE}    check-committed
        Gateway Action    ${COORDINATOR}    check-committed
        ${coordinator}=    Observe Gateway    ${COORDINATOR}    probe-rotation-restart
    FINALLY
        Gateway Action    ${REMOTE}    remove-reload-fault
    END
    ${remote}=    Observe Gateway    ${REMOTE}    fresh-committed-gateway
    Run Keyword And Continue On Failure    Should Be True    ${coordinator}
    ...    msg=REVIEW-1-RELOAD: Expected the coordinator to restart and serve despite the remote reload failure; no fresh coordinator object read succeeded.
    Should Be True    ${remote}
    ...    msg=REVIEW-1-RELOAD: Expected the repaired remote gateway to serve using its committed on-disk key; no fresh committed-key object read succeeded.

*** Keywords ***
Create Gateway Fixture
    ${suffix}=    Evaluate    uuid.uuid4().hex[:12]    modules=uuid
    Set Test Variable    \${COORDINATOR}    gw-review-${suffix}-coord
    Set Test Variable    \${REMOTE}    gw-review-${suffix}-remote
    Set Test Variable    \${WITNESS}    gw-review-${suffix}-mon
    ${members}=    Create List    ${COORDINATOR}    ${REMOTE}    ${WITNESS}
    Set Test Variable    \${GATEWAY_MEMBERS}    ${members}
    FOR    ${vm}    IN    @{GATEWAY_MEMBERS}
        Launch Guest Test VM    ${vm}
        Copy Snap To VM    vm_name=${vm}
        Install MicroCeph From Local Snap    vm_name=${vm}
        Wait For MicroCeph Control Socket    tries=36    vm_name=${vm}
        ${copy}=    Run Process    lxc    file    push    ${CURDIR}/review_gateway.py    ${vm}${GATEWAY_PROBE}    timeout=60s
        Should Be Equal As Integers    ${copy.rc}    0    msg=Gateway fixture: failed to copy the guest probe to ${vm}.
    END
    Apt Update    vm_name=${COORDINATOR}
    Apt Install    s3cmd    vm_name=${COORDINATOR}
    Run In VM And Check    sudo microceph cluster bootstrap    300    vm_name=${COORDINATOR}
    FOR    ${vm}    IN    ${REMOTE}    ${WITNESS}
        # Pass the single-use join token over stdin; neither Robot nor its logs see it.
        ${join}=    Run Process    bash    -o    pipefail    -c
        ...    lxc exec -n ${COORDINATOR} -- /snap/bin/microceph cluster add ${vm} 2>/dev/null | lxc exec --mode non-interactive ${vm} -- /usr/bin/python3 ${GATEWAY_PROBE} join
        ...    timeout=310s
        Should Be Equal As Integers    ${join.rc}    0    msg=Gateway fixture: ${vm} did not join.
    END
    Wait For Cluster Members In VM    @{GATEWAY_MEMBERS}    vm_name=${COORDINATOR}
    FOR    ${vm}    IN    @{GATEWAY_MEMBERS}
        Run In VM And Check    sudo microceph disk add loop,1G,1    300    vm_name=${vm}
    END
    Wait For OSD Count In VM    3    vm_name=${COORDINATOR}
    Wait For Cluster Health OK In VM    vm_name=${COORDINATOR}    ignore_checks=MON_CLOCK_SKEW
    FOR    ${vm}    IN    ${COORDINATOR}    ${REMOTE}
        Run In VM And Check    sudo microceph enable rgw --port 8080    120    vm_name=${vm}
    END
    Gateway Action    ${COORDINATOR}    seed-object    150
    FOR    ${vm}    IN    ${COORDINATOR}    ${REMOTE}
        Gateway Action    ${vm}    establish-baseline    100
    END

Destroy Gateway Fixture
    # The shared teardown dumps service journals on failure. The guest probe is
    # the only source of diagnostics here so raw auth output never leaves a VM.
    ${members}=    Get Variable Value    \${GATEWAY_MEMBERS}    ${None}
    IF    $members is None    RETURN
    FOR    ${vm}    IN    @{members}
        Run Process    lxc    delete    ${vm}    --force    timeout=60s
    END

Gateway Action
    [Arguments]    ${vm}    ${action}    ${timeout}=65
    Run In VM And Check    /usr/bin/python3 ${GATEWAY_PROBE} ${action}    ${timeout}    vm_name=${vm}

Observe Gateway
    [Arguments]    ${vm}    ${action}    ${timeout}=95
    ${result}=    Run In VM    /usr/bin/python3 ${GATEWAY_PROBE} ${action}    ${timeout}    vm_name=${vm}
    Should Be True    $result.rc in (0, 10)    msg=Gateway probe did not obtain an observation (${vm}, ${action}); this is not a rotation result.
    RETURN    ${{ $result.rc == 0 }}
