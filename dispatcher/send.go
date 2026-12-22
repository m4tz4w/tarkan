package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log"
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
	// roomInterval is the pause between tries when all workers are busy.
	roomInterval = 5 * time.Second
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
	httpClient := &http.Client{Transport: &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return dialActor(ctx, router, actor)
		},
	}}
	resolver := agentcard.NewResolver(httpClient)
	card, err := resolver.Resolve(ctx, "http://"+actor.Name)
	if noRoom(err) {
		report.note("all workers are busy, waiting for a free place")
	}
	for noRoom(err) {
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-time.After(roomInterval):
		}
		card, err = resolver.Resolve(ctx, "http://"+actor.Name)
	}
	if err != nil {
		return nil, fmt.Errorf("read the agent card of %s: %w", actor, err)
	}
	client, err := a2aclient.NewFromCard(ctx, card, a2aclient.WithJSONRPCTransport(httpClient))
	if err != nil {
		return nil, fmt.Errorf("create an A2A client for %s: %w", actor, err)
	}
	return client, nil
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

// watch sends the prompt and reports the events of its task until the end. The
// state it returns is terminal only if the task is really over; the error also
// reports a task that did not complete.
//
// The end of stop asks the agent to cancel the task. watch goes on until the
// agent confirms it, unlike at the end of ctx, which only drops the stream.
func watch(ctx, stop context.Context, client *a2aclient.Client, prompt, contextID string, report reporter) (a2a.TaskState, error) {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel() // ends cancelOnStop

	message := a2a.NewMessage(a2a.MessageRoleUser, a2a.NewTextPart(prompt))
	message.ContextID = contextID
	var taskID a2a.TaskID
	var state a2a.TaskState
	request := &a2a.SendMessageRequest{Message: message}
	for event, err := range client.SendStreamingMessage(ctx, request) {
		if err != nil {
			if taskID != "" {
				return state, fmt.Errorf("lost the stream, task %s goes on in the agent: %w", taskID, err)
			}
			return state, fmt.Errorf("send the message: %w", err)
		}
		switch event := event.(type) {
		case *a2a.Task:
			if taskID == "" {
				go cancelOnStop(ctx, stop, client, event.ID)
			}
			taskID, state = event.ID, event.Status.State
		case *a2a.TaskStatusUpdateEvent:
			state = event.Status.State
		}
		report.event(event)
	}
	switch {
	case !state.Terminal():
		return state, fmt.Errorf("the stream ended early, task %s goes on in the agent", taskID)
	case state != a2a.TaskStateCompleted:
		return state, fmt.Errorf("task %s ended as %s", taskID, shortState(state))
	}
	return state, nil
}

// cancelOnStop cancels the agent's task when stop ends before ctx.
func cancelOnStop(ctx, stop context.Context, client *a2aclient.Client, taskID a2a.TaskID) {
	select {
	case <-ctx.Done():
		return
	case <-stop.Done():
	}
	_, err := client.CancelTask(ctx, &a2a.CancelTaskRequest{ID: taskID})
	if err != nil && ctx.Err() == nil {
		log.Printf("cancel task %s in the agent: %v", taskID, err)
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
