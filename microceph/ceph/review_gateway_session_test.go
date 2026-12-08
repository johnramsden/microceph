//go:build review897

package ceph

import (
	"context"
	"fmt"
	"path/filepath"
	"testing"
	"time"

	"github.com/canonical/lxd/shared/api"
	"github.com/stretchr/testify/mock"
	"github.com/stretchr/testify/require"

	"github.com/canonical/microceph/microceph/interfaces"
	"github.com/canonical/microceph/microceph/mocks"
)

func TestReviewGatewayActivationRejectsForeignSession(t *testing.T) {
	const (
		entity      = "client.radosgw.gateway"
		localAddr   = "192.0.2.10"
		foreignAddr = "192.0.2.11"
	)
	root := t.TempDir()
	t.Setenv("SNAP_COMMON", root)
	t.Setenv("SNAP_DATA", filepath.Join(root, "current"))
	state := interfaces.CephState{State: &mocks.MockState{
		ClusterName: "gateway-a",
		URL:         api.NewURL().Host(localAddr + ":7443"),
	}}

	timeout, interval := sessionUptakeTimeout, sessionUptakePollInterval
	t.Cleanup(func() {
		sessionUptakeTimeout, sessionUptakePollInterval = timeout, interval
	})
	sessionUptakeTimeout, sessionUptakePollInterval = 20*time.Millisecond, time.Millisecond

	for _, tc := range []struct {
		name string
		addr string
	}{
		{name: "local_gateway_authenticates", addr: localAddr},
		{name: "only_other_gateway_authenticates", addr: foreignAddr},
	} {
		t.Run(tc.name, func(t *testing.T) {
			runner := reviewAuthRunner(t)
			// The gateways share the entity. Only the fresh session's source
			// differs between the positive control and the regression case.
			stale := fmt.Sprintf(`{"name":%q,"entity_name":%q,"global_id":4100,"remote_host":%q,"authenticated":true,"open":true}`,
				entity, entity, localAddr)
			fresh := fmt.Sprintf(`{"name":%q,"entity_name":%q,"global_id":4101,"remote_host":%q,"authenticated":true,"open":true}`,
				entity, entity, tc.addr)
			snapshot := runner.On("RunCommandContext", mock.Anything, "ceph", "tell", "mon.*", "sessions", "-f", "json").Return("["+stale+"]", nil).Once()
			reload := runner.On("RunCommand", "snapctl", "restart", "--reload", "microceph.rgw").Return("", nil).Once().NotBefore(snapshot)
			active := runner.On("RunCommand", "snapctl", "services", "microceph.rgw").Return("microceph.rgw enabled active", nil).Once().NotBefore(reload)
			sawFreshSession := false
			runner.On("RunCommandContext", mock.Anything, "ceph", "tell", "mon.*", "sessions", "-f", "json").
				Return("["+stale+","+fresh+"]", nil).NotBefore(active).Run(func(mock.Arguments) { sawFreshSession = true })

			// This is the real local activation path after stage/commit. The
			// subprocess boundary supplies session and process activity data;
			// it does not contact monitors or restart any real services.
			deployed, err := DeployClientKeyrings(context.Background(), state, state.ClusterState().Name(), nil, nil, []string{entity})
			require.True(t, sawFreshSession, "the uptake check must see the post-reload session list")
			if tc.addr == localAddr {
				require.NoError(t, err)
				require.Equal(t, []string{entity}, deployed)
				return
			}
			if err == nil && len(deployed) > 0 {
				t.Fatal("REVIEW-1-foreign: expected local gateway activation to fail without a local authenticated session; observed activation acknowledgement")
			}
			require.Error(t, err)
			require.Empty(t, deployed)
		})
	}
}
