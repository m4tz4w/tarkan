package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"strings"
	"time"

	"github.com/a2aproject/a2a-go/v2/a2a"
	"github.com/a2aproject/a2a-go/v2/a2aclient"
	"github.com/a2aproject/a2a-go/v2/a2aclient/agentcard"

	"go.ate.dev/substrate/internal/ateclient"
	"go.ate.dev/substrate/internal/resources"
)

const (
	// agentPort is where tarkan's agent server listens in every actor.
	agentPort = 8080
	// resumeTimeout limits the wait for a suspended actor to wake up.
	resumeTimeout = 2 * time.Minute
	// retryInterval is the pause between tries to reach an actor.
	retryInterval = 5 * time.Second
)

// reporter receives what happens to a task. Both functions are called in the
// goroutine that runs the task.
type reporter struct {
	note  func(text string)     // a step of the dispatcher itself
	event func(event a2a.Event) // an event of the task in the agent
}

// printer is the reporter of the commands that run in a terminal.
var printer = reporter{
	note:  func(text string) { fmt.Printf("%s  %s\n", time.Now().Format(time.TimeOnly), text) },
	event: printEvent,
}

func runSend(ctx context.Context, kubeconfig string, args []string) error {
	flags := flag.NewFlagSet("send", flag.ExitOnError)
	contextID := flags.String("context", "", "continue the conversation with this context id")
	flags.Parse(args)
	actor, ok := parseActor(flags.Arg(0))
	if flags.NArg() != 2 || !ok {
		return errors.New("usage: dispatcher send [-context ID] <atespace>/<actor> <prompt>")
	}

	client, err := connectAgent(ctx, kubeconfig, actor, printer)
	if err != nil {
		return err
	}
	defer client.Destroy()

	_, err = watch(ctx, context.Background(), client, flags.Arg(1), *contextID, printer)
	return err
}

func parseActor(text string) (resources.ActorRef, bool) {
	atespace, name, ok := strings.Cut(text, "/")
	return resources.ActorRef{Atespace: atespace, Name: name}, ok && atespace != "" && name != ""
}

// connectAgent reads the agent's card and returns an A2A client for it. That
// wakes a suspended actor; if all workers are busy it waits for a free place.
func connectAgent(ctx context.Context, kubeconfig string, actor resources.ActorRef, report reporter) (*a2aclient.Client, error) {
	router, err := ateclient.NewRouterDialer(ctx, kubeconfig, "")
	if err != nil {
		return nil, fmt.Errorf("connect to substrate's router: %w", err)
	}
	// Every connection of this HTTP client is a tunnel to the actor, whatever
	// the host in the URL says. There is no client timeout: streams are long.
	httpClient := &http.Client{Transport: &actorTransport{&http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return dialActor(ctx, router, actor)
		},
	}}}
	card, err := readCard(ctx, httpClient, actor, report)
	if err != nil {
		return nil, fmt.Errorf("read the agent card of %s: %w", actor, err)
	}
	client, err := a2aclient.NewFromCard(ctx, card, a2aclient.WithJSONRPCTransport(httpClient))
	if err != nil {
		return nil, fmt.Errorf("create an A2A client for %s: %w", actor, err)
	}
	return client, nil
}

// readCard is the first request to an actor, so it is the one that waits: for a
// free worker without a limit, for the actor to wake up at most resumeTimeout.
func readCard(ctx context.Context, httpClient *http.Client, actor resources.ActorRef, report reporter) (*a2a.AgentCard, error) {
	resolver := agentcard.NewResolver(httpClient)
	deadline, told := time.Now().Add(resumeTimeout), false
	for {
		card, err := resolver.Resolve(ctx, "http://"+actor.Name)
		var unavailable *unavailableError
		switch {
		case noRoom(err):
			if !told {
				report.note("all workers are busy, waiting for a free place")
				told = true
			}
			deadline = time.Now().Add(resumeTimeout)
		case errors.As(err, &unavailable) && time.Now().Before(deadline):
		default:
			return card, err
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(retryInterval):
		}
	}
}

// actorTransport turns the router's 503 into an error that says why. The agent
// server itself never answers 503.
type actorTransport struct{ base http.RoundTripper }

type unavailableError struct{ reason string }

func (e *unavailableError) Error() string { return "the router answered 503: " + e.reason }

func (t *actorTransport) RoundTrip(request *http.Request) (*http.Response, error) {
	response, err := t.base.RoundTrip(request)
	if err != nil || response.StatusCode != http.StatusServiceUnavailable {
		return response, err
	}
	defer response.Body.Close()
	reason, _ := io.ReadAll(io.LimitReader(response.Body, 4<<10))
	return nil, &unavailableError{strings.TrimSpace(string(reason))}
}

// CloseIdleConnections lets http.Client close the tunnels.
func (t *actorTransport) CloseIdleConnections() {
	if base, ok := t.base.(*http.Transport); ok {
		base.CloseIdleConnections()
	}
}

// noRoom recognizes the router's answer when no worker can take the actor.
func noRoom(err error) bool {
	return err != nil && strings.Contains(err.Error(), "no worker has room")
}

// dialActor opens a tunnel to the agent server. That wakes a suspended actor;
// until it is up the router answers "still resuming, retry". Trying again is
// safe, because no request has been sent yet.
func dialActor(ctx context.Context, router *ateclient.RouterDialer, actor resources.ActorRef) (net.Conn, error) {
	deadline := time.Now().Add(resumeTimeout)
	for {
		conn, err := router.DialActor(ctx, actor, agentPort)
		if err == nil || !strings.Contains(err.Error(), "still resuming") || time.Now().After(deadline) {
			return conn, err
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(time.Second):
		}
	}
}

func printEvent(event a2a.Event) {
	switch event := event.(type) {
	case *a2a.Task:
		fmt.Printf("task     %s\ncontext  %s\n", event.ID, event.ContextID)
	case *a2a.TaskStatusUpdateEvent:
		printStatus(event.Status)
	case *a2a.TaskArtifactUpdateEvent:
		fmt.Printf("\n%s\n\n", text(event.Artifact.Parts))
	}
}

func printStatus(status a2a.TaskStatus) {
	line := fmt.Sprintf("%s  %-9s", time.Now().Format(time.TimeOnly), shortState(status.State))
	if status.Message != nil {
		line += "  " + text(status.Message.Parts)
	}
	fmt.Println(line)
}

func shortState(state a2a.TaskState) string {
	return strings.ToLower(strings.TrimPrefix(state.String(), "TASK_STATE_"))
}

func text(parts a2a.ContentParts) string {
	var texts []string
	for _, part := range parts {
		texts = append(texts, part.Text())
	}
	return strings.Join(texts, "\n")
}
