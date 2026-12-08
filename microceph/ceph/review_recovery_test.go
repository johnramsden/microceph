//go:build review897

package ceph

import (
	"context"
	"database/sql"
	"errors"
	"net/url"
	"slices"
	"testing"
	"time"

	mcTypes "github.com/canonical/microcluster/v3/microcluster/types"
	"github.com/stretchr/testify/mock"
	"github.com/stretchr/testify/require"

	"github.com/canonical/microceph/microceph/api/types"
	"github.com/canonical/microceph/microceph/common"
	"github.com/canonical/microceph/microceph/database"
	"github.com/canonical/microceph/microceph/interfaces"
	"github.com/canonical/microceph/microceph/mocks"
)

func reviewAuthRunner(t *testing.T) *mocks.Runner {
	t.Helper()
	original := common.ProcessExec
	runner := mocks.NewRunner(t)
	common.ProcessExec = runner
	t.Cleanup(func() { common.ProcessExec = original })
	return runner
}

func TestReviewAuthStatusPreservesSavedBlockerWhenCephUnavailable(t *testing.T) {
	ctx := mcTypes.ContextWithLogger(context.Background())
	db := &sqliteTxAdapter{db: newAuthRotationSQLiteDB(t)}
	state := interfaces.CephState{State: &mocks.MockState{ClusterName: "node-a", DBObj: db}}
	saved := database.AuthRotationRecord{
		State:         database.AuthRotationStateBlocked,
		Stage:         database.AuthRotationStageProtectAdmin,
		TargetKeyType: "aes256k",
		Blocker:       "Recover access using /var/snap/microceph/common/admin-recovery.keyring",
		Detail:        "Admin credential recovery is required before continuing",
	}
	require.NoError(t, db.Transaction(ctx, func(ctx context.Context, tx *sql.Tx) error {
		return database.SetAuthRotation(ctx, tx, saved)
	}))

	monitorUnavailable := errors.New("Ceph monitor unavailable")
	runner := reviewAuthRunner(t)
	runner.On("RunCommandContext", mock.Anything, "ceph", "auth", "dump-keys", "-f", "json").Return("", monitorUnavailable).Once()
	runner.On("RunCommandContext", mock.Anything, "ceph", "health", "detail", "-f", "json").Return("", monitorUnavailable).Maybe()

	// A non-nil error makes the API discard this response, even if the Go
	// value still contains the fields that were read from the database.
	status, err := BuildAuthStatus(ctx, state)
	if errors.Is(err, monitorUnavailable) {
		t.Fatal("REVIEW-7: expected saved rotation status with live key information unavailable; observed a fatal status error")
	}
	require.NoError(t, err)
	require.Equal(t, saved.State, status.State)
	require.Equal(t, saved.Stage, status.Stage)
	require.Equal(t, saved.Blocker, status.Blocker)
	require.Equal(t, saved.TargetKeyType, status.TargetKeyType)
	require.Equal(t, saved.Detail, status.Detail)
	require.Empty(t, status.ClientDistribution)
	require.Empty(t, status.ServiceDistribution)
}

func TestReviewAuthStatusKeepsRecordReadFailureFatal(t *testing.T) {
	ctx := mcTypes.ContextWithLogger(context.Background())
	db := newAuthRotationSQLiteDB(t)
	state := interfaces.CephState{State: &mocks.MockState{ClusterName: "node-a", DBObj: &sqliteTxAdapter{db: db}}}
	_, err := db.ExecContext(ctx, "DELETE FROM auth_rotation WHERE id = 1")
	require.NoError(t, err)
	reviewAuthRunner(t) // A failed singleton read must not fall back to live Ceph.

	_, err = BuildAuthStatus(ctx, state)
	require.ErrorIs(t, err, sql.ErrNoRows)
}

func claimReviewRotationLease(ctx context.Context, tx *sql.Tx, token int64) error {
	claimed, err := database.TryAcquireAuthRotationLock(ctx, tx, token, token-int64(authRotationLockLease))
	if err != nil {
		return err
	}
	if !claimed {
		return errors.New("fixture could not acquire the rotation lease")
	}
	return nil
}

// Keep the production fan-out and pipeline in the test. Only the member RPC
// boundary stands in for another node's daemon operations and acknowledgment.
type reviewRotationConnector struct {
	mcTypes.Connector
	members mcTypes.Clients
}

func (c reviewRotationConnector) Cluster(bool) (mcTypes.Clients, error) {
	return c.members, nil
}

type reviewRotationMember struct {
	mcTypes.Client
	t        *testing.T
	name     string
	restarts int
	before   func() error
}

func (m *reviewRotationMember) Query(_ context.Context, method string, prefix mcTypes.EndpointPrefix, path *url.URL, in any, out any) error {
	m.t.Helper()
	require.Equal(m.t, "POST", method)
	require.Equal(m.t, types.ExtendedPathPrefix, prefix)
	require.Equal(m.t, "/auth/rotate/member", path.Path)
	req, ok := in.(*types.MemberAuthRotateRequest)
	require.True(m.t, ok, "expected a per-member daemon rotation request")
	require.Equal(m.t, "aes256k", req.KeyType)
	if !slices.Contains(req.Skip, m.name) {
		if m.before != nil {
			if err := m.before(); err != nil {
				return err
			}
		}
		m.restarts++
	}
	resp, ok := out.(*types.MemberAuthRotateResponse)
	require.True(m.t, ok, "expected a per-member daemon rotation response")
	resp.Hostname = m.name
	return nil
}

