package main

import (
	"context"
	"errors"
	"io"
	"iter"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/a2aproject/a2a-go/v2/a2a"
	"github.com/a2aproject/a2a-go/v2/a2aclient"
	"github.com/a2aproject/a2a-go/v2/a2asrv"
)

// Like Substrate's router, the server here cuts every request, only sooner.
func TestWatchSurvivesCutStreams(t *testing.T) {
	agent := a2asrv.AgentExecutorFunc(func(_ context.Context, execCtx *a2asrv.ExecutorContext) iter.Seq2[a2a.Event, error] {
		return func(yield func(a2a.Event, error) bool) {
			step := func(name string) a2a.Event {
				message := a2a.NewMessageForTask(a2a.MessageRoleAgent, execCtx, a2a.NewTextPart(name))
				return a2a.NewStatusUpdateEvent(execCtx, a2a.TaskStateWorking, message)
			}
			_ = yield(a2a.NewSubmittedTask(execCtx, execCtx.Message), nil) && yield(step("one"), nil)
			time.Sleep(1500 * time.Millisecond) // the stream is cut in the meantime
			_ = yield(step("two"), nil) &&
				yield(a2a.NewArtifactEvent(execCtx, a2a.NewTextPart("result")), nil) &&
				yield(a2a.NewStatusUpdateEvent(execCtx, a2a.TaskStateCompleted, nil), nil)
		}
	})
	handler := a2asrv.NewJSONRPCHandler(a2asrv.NewHandler(agent))
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), 200*time.Millisecond)
		defer cancel()
		handler.ServeHTTP(w, r.WithContext(ctx))
	}))
	defer server.Close()
	client, err := a2aclient.NewFromCard(t.Context(), &a2a.AgentCard{
		SupportedInterfaces: []*a2a.AgentInterface{a2a.NewAgentInterface(server.URL, a2a.TransportProtocolJSONRPC)},
		Capabilities:        a2a.AgentCapabilities{Streaming: true},
	})
	if err != nil {
		t.Fatal(err)
	}

	var got []string
	state, err := watch(t.Context(), context.Background(), client, "do it", "", reporter{event: func(event a2a.Event) {
		switch event := event.(type) {
		case *a2a.TaskStatusUpdateEvent:
			if event.Status.Message != nil {
				got = append(got, text(event.Status.Message.Parts))
			} else {
				got = append(got, shortState(event.Status.State))
			}
		case *a2a.TaskArtifactUpdateEvent:
			got = append(got, text(event.Artifact.Parts))
		}
	}})
	if err != nil || state != a2a.TaskStateCompleted {
		t.Fatalf("watch = %s, %v", state, err)
	}
	if want := []string{"one", "two", "result", "completed"}; !slices.Equal(got, want) {
		t.Errorf("events = %q, want %q", got, want)
	}
}

func TestRouterErrorKeepsTheReason(t *testing.T) {
	transport := &actorTransport{roundTrip(func(*http.Request) (*http.Response, error) {
		body := io.NopCloser(strings.NewReader("actor a/b unavailable: no worker has room for the actor"))
		return &http.Response{StatusCode: http.StatusServiceUnavailable, Body: body}, nil
	})}
	_, err := (&http.Client{Transport: transport}).Get("http://actor")
	var unavailable *unavailableError
	if !errors.As(err, &unavailable) || !noRoom(err) {
		t.Errorf("error = %v, want an unavailableError with the reason", err)
	}
}

type roundTrip func(*http.Request) (*http.Response, error)

func (f roundTrip) RoundTrip(request *http.Request) (*http.Response, error) { return f(request) }
