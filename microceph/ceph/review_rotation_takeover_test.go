package ceph

import (
	"context"
	"database/sql"
	"errors"
	"testing"
	"time"

	mcTypes "github.com/canonical/microcluster/v3/microcluster/types"
	"github.com/stretchr/testify/require"

	"github.com/canonical/microceph/microceph/database"
	"github.com/canonical/microceph/microceph/interfaces"
	"github.com/canonical/microceph/microceph/mocks"
)

// TestReviewRotationTakeover models a suspended coordinator returning from a
// Ceph operation before its heartbeat notices that another worker took over.
// Only Ceph calls are replaced; the pipeline and database writes are real.
func TestReviewRotationTakeover(t *testing.T) {
	for _, tc := range []struct {
		name  string
		stage string
	}{
		{"resume_during_activation", database.AuthRotationStageActivateAndCheck},
		{"new_run_during_finalization", database.AuthRotationStageFinishSafely},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx := mcTypes.ContextWithLogger(context.Background())
			db := &sqliteTxAdapter{db: newAuthRotationSQLiteDB(t)}
			state := interfaces.CephState{State: &mocks.MockState{ClusterName: "node-a", DBObj: db}}
			readRecord := func() *database.AuthRotationRecord {
				t.Helper()
				var rec *database.AuthRotationRecord
				err := db.Transaction(ctx, func(ctx context.Context, tx *sql.Tx) error {
					var err error
					rec, err = database.GetAuthRotation(ctx, tx)
					return err
				})
				require.NoError(t, err)
				return rec
			}
			acquire := func(token int64, client string, resume bool) {
				t.Helper()
				err := db.Transaction(ctx, func(ctx context.Context, tx *sql.Tx) error {
					ok, err := database.TryAcquireAuthRotationLock(ctx, tx, token, token-int64(authRotationLockLease))
					require.NoError(t, err)
					require.True(t, ok)
					_, resumed, err := database.InitOrResumeAuthRotation(ctx, tx, "aes256k", client)
					require.NoError(t, err)
					require.Equal(t, resume, resumed)
					return nil
				})
				require.NoError(t, err)
			}

			// Backdate A's lease instead of sleeping through a real expiry.
			a := time.Now().Add(-authRotationLockLease - time.Second).UnixNano()
			acquire(a, "", false)
			err := db.Transaction(ctx, func(ctx context.Context, tx *sql.Tx) error {
				return database.SetAuthRotationStage(ctx, tx, tc.stage, "{}")
			})
			require.NoError(t, err)
			old := readRecord()
			require.Equal(t, a, old.ApplyLockToken)

			var before *database.AuthRotationRecord
			takeover := func(context.Context, string) error {
				if tc.stage == database.AuthRotationStageFinishSafely {
					// An operator aborts the abandoned run and starts a different one.
					_, aborted, err := AbortAuthRotation(ctx, state)
					require.NoError(t, err)
					require.True(t, aborted)
					acquire(time.Now().UnixNano(), "client.radosgw.gateway", false)
				} else {
					acquire(time.Now().UnixNano(), "", true)
				}
				before = readRecord()
				require.NotEqual(t, a, before.ApplyLockToken)
				require.Equal(t, database.AuthRotationStateInProgress, before.State)

				// Control: the lock-checked writer refuses A's stale token.
				err := db.Transaction(ctx, func(ctx context.Context, tx *sql.Tx) error {
					written, err := database.PersistRotationRecordIfLocked(ctx, tx, a, *old)
					require.NoError(t, err)
					require.False(t, written)
					return nil
				})
				require.NoError(t, err)
				require.Equal(t, before, readRecord())
				return nil
			}

			origActivate, origSwitch := activateAndCheckFunc, switchServiceAuthenticationFunc
			origDump, origDisallow := dumpAuthKeysFunc, disallowInsecureLegacyCiphersFunc
			t.Cleanup(func() {
				activateAndCheckFunc, switchServiceAuthenticationFunc = origActivate, origSwitch
				dumpAuthKeysFunc, disallowInsecureLegacyCiphersFunc = origDump, origDisallow
			})
			activateAndCheckFunc = takeover
			disallowInsecureLegacyCiphersFunc = takeover
			dumpAuthKeysFunc = func(context.Context) ([]AuthKeyEntry, error) {
				return []AuthKeyEntry{{EntityName: "client.admin", EntityType: "client", KeyType: "aes256k"}}, nil
			}
			switchServiceAuthenticationFunc = func(context.Context, string) error {
				return errors.New("stop after the first post-takeover stage transition")
			}

			// A may report a lost lease or a stage failure. What matters to B
			// and the polling CLI is that A cannot change B's persisted record.
			_, err = runAuthRotationPipeline(ctx, state, old, old.TargetKeyType, func() int64 { return a })
			require.NotNil(t, before, "pipeline did not reach takeover: %v", err)
			after := readRecord()
			t.Logf("client=%q before=%s/%s after=%s/%s", before.ClientName, before.State, before.Stage, after.State, after.Stage)
			require.Equal(t, before, after, "a stale coordinator must not modify the new owner's rotation")
		})
	}
}
