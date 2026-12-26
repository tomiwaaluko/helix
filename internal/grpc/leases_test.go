package grpcserver_test

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"

	helixv1 "github.com/tomiwaaluko/helix/gen/go/helix/v1"
	"github.com/tomiwaaluko/helix/internal/store"
	"github.com/tomiwaaluko/helix/internal/testutil"
)

const (
	leaseWorkerID = "35ee1ea4-1442-4bd6-baa8-1f6bd500b517"
	leaseTaskID   = "1a114ff4-61fe-44d0-8e60-9e5b0c827551"
)

func TestClaimTask(t *testing.T) {
	for _, tc := range []struct {
		name        string
		enabled     bool
		req         *helixv1.ClaimTaskRequest
		attempt     int32
		disposition string
		storeErr    error
		wantCode    codes.Code
	}{
		{name: "off", attempt: 2, wantCode: codes.Unimplemented},
		{name: "granted", enabled: true, attempt: 2, disposition: "granted"},
		{name: "held", enabled: true, attempt: 2, disposition: "held"},
		{name: "superseded", enabled: true, attempt: 2, disposition: "superseded"},
		{name: "invalid", enabled: true, wantCode: codes.InvalidArgument},
		{
			name: "unset attempt", enabled: true,
			req:      &helixv1.ClaimTaskRequest{WorkerId: proto.String(leaseWorkerID), TaskId: proto.String(leaseTaskID)},
			wantCode: codes.InvalidArgument,
		},
		{
			name: "unset worker_id", enabled: true,
			req:      &helixv1.ClaimTaskRequest{TaskId: proto.String(leaseTaskID), AttemptNumber: proto.Int32(2)},
			wantCode: codes.InvalidArgument,
		},
		{
			name: "unset task_id", enabled: true,
			req:      &helixv1.ClaimTaskRequest{WorkerId: proto.String(leaseWorkerID), AttemptNumber: proto.Int32(2)},
			wantCode: codes.InvalidArgument,
		},
		{name: "store unavailable", enabled: true, attempt: 2, storeErr: errors.New("down"), wantCode: codes.Unavailable},
		{
			name: "unregistered worker", enabled: true, attempt: 2,
			storeErr: fmt.Errorf("claim: %w", store.ErrWorkerNotRegistered), wantCode: codes.FailedPrecondition,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			type claim struct {
				worker string
				task   store.TaskRef
			}
			calls := make(chan claim, 1)
			client := startServerWithLeases(t, &testutil.MockStore{
				ClaimTaskFn: func(_ context.Context, worker string, task store.TaskRef) (string, error) {
					calls <- claim{worker, task}
					return tc.disposition, tc.storeErr
				},
			}, tc.enabled)
			req := tc.req
			if req == nil {
				req = &helixv1.ClaimTaskRequest{
					WorkerId:      proto.String(leaseWorkerID),
					TaskId:        proto.String(leaseTaskID),
					AttemptNumber: proto.Int32(tc.attempt),
				}
			}
			response, err := client.ClaimTask(t.Context(), req)
			if status.Code(err) != tc.wantCode {
				t.Fatalf("ClaimTask: %v, want %s", err, tc.wantCode)
			}
			if tc.enabled && tc.attempt > 0 {
				want := claim{leaseWorkerID, store.TaskRef{TaskID: leaseTaskID, AttemptNumber: 2}}
				select {
				case got := <-calls:
					if got != want {
						t.Errorf("store claim = %+v, want %+v", got, want)
					}
				default:
					t.Error("missing store call")
				}
			} else if len(calls) != 0 {
				t.Error("disabled or invalid claim reached the store")
			}
			if err == nil && (response.GetDisposition() != tc.disposition || response.GetLeaseSeconds() != 30) {
				t.Errorf("response = %v, want %s with 30 seconds", response, tc.disposition)
			}
		})
	}
}

func TestHeartbeatRenewsOnlyWithLeasesEnabled(t *testing.T) {
	for _, mode := range []struct {
		name    string
		enabled bool
	}{{"off", false}, {"claim", true}} {
		t.Run(mode.name, func(t *testing.T) {
			type renewal struct {
				worker string
				tasks  []store.TaskRef
			}
			calls := make(chan renewal, 1)
			client := startServerWithLeases(t, &testutil.MockStore{
				RenewTaskLeasesFn: func(_ context.Context, worker string, tasks []store.TaskRef) error {
					calls <- renewal{worker, tasks}
					return nil
				},
			}, mode.enabled)
			stream, err := client.Heartbeat(t.Context())
			if err != nil {
				t.Fatal(err)
			}
			// An old worker can still heartbeat without refs.
			for _, refs := range [][]*helixv1.TaskRef{nil, {{TaskId: proto.String(leaseTaskID), AttemptNumber: proto.Int32(2)}}} {
				if err := stream.Send(&helixv1.HeartbeatRequest{WorkerId: leaseWorkerID, InFlightTasks: refs}); err != nil {
					t.Fatal(err)
				}
				if _, err := stream.Recv(); err != nil {
					t.Fatal(err)
				}
			}
			if mode.enabled {
				want := renewal{leaseWorkerID, []store.TaskRef{{TaskID: leaseTaskID, AttemptNumber: 2}}}
				select {
				case got := <-calls:
					if !reflect.DeepEqual(got, want) {
						t.Errorf("renewal = %+v, want %+v", got, want)
					}
				default:
					t.Error("missing renewal")
				}
			} else if len(calls) != 0 {
				t.Error("off mode renewed leases")
			}
		})
	}
}

