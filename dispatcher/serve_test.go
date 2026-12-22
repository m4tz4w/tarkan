package main

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/a2aproject/a2a-go/v2/a2a"
	"github.com/a2aproject/a2a-go/v2/a2asrv"

	ateapi "go.ate.dev/substrate/api/ateapi/v1"
)

func TestCheckListen(t *testing.T) {
	for listen, ok := range map[string]bool{
		"127.0.0.1:8090":          true,
		"[::1]:8090":              true,
		"100.64.1.2:8090":         true,
		"[fd7a:115c:a1e0::1]:80":  true,
		"0.0.0.0:8090":            false,
		"[::]:8090":               false,
		":8090":                   false,
		"192.168.1.10:8090":       false,
		"100.128.0.1:8090":        false,
		"[::ffff:8.8.8.8]:8090":   false,
		"[::ffff:127.0.0.1]:8090": true,
	} {
		if err := checkListen(listen); (err == nil) != ok {
			t.Errorf("checkListen(%q) = %v, want ok = %v", listen, err, ok)
		}
	}
}

// testServer runs work instead of a real agent.
func testServer(work func(ctx, stop context.Context, o order, report reporter) error) a2asrv.RequestHandler {
	s := newServer("")
	s.load = func(_ context.Context, agent string) (agentConfig, *ateapi.EgressPolicy, error) {
		if agent != "coder" {
			return agentConfig{}, nil, errors.New("no such agent")
		}
		return agentConfig{Space: "private"}, &ateapi.EgressPolicy{}, nil
	}
	s.work = work
	return s.handler()
}

func send(ctx context.Context, handler a2asrv.RequestHandler, metadata map[string]any) (*a2a.Task, error) {
	result, err := handler.SendMessage(ctx, &a2a.SendMessageRequest{
		Message:  a2a.NewMessage(a2a.MessageRoleUser, a2a.NewTextPart("do it")),
		Config:   &a2a.SendMessageConfig{ReturnImmediately: true},
		Metadata: metadata,
	})
	if err != nil {
		return nil, err
	}
	return result.(*a2a.Task), nil
}

func waitFor(t *testing.T, handler a2asrv.RequestHandler, id a2a.TaskID, state a2a.TaskState) *a2a.Task {
	t.Helper()
	var task *a2a.Task
	for range 500 {
		var err error
		if task, err = handler.GetTask(t.Context(), &a2a.GetTaskRequest{ID: id}); err != nil {
			t.Fatal(err)
		}
		if task.Status.State == state {
			return task
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("task is %s, want %s", task.Status.State, state)
	return nil
}

func agentStatus(state a2a.TaskState) a2a.Event {
	return a2a.NewStatusUpdateEvent(a2a.TaskInfo{TaskID: "inner", ContextID: "inner"}, state, nil)
}

var coder = map[string]any{"agent": "coder", "actor": "cn-1"}

func TestTaskOutlivesItsClient(t *testing.T) {
	release := make(chan struct{})
	handler := testServer(func(ctx, _ context.Context, _ order, report reporter) error {
		<-release
		if ctx.Err() != nil {
			return ctx.Err()
		}
		report.event(a2a.NewArtifactEvent(a2a.TaskInfo{TaskID: "inner", ContextID: "inner"}, a2a.NewTextPart("done")))
		report.event(agentStatus(a2a.TaskStateCompleted))
		return nil
	})
	ctx, disconnect := context.WithCancel(t.Context())
	task, err := send(ctx, handler, coder)
	if err != nil {
		t.Fatal(err)
	}
	disconnect()
	close(release)

	task = waitFor(t, handler, task.ID, a2a.TaskStateCompleted)
	if len(task.Artifacts) != 1 || text(task.Artifacts[0].Parts) != "done" {
		t.Errorf("artifacts = %v, want one with the text done", task.Artifacts)
	}
	if task.Metadata["actor"] != "cn-1" {
		t.Errorf("metadata = %v, want the actor", task.Metadata)
	}
	list, err := handler.ListTasks(t.Context(), &a2a.ListTasksRequest{})
	if err != nil || list.TotalSize != 1 {
		t.Errorf("ListTasks = %v, %v, want one task", list, err)
	}
}

func TestTasksOfOneActorTakeTurns(t *testing.T) {
	started, release := make(chan struct{}, 2), make(chan struct{})
	handler := testServer(func(_, _ context.Context, _ order, report reporter) error {
		started <- struct{}{}
		<-release
		report.event(agentStatus(a2a.TaskStateCompleted))
		return nil
	})
	first, err := send(t.Context(), handler, coder)
	if err != nil {
		t.Fatal(err)
	}
	<-started
	second, err := send(t.Context(), handler, coder)
	if err != nil {
		t.Fatal(err)
	}
	time.Sleep(50 * time.Millisecond)
	if len(started) != 0 {
		t.Fatal("the second task started while the first one was running")
	}
	release <- struct{}{}
	waitFor(t, handler, first.ID, a2a.TaskStateCompleted)
	release <- struct{}{}
	waitFor(t, handler, second.ID, a2a.TaskStateCompleted)
}

func TestCancelWaitsForTheAgent(t *testing.T) {
	started, suspended := make(chan struct{}), false
	handler := testServer(func(_, stop context.Context, _ order, report reporter) error {
		close(started)
		<-stop.Done()
		report.event(agentStatus(a2a.TaskStateCanceled))
		suspended = true
		return nil
	})
	task, err := send(t.Context(), handler, coder)
	if err != nil {
		t.Fatal(err)
	}
	<-started
	task, err = handler.CancelTask(t.Context(), &a2a.CancelTaskRequest{ID: task.ID})
	if err != nil {
		t.Fatal(err)
	}
	if task.Status.State != a2a.TaskStateCanceled || !suspended {
		t.Errorf("state = %s, suspended = %v", task.Status.State, suspended)
	}
}

func TestErrorIsVisibleInTheTask(t *testing.T) {
	handler := testServer(func(_, _ context.Context, _ order, _ reporter) error {
		return errors.New("no ready template")
	})
	task, err := send(t.Context(), handler, coder)
	if err != nil {
		t.Fatal(err)
	}
	task = waitFor(t, handler, task.ID, a2a.TaskStateFailed)
	if task.Status.Message == nil || text(task.Status.Message.Parts) != "no ready template" {
		t.Errorf("message = %v, want the error", task.Status.Message)
	}
}

func TestBadOrdersAreRefused(t *testing.T) {
	handler := testServer(nil)
	for _, metadata := range []map[string]any{
		nil,
		{"agent": "coder"},
		{"agent": "--help", "actor": "cn-1"},
		{"agent": "coder", "actor": "../x"},
		{"agent": "unknown", "actor": "cn-1"},
	} {
		if _, err := send(t.Context(), handler, metadata); !errors.Is(err, a2a.ErrInvalidParams) {
			t.Errorf("metadata %v: error = %v, want ErrInvalidParams", metadata, err)
		}
	}
}