func TestReviewAuthRotationResumeSkipsAcknowledgedMemberAfterInterruption(t *testing.T) {
	for _, tc := range []struct {
		name      string
		interrupt bool
	}{
		{name: "reported_member_failure"},
		{name: "simulated_coordinator_interruption", interrupt: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Setenv("SNAP_COMMON", t.TempDir()) // No daemons or keyrings on the coordinator.
			ctx := mcTypes.ContextWithLogger(context.Background())
			db := &sqliteTxAdapter{db: newAuthRotationSQLiteDB(t)}
			runner := reviewAuthRunner(t)
			runner.On("RunCommandContext", mock.Anything, "ceph", "auth", "get", "mon.").Return("[mon.]\n", nil).Maybe()
			// Stop at the next stage; do not exercise client rotation or cipher policy.
			activationUnavailable := errors.New("fixture ends at daemon activation check")
			runner.On("RunCommandContext", mock.Anything, "ceph", "health", "detail", "-f", "json").Return("", activationUnavailable).Once()

			initialToken := time.Unix(1700000000, 0).UnixNano()
			first := &database.AuthRotationRecord{
				State:         database.AuthRotationStateInProgress,
				Stage:         database.AuthRotationStageRotateDaemons,
				TargetKeyType: "aes256k",
				StepProgress:  (&AuthRotationProgress{MonRotated: true}).String(),
			}
			require.NoError(t, db.Transaction(ctx, func(ctx context.Context, tx *sql.Tx) error {
				if err := claimReviewRotationLease(ctx, tx, initialToken); err != nil {
					return err
				}
				return database.SetAuthRotation(ctx, tx, *first)
			}))

			b := &reviewRotationMember{t: t, name: "node-b"}
			c := &reviewRotationMember{t: t, name: "node-c"}
			connector := reviewRotationConnector{members: mcTypes.Clients{b, c}}
			firstState := interfaces.CephState{State: &mocks.MockState{ClusterName: "node-a", DBObj: db, ConnectorObj: connector}}
			memberFailure := errors.New("fixture member RPC returned an error")
			interruption := errors.New("fixture interrupted the coordinator during node-c RPC")
			c.before = func() error {
				require.Equal(t, 1, b.restarts, "node-b must have completed before the node-c RPC begins")
				if tc.interrupt {
					// Unwind the real fan-out and pipeline without a returned stage
					// error. This runs Go defers: it is not an OS or daemon crash.
					panic(interruption)
				}
				return memberFailure
			}
			firstAttempt := func() error {
				_, err := runAuthRotationPipeline(ctx, firstState, first, first.TargetKeyType, func() int64 { return initialToken })
				return err
			}
			if tc.interrupt {
				require.PanicsWithValue(t, interruption, func() { _ = firstAttempt() })
			} else {
				require.ErrorIs(t, firstAttempt(), memberFailure)
			}
			require.Equal(t, 1, b.restarts)
			require.Zero(t, c.restarts)

			// Discard the old worker's record and resume from the singleton with
			// a fresh lock token. Advance the lease cutoff rather than waiting.
			resumeToken := initialToken + int64(authRotationLockLease+time.Second)
			storedState := database.AuthRotationStateFailed
			if tc.interrupt {
				storedState = database.AuthRotationStateInProgress
			}
			var stored, resumed *database.AuthRotationRecord
			var resuming bool
			require.NoError(t, db.Transaction(ctx, func(ctx context.Context, tx *sql.Tx) error {
				if !tc.interrupt {
					released, err := database.ReleaseAuthRotationLock(ctx, tx, initialToken)
					if err != nil {
						return err
					}
					if !released {
						return errors.New("fixture could not release the first attempt's lease")
					}
				}
				if err := claimReviewRotationLease(ctx, tx, resumeToken); err != nil {
					return err
				}
				var err error
				stored, err = database.GetAuthRotation(ctx, tx)
				if err != nil {
					return err
				}
				resumed, resuming, err = database.InitOrResumeAuthRotation(ctx, tx, "aes256k", "")
				return err
			}))
			require.True(t, resuming)
			require.Equal(t, storedState, stored.State)
			require.Equal(t, database.AuthRotationStageRotateDaemons, stored.Stage)
			c.before = nil
			resumeState := interfaces.CephState{State: &mocks.MockState{ClusterName: "node-a", DBObj: db, ConnectorObj: connector}}
			_, err := runAuthRotationPipeline(ctx, resumeState, resumed, resumed.TargetKeyType, func() int64 { return resumeToken })
			require.ErrorIs(t, err, activationUnavailable)
			require.Equal(t, 1, c.restarts, "resume must rotate the unfinished member")
			if tc.interrupt && b.restarts > 1 {
				t.Fatal("REVIEW-9: expected resume to skip the acknowledged member; observed a repeated member restart request")
			}
			require.Equal(t, 1, b.restarts, "resume must not restart the acknowledged member")
		})
	}
}
