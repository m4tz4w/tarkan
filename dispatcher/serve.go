package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"iter"
	"log"
	"net"
	"net/http"
	"net/netip"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/a2aproject/a2a-go/v2/a2a"
	"github.com/a2aproject/a2a-go/v2/a2asrv"
	"github.com/a2aproject/a2a-go/v2/a2asrv/taskstore"

	ateapi "go.ate.dev/substrate/api/ateapi/v1"
	"go.ate.dev/substrate/internal/resources"
)

const (
	// maxPrompt is Linux's limit for one argument: claude gets the prompt as one.
	maxPrompt = 128*1024 - 1
	// keepAlive is how often a quiet stream sends something, so that nothing on
	// the way takes it for dead.
	keepAlive = 15 * time.Second
)

var (
	validName = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]*[a-z0-9])?$`)
	// tailnets are the addresses that Tailscale gives to its machines.
	tailnets = []netip.Prefix{
		netip.MustParsePrefix("100.64.0.0/10"),
		netip.MustParsePrefix("fd7a:115c:a1e0::/48"),
	}
)

func runServe(ctx context.Context, kubeconfig string, args []string) error {
	flags := flag.NewFlagSet("serve", flag.ExitOnError)
	listen := flags.String("listen", "127.0.0.1:8090", "address to listen on: loopback or this machine's Tailscale address")
	flags.Parse(args)
	if flags.NArg() != 0 {
		return errors.New("usage: dispatcher serve [-listen ADDRESS:PORT]")
	}
	if err := checkListen(*listen); err != nil {
		return err
	}
	listener, err := net.Listen("tcp", *listen)
	if err != nil {
		return err
	}

	s := newServer(kubeconfig)
	mux := http.NewServeMux()
	mux.Handle(a2asrv.WellKnownAgentCardPath, a2asrv.NewStaticAgentCardHandler(serveCard(*listen)))
	mux.Handle("/a2a", a2asrv.NewJSONRPCHandler(s.handler(), a2asrv.WithTransportKeepAlive(keepAlive)))
	httpServer := &http.Server{
		// A web page open in a browser on the tailnet must not send tasks.
		Handler:           http.NewCrossOriginProtection().Handler(mux),
		ReadHeaderTimeout: 10 * time.Second,
	}
	context.AfterFunc(ctx, func() { httpServer.Close() })

	log.Printf("listening on http://%s", listener.Addr())
	if err := httpServer.Serve(listener); !errors.Is(err, http.ErrServerClosed) {
		return err
	}
	if left := s.unfinished(); left > 0 {
		log.Printf("stopped with %d unfinished tasks; their agents may still be working", left)
	}
	return nil
}

// checkListen keeps serve off public addresses: there is no login, and whoever
// can send a task controls an agent that holds real tokens.
func checkListen(listen string) error {
	address, err := netip.ParseAddrPort(listen)
	if err != nil {
		return fmt.Errorf("-listen must look like 127.0.0.1:8090: %w", err)
	}
	ip := address.Addr().Unmap()
	if ip.IsLoopback() {
		return nil
	}
	for _, tailnet := range tailnets {
		if tailnet.Contains(ip) {
			return nil
		}
	}
	return fmt.Errorf("-listen %s is neither loopback nor a Tailscale address", ip)
}

func serveCard(listen string) *a2a.AgentCard {
	return &a2a.AgentCard{
		Name:        "tarkan-dispatcher",
		Description: "Runs tasks in tarkan's coding agents. The request metadata names the agent and the actor.",
		Version:     "1.0.0",
		SupportedInterfaces: []*a2a.AgentInterface{
			a2a.NewAgentInterface("http://"+listen+"/a2a", a2a.TransportProtocolJSONRPC),
		},
		Capabilities:       a2a.AgentCapabilities{Streaming: true},
		DefaultInputModes:  []string{"text/plain"},
		DefaultOutputModes: []string{"text/plain"},
		Skills: []a2a.AgentSkill{{
			ID:   "run",
			Name: "Run a task in an actor",
			Description: "Creates or wakes the actor, runs the task and suspends the actor. " +
				`Request metadata: "agent", "actor" and optionally "new": true for a new conversation.`,
			Tags: []string{"coding"},
		}},
	}
}

// order is one task as the client asked for it.
type order struct {
	agent, actor, prompt string
	newContext           bool
	space                string
	policy               *ateapi.EgressPolicy
}

// server is the A2A agent that hands its tasks to the agents in the actors.
// Its tasks have their own ids, other than those inside the agents.
type server struct {
	// Tests replace these two.
	load func(ctx context.Context, agent string) (agentConfig, *ateapi.EgressPolicy, error)
	work func(ctx, stop context.Context, o order, report reporter) error

	mu     sync.Mutex
	stops  map[a2a.TaskID]context.CancelFunc // of the unfinished tasks
	actors map[string]chan struct{}          // full while a task uses the actor
}

var _ a2asrv.AgentExecutor = (*server)(nil)

func newServer(kubeconfig string) *server {
	return &server{
		load: loadAgent,
		work: func(ctx, stop context.Context, o order, report reporter) error {
			return runOrder(ctx, stop, kubeconfig, o, report)
		},
		stops:  map[a2a.TaskID]context.CancelFunc{},
		actors: map[string]chan struct{}{},
	}
}

func (s *server) handler() a2asrv.RequestHandler {
	// Listing tasks needs a user name; everybody who gets here is the owner.
	store := taskstore.NewInMemory(&taskstore.InMemoryStoreConfig{
		Authenticator: func(context.Context) (string, error) { return "owner", nil },
	})
	return a2asrv.NewHandler(s, a2asrv.WithTaskStore(store))
}

// Execute runs one task. The library calls it in a goroutine of its own, and
// ctx does not end when the client disconnects: the laptop may be closed. ctx
// ends right after the final event, so the actor is suspended before that.
func (s *server) Execute(ctx context.Context, execCtx *a2asrv.ExecutorContext) iter.Seq2[a2a.Event, error] {
	return func(yield func(a2a.Event, error) bool) {
		// A bad order is refused at once, while the client still listens.
		o, err := s.readOrder(ctx, execCtx)
		if err != nil {
			yield(nil, err)
			return
		}
		stop, cancel := context.WithCancel(ctx)
		defer cancel()
		s.setStop(execCtx.TaskID, cancel)
		defer s.setStop(execCtx.TaskID, nil)

		listening := true
		emit := func(event a2a.Event) {
			listening = listening && yield(event, nil)
		}
		status := func(state a2a.TaskState, text string) {
			var message *a2a.Message
			if text != "" {
				message = a2a.NewMessageForTask(a2a.MessageRoleAgent, execCtx, a2a.NewTextPart(text))
			}
			emit(a2a.NewStatusUpdateEvent(execCtx, state, message))
		}

		task := a2a.NewSubmittedTask(execCtx, execCtx.Message)
		task.Metadata = map[string]any{"agent": o.agent, "actor": o.actor}
		emit(task)
		log.Printf("task %s: accepted for %s, actor %s", task.ID, o.agent, o.actor)

		var final *a2a.TaskStatus // of the task in the agent
		err = s.inTurn(stop, o.actor, func(text string) { status(a2a.TaskStateSubmitted, text) }, func() error {
			return s.work(ctx, stop, o, reporter{
				note: func(text string) { status(a2a.TaskStateWorking, text) },
				event: func(event a2a.Event) {
					switch event := event.(type) {
					case *a2a.TaskStatusUpdateEvent:
						if event.Status.State.Terminal() {
							final = &event.Status
						} else if event.Status.Message != nil {
							step := text(event.Status.Message.Parts)
							// If the VM dies, the log still tells what it did last.
							log.Printf("task %s: %s: %s", task.ID, o.actor, step)
							status(a2a.TaskStateWorking, step)
						}
					case *a2a.TaskArtifactUpdateEvent:
						if len(event.Artifact.Parts) > 0 {
							emit(a2a.NewArtifactEvent(execCtx, event.Artifact.Parts...))
						}
					}
				},
			})
		})

		state, message := outcome(final, stop.Err() != nil, err)
		log.Printf("task %s: %s %s", task.ID, shortState(state), message)
		status(state, message)
	}
}

// Cancel asks the running Execute to stop; that one emits the final event once
// the agent has stopped too.
func (s *server) Cancel(_ context.Context, execCtx *a2asrv.ExecutorContext) iter.Seq2[a2a.Event, error] {
	return func(yield func(a2a.Event, error) bool) {
		s.mu.Lock()
		stop := s.stops[execCtx.TaskID]
		s.mu.Unlock()
		if stop == nil {
			yield(a2a.NewStatusUpdateEvent(execCtx, a2a.TaskStateCanceled, nil), nil)
			return
		}
		stop()
	}
}

// outcome decides how a task ended. final is nil if the task in the agent did
// not end or never started.
func outcome(final *a2a.TaskStatus, stopped bool, err error) (a2a.TaskState, string) {
	var lines []string
	state := a2a.TaskStateFailed
	switch {
	case final != nil:
		state = final.State
		if final.Message != nil {
			lines = append(lines, text(final.Message.Parts))
		}
	case stopped:
		state = a2a.TaskStateCanceled
	}
	if err != nil && !errors.Is(err, context.Canceled) {
		lines = append(lines, err.Error())
	}
	return state, strings.Join(lines, "\n")
}

// readOrder checks everything that can be checked without the cluster.
func (s *server) readOrder(ctx context.Context, execCtx *a2asrv.ExecutorContext) (order, error) {
	var o order
	o.agent, _ = execCtx.Metadata["agent"].(string)
	o.actor, _ = execCtx.Metadata["actor"].(string)
	o.newContext, _ = execCtx.Metadata["new"].(bool)
	o.prompt = text(execCtx.Message.Parts)
	switch {
	case !validName.MatchString(o.agent):
		return o, fmt.Errorf(`metadata "agent" must be the name of an agent: %w`, a2a.ErrInvalidParams)
	case !validName.MatchString(o.actor):
		return o, fmt.Errorf(`metadata "actor" must be a name like cn-123: %w`, a2a.ErrInvalidParams)
	case strings.TrimSpace(o.prompt) == "":
		return o, fmt.Errorf("the message has no text: %w", a2a.ErrInvalidParams)
	case len(o.prompt) > maxPrompt:
		return o, fmt.Errorf("the message has %d bytes, the limit is %d: %w", len(o.prompt), maxPrompt, a2a.ErrInvalidParams)
	}
	config, policy, err := s.load(ctx, o.agent)
	if err != nil {
		return o, fmt.Errorf("%w: %w", err, a2a.ErrInvalidParams)
	}
	o.space, o.policy = config.Space, policy
	return o, nil
}

// inTurn calls do when no other task uses the actor.
func (s *server) inTurn(stop context.Context, actor string, note func(string), do func() error) error {
	s.mu.Lock()
	turn, ok := s.actors[actor]
	if !ok {
		turn = make(chan struct{}, 1)
		s.actors[actor] = turn
	}
	s.mu.Unlock()

	select {
	case turn <- struct{}{}:
	default:
		note("actor " + actor + " is busy, waiting for its turn")
		select {
		case turn <- struct{}{}:
		case <-stop.Done():
			return stop.Err()
		}
	}
	defer func() { <-turn }()
	if err := stop.Err(); err != nil {
		return err
	}
	return do()
}

// setStop remembers how to stop an unfinished task; nil forgets the task.
func (s *server) setStop(id a2a.TaskID, stop context.CancelFunc) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if stop == nil {
		delete(s.stops, id)
	} else {
		s.stops[id] = stop
	}
}

func (s *server) unfinished() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.stops)
}

// runOrder does what "dispatcher run" does. An error does not mean that the
// task failed: a finished task can be followed by a failed suspend.
func runOrder(ctx, stop context.Context, kubeconfig string, o order, report reporter) error {
	actor := resources.ActorRef{Atespace: o.space, Name: o.actor}
	report.note("preparing actor " + actor.String())
	if err := prepareActor(stop, kubeconfig, o.agent, actor, "", o.policy); err != nil {
		return err
	}
	over, err := runTask(ctx, stop, kubeconfig, actor, o.prompt, o.newContext, report)
	if over && errors.Is(err, context.Canceled) {
		err = nil // stopped before the agent got the task: only suspend it
	}
	if !over {
		return errors.Join(err, fmt.Errorf("%s is not suspended: it may still be working", actor))
	}
	return errors.Join(err, suspend(ctx, kubeconfig, actor))
}
