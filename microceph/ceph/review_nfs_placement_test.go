package ceph

import (
	"context"
	"database/sql"
	"testing"

	"github.com/canonical/lxd/shared"
	cluster "github.com/canonical/microcluster/v3/microcluster/db"
	mcTypes "github.com/canonical/microcluster/v3/microcluster/types"
	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/canonical/microceph/microceph/database"
	"github.com/canonical/microceph/microceph/interfaces"
	"github.com/canonical/microceph/microceph/mocks"
)

// TestReviewNFSPlacementRotation exercises both rotation paths against the
// placement written by MicroCeph, not a mocked list of NFS service members.
func TestReviewNFSPlacementRotation(t *testing.T) {
	ctx := mcTypes.ContextWithLogger(context.Background())
	db, err := sql.Open("sqlite3", ":memory:?_foreign_keys=on")
	require.NoError(t, err)
	db.SetMaxOpenConns(1)
	t.Cleanup(func() { _ = db.Close() })
	_, err = db.Exec(`CREATE TABLE core_cluster_members (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL);
		INSERT INTO core_cluster_members VALUES (1, 'node-a');`)
	require.NoError(t, err)
	adapter := &sqliteTxAdapter{db: db}
	for i, migrate := range database.SchemaExtensions {
		err = adapter.Transaction(ctx, migrate)
		require.NoErrorf(t, err, "schema extension %d", i+1)
	}
	require.NoError(t, cluster.PrepareStmts(db, true))
	state := interfaces.CephState{State: &mocks.MockState{ClusterName: "node-a", Cert: &shared.CertInfo{}, DBObj: adapter}}
	placement := NFSServicePlacement{ClusterID: "review-cluster", BindAddress: "0.0.0.0", BindPort: 2049}
	require.NoError(t, placement.DbUpdate(ctx, state))
	grouped, err := database.GroupedServicesQuery.GetGroupedServices(ctx, state)
	require.NoError(t, err)
	require.Len(t, grouped, 1)
	require.Equal(t, "nfs", grouped[0].Service)
	require.Equal(t, placement.ClusterID, grouped[0].GroupID)
	require.Equal(t, "node-a", grouped[0].Member)

	// Only the Ceph inventory and operations are simulated. Record which
	// clients would receive a rotation request without contacting daemons.
	const server = "client.nfs.review-cluster.node-a"
	const export = "client.nfs.review-cluster.export-vol.deadbeef"
	origDump, origInspect, origRotate := dumpAuthKeysFunc, inspectClientSessionAdvisoriesFunc, rotateSingleClientKeyFunc
	t.Cleanup(func() {
		dumpAuthKeysFunc, inspectClientSessionAdvisoriesFunc, rotateSingleClientKeyFunc = origDump, origInspect, origRotate
	})
	dumpAuthKeysFunc = func(context.Context) ([]AuthKeyEntry, error) {
		return []AuthKeyEntry{
			{EntityName: server, EntityType: "client", KeyType: "aes"},
			{EntityName: export, EntityType: "client", KeyType: "aes"},
		}, nil
	}
	inspectClientSessionAdvisoriesFunc = func(context.Context, string) (map[string]string, error) { return nil, nil }

	check := func(t *testing.T) {
		var dispatched []string
		rotateSingleClientKeyFunc = func(_ context.Context, _ interfaces.StateInterface, name, _ string) error {
			dispatched = append(dispatched, name)
			return nil
		}
		result, err := RotateManagedClients(ctx, state, "aes256k", nil, nil)
		require.NoError(t, err)
		t.Logf("dispatched=%v unmanaged=%v", dispatched, result.UnmanagedClients)
		assert.Equal(t, []string{server}, dispatched, "full rotation must reach the NFS server")
		assert.Equal(t, []string{export}, result.UnmanagedClients, "only the export needs manual rotation")
		_, err = validateSingleClientTarget(ctx, state, server)
		assert.NoError(t, err, "--client must accept the placed NFS server")
		_, err = validateSingleClientTarget(ctx, state, export)
		assert.ErrorContains(t, err, "not managed")
	}
	t.Run("actual_placement", check)
	t.Run("control_with_extra_plain_service", func(t *testing.T) {
		// Add only the row assumed by TestRotateManagedClientsNFSExportClassification.
		err := adapter.Transaction(ctx, func(ctx context.Context, tx *sql.Tx) error {
			_, err := database.CreateService(ctx, tx, database.Service{Member: "node-a", Service: "nfs"})
			return err
		})
		require.NoError(t, err)
		check(t)
	})
}
