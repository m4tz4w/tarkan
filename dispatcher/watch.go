package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"time"

	"github.com/a2aproject/a2a-go/v2/a2a"
	"github.com/a2aproject/a2a-go/v2/a2aclient"
)

const (
	// reconnectPause is the pause before every try to get a lost task back.
	reconnectPause = time.Second
	// reconnectLimit is how long an agent may stay out of reach.
	reconnectLimit = 10 * time.Minute
	// callTimeout limits one short question to an agent.
	callTimeout = time.Minute
)

// watch sends the prompt and reports the events of its task until the end. The
// state it returns is terminal only if the task is really over; the error also
// reports a task that did not complete.
//
// Substrate's router cuts every request after 5 minutes, streams too, so a long
// task takes many streams. What happens between two of them is not lost: the
// agent keeps it in the task.
//
// The end of stop asks the agent to cancel the task. watch goes on until the
// agent confirms it, unlike at the end of ctx, which only stops watching.
func watch(ctx, stop context.Context, client *a2aclient.Client, prompt, contextID string, report reporter) (a2a.TaskState, error) {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel() // ends cancelOnStop

	message := a2a.NewMessage(a2a.MessageRoleUser, a2a.NewTextPart(prompt))
	message.ContextID = contextID
	f := &follower{client: client, report: report, seen: map[string]bool{}}
	var streamErr error
	for event, err := range client.SendStreamingMessage(ctx, &a2a.SendMessageRequest{Message: message}) {
		if err != nil {
			streamErr = err
			break
		}
		if task, ok := event.(*a2a.Task); ok && f.taskID == "" {
			f.taskID, f.state = task.ID, task.Status.State
			go cancelOnStop(ctx, stop, client, task.ID)
			report.event(task)
			continue
		}
		f.handle(event)
	}
	if f.taskID == "" {
		if streamErr == nil {
			streamErr = errors.New("the agent did not answer with a task")
		}
		return f.state, fmt.Errorf("send the message: %w", streamErr)
	}
	if err := f.reconnect(ctx); err != nil {
		return f.state, fmt.Errorf("lost task %s, it may go on in the agent: %w", f.taskID, err)
	}
	if f.state != a2a.TaskStateCompleted {
		return f.state, fmt.Errorf("task %s ended as %s", f.taskID, shortState(f.state))
	}
	return f.state, nil
}

// follower reports every step and result of one task once, however many
// connections that takes.
type follower struct {
	client *a2aclient.Client
	report reporter
	taskID a2a.TaskID
	state  a2a.TaskState
	seen   map[string]bool // ids of reported messages and artifacts
}

func (f *follower) handle(event a2a.Event) {
	switch event := event.(type) {
	case *a2a.Task:
		f.catchUp(event)
		return
	case *a2a.TaskStatusUpdateEvent:
		f.state = event.Status.State
		if event.Status.Message != nil {
			f.seen[event.Status.Message.ID] = true
		}
	case *a2a.TaskArtifactUpdateEvent:
		f.seen[string(event.Artifact.ID)] = true
	}
	f.report.event(event)
}

// catchUp reports what the task has and no event told yet.
func (f *follower) catchUp(task *a2a.Task) {
	for _, message := range task.History {
		if message.Role == a2a.MessageRoleAgent && !f.seen[message.ID] {
			f.handle(a2a.NewStatusUpdateEvent(task, a2a.TaskStateWorking, message))
		}
	}
	for _, artifact := range task.Artifacts {
		if !f.seen[string(artifact.ID)] {
			f.handle(&a2a.TaskArtifactUpdateEvent{TaskID: task.ID, ContextID: task.ContextID, Artifact: artifact})
		}
	}
	latest := task.Status.Message
	if task.Status.State.Terminal() || (latest != nil && !f.seen[latest.ID]) {
		f.handle(&a2a.TaskStatusUpdateEvent{TaskID: task.ID, ContextID: task.ContextID, Status: task.Status})
	}
}

// reconnect follows the task over new connections until it is over.
func (f *follower) reconnect(ctx context.Context) error {
	contact := time.Now()
	for !f.state.Terminal() {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(reconnectPause):
		}
		for event, err := range f.client.SubscribeToTask(ctx, &a2a.SubscribeToTaskRequest{ID: f.taskID}) {
			if err != nil {
				break // GetTask below tells more
			}
			f.handle(event)
			contact = time.Now()
		}
		if f.state.Terminal() {
			return nil
		}
		// A task that ended in the meantime cannot be subscribed to, only read.
		callCtx, cancel := context.WithTimeout(ctx, callTimeout)
		task, err := f.client.GetTask(callCtx, &a2a.GetTaskRequest{ID: f.taskID})
		cancel()
		switch {
		case err == nil:
			f.catchUp(task)
			contact = time.Now()
		case errors.Is(err, a2a.ErrTaskNotFound), time.Since(contact) > reconnectLimit:
			return err
		}
	}
	return nil
}

// cancelOnStop cancels the agent's task when stop ends before ctx. It repeats
// the request, because a single one can get lost with its connection.
func cancelOnStop(ctx, stop context.Context, client *a2aclient.Client, taskID a2a.TaskID) {
	select {
	case <-ctx.Done():
		return
	case <-stop.Done():
	}
	for {
		_, err := client.CancelTask(ctx, &a2a.CancelTaskRequest{ID: taskID})
		if err == nil || ctx.Err() != nil || errors.Is(err, a2a.ErrTaskNotCancelable) || errors.Is(err, a2a.ErrTaskNotFound) {
			return
		}
		log.Printf("cancel task %s in the agent: %v", taskID, err)
		select {
		case <-ctx.Done():
			return
		case <-time.After(5 * time.Second):
		}
	}
}