// A pruned worker must hear that it has to register again, in every lease mode.
func TestHeartbeatFromUnregisteredWorkerIsFailedPrecondition(t *testing.T) {
	unregistered := fmt.Errorf("heartbeat: %w", store.ErrWorkerNotRegistered)
	for _, tc := range []struct {
		name  string
		store *testutil.MockStore
	}{
		{"heartbeat update", &testutil.MockStore{
			UpdateHeartbeatFn: func(context.Context, string) error { return unregistered },
		}},
		{"drain check", &testutil.MockStore{
			IsWorkerDrainingFn: func(context.Context, string) (bool, error) { return false, unregistered },
		}},
	} {
		for _, enabled := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/leases=%t", tc.name, enabled), func(t *testing.T) {
				stream, err := startServerWithLeases(t, tc.store, enabled).Heartbeat(t.Context())
				if err != nil {
					t.Fatal(err)
				}
				if err := stream.Send(&helixv1.HeartbeatRequest{WorkerId: leaseWorkerID}); err != nil {
					t.Fatal(err)
				}
				if _, err := stream.Recv(); status.Code(err) != codes.FailedPrecondition {
					t.Fatalf("Recv: %v, want FailedPrecondition", err)
				}
			})
		}
	}
}

func TestHeartbeatStoreFailureStaysInternal(t *testing.T) {
	stream, err := startServerWithLeases(t, &testutil.MockStore{
		UpdateHeartbeatFn: func(context.Context, string) error { return errors.New("down") },
	}, true).Heartbeat(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	if err := stream.Send(&helixv1.HeartbeatRequest{WorkerId: leaseWorkerID}); err != nil {
		t.Fatal(err)
	}
	if _, err := stream.Recv(); status.Code(err) != codes.Internal {
		t.Fatalf("Recv: %v, want Internal", err)
	}
}

func TestHeartbeatRejectsUnsetTaskRefFields(t *testing.T) {
	for _, tc := range []struct {
		name string
		ref  *helixv1.TaskRef
	}{
		{name: "unset task_id", ref: &helixv1.TaskRef{AttemptNumber: proto.Int32(1)}},
		{name: "unset attempt_number", ref: &helixv1.TaskRef{TaskId: proto.String(leaseTaskID)}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			called := false
			client := startServerWithLeases(t, &testutil.MockStore{
				RenewTaskLeasesFn: func(context.Context, string, []store.TaskRef) error {
					called = true
					return nil
				},
			}, true)
			stream, err := client.Heartbeat(t.Context())
			if err != nil {
				t.Fatal(err)
			}
			if err := stream.Send(&helixv1.HeartbeatRequest{
				WorkerId:      leaseWorkerID,
				InFlightTasks: []*helixv1.TaskRef{tc.ref},
			}); err != nil {
				t.Fatal(err)
			}
			if _, err := stream.Recv(); status.Code(err) != codes.InvalidArgument {
				t.Fatalf("Recv: %v, want InvalidArgument", err)
			}
			if called {
				t.Error("invalid TaskRef reached RenewTaskLeases")
			}
		})
	}
}

func TestHeartbeatReturnsCancelTasksForNonLiveRefs(t *testing.T) {
	const liveTaskID = "2b224ff4-61fe-44d0-8e60-9e5b0c827552"
	for _, leases := range []bool{false, true} {
		t.Run(fmt.Sprintf("leases=%t", leases), func(t *testing.T) {
			client := startServerWithLeases(t, &testutil.MockStore{
				NonLiveTasksFn: func(_ context.Context, refs []store.TaskRef) ([]store.TaskRef, error) {
					if len(refs) != 2 {
						return nil, fmt.Errorf("got %d refs, want 2", len(refs))
					}
					return []store.TaskRef{{TaskID: leaseTaskID, AttemptNumber: 1}}, nil
				},
			}, leases)
			stream, err := client.Heartbeat(t.Context())
			if err != nil {
				t.Fatal(err)
			}
			if err := stream.Send(&helixv1.HeartbeatRequest{
				WorkerId: leaseWorkerID,
				InFlightTasks: []*helixv1.TaskRef{
					{TaskId: proto.String(leaseTaskID), AttemptNumber: proto.Int32(1)},
					{TaskId: proto.String(liveTaskID), AttemptNumber: proto.Int32(2)},
				},
			}); err != nil {
				t.Fatal(err)
			}
			resp, err := stream.Recv()
			if err != nil {
				t.Fatalf("Recv: %v", err)
			}
			got := resp.GetCancelTasks()
			if len(got) != 1 || got[0].GetTaskId() != leaseTaskID || got[0].GetAttemptNumber() != 1 {
				t.Fatalf("CancelTasks = %v, want [{%s, 1}]", got, leaseTaskID)
			}
		})
	}
}

func TestHeartbeatNonLiveTasksFailureReturnsUnavailable(t *testing.T) {
	stream, err := startServerWithLeases(t, &testutil.MockStore{
		NonLiveTasksFn: func(context.Context, []store.TaskRef) ([]store.TaskRef, error) {
			return nil, errors.New("db down")
		},
	}, true).Heartbeat(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	if err := stream.Send(&helixv1.HeartbeatRequest{
		WorkerId:      leaseWorkerID,
		InFlightTasks: []*helixv1.TaskRef{{TaskId: proto.String(leaseTaskID), AttemptNumber: proto.Int32(1)}},
	}); err != nil {
		t.Fatal(err)
	}
	if _, err := stream.Recv(); status.Code(err) != codes.Unavailable {
		t.Fatalf("Recv: %v, want Unavailable", err)
	}
}
