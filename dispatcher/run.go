package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/exec"
	"regexp"
	"strings"
	"time"

	"github.com/a2aproject/a2a-go/v2/a2a"
	"github.com/a2aproject/a2a-go/v2/a2aclient"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/encoding/protojson"

	ateapi "go.ate.dev/substrate/api/ateapi/v1"
	"go.ate.dev/substrate/internal/resources"
)

const (
	apiTimeout = 30 * time.Second
	// suspendTimeout is long: the call returns once the memory is saved.
	suspendTimeout = 5 * time.Minute
)

// agentConfig is what "tarkan render <agent> --json" prints.
type agentConfig struct {
	Space  string          `json:"space"`
	Egress json.RawMessage `json:"egress"`
}

func runRun(ctx context.Context, kubeconfig string, args []string) error {
	flags := flag.NewFlagSet("run", flag.ExitOnError)
	template := flags.String("template", "", "template of a new actor (default: the agent's newest ready one)")
	newContext := flags.Bool("new", false, "start a new conversation instead of continuing the last one")
	keep := flags.Bool("keep", false, "do not suspend the actor after the task")
	flags.Parse(args)
	if flags.NArg() < 2 || flags.NArg() > 3 {
		return errors.New("usage: dispatcher run [-template NAME] [-new] [-keep] <agent> <actor> [prompt]")
	}
	agent, prompt := flags.Arg(0), flags.Arg(2)

	config, policy, err := loadAgent(ctx, agent)
	if err != nil {
		return err
	}
	actor := resources.ActorRef{Atespace: config.Space, Name: flags.Arg(1)}
	err = prepareActor(ctx, kubeconfig, agent, actor, *template, policy)
	if err != nil || prompt == "" {
		return err
	}

	over, err := runTask(ctx, context.Background(), kubeconfig, actor, prompt, *newContext, printer)
	if *keep {
		return err
	}
	if !over {
		fmt.Fprintf(os.Stderr, "%s is not suspended: it may still be working\n", actor)
		return err
	}
	return errors.Join(err, suspend(ctx, kubeconfig, actor))
}

// prepareActor makes sure that the actor exists and has the agent's current
// egress policy. It does not wake the actor.
func prepareActor(ctx context.Context, kubeconfig, agent string, actor resources.ActorRef, template string, policy *ateapi.EgressPolicy) error {
	return withSubstrate(ctx, kubeconfig, func(client ateapi.ControlClient) error {
		ctx, cancel := context.WithTimeout(ctx, apiTimeout)
		defer cancel()
		if err := ensureActor(ctx, client, agent, actor, template); err != nil {
			return err
		}
		// Before the first task: the gateway denies everything without a policy.
		return setEgress(ctx, client, actor, policy)
	})
}

// loadAgent asks tarkan's CLI, which owns agent.yaml and the access blocks.
func loadAgent(ctx context.Context, agent string) (agentConfig, *ateapi.EgressPolicy, error) {
	var config agentConfig
	output, err := exec.CommandContext(ctx, "tarkan", "render", agent, "--json").Output()
	var exit *exec.ExitError
	if errors.As(err, &exit) {
		return config, nil, fmt.Errorf("tarkan render %s: %s", agent, strings.TrimSpace(string(exit.Stderr)))
	}
	if err != nil {
		return config, nil, fmt.Errorf("tarkan render %s: %w", agent, err)
	}
	if err := json.Unmarshal(output, &config); err != nil {
		return config, nil, fmt.Errorf("read the output of tarkan render: %w", err)
	}
	policy := &ateapi.EgressPolicy{}
	if err := protojson.Unmarshal(config.Egress, policy); err != nil {
		return config, nil, fmt.Errorf("read the egress policy of %s: %w", agent, err)
	}
	return config, policy, nil
}

// ensureActor creates the actor unless it exists. An existing actor keeps its
// template: a newer build does not change it.
func ensureActor(ctx context.Context, client ateapi.ControlClient, agent string, actor resources.ActorRef, template string) error {
	ofAgent := templatesOf(agent)
	existing, err := client.GetActor(ctx, &ateapi.GetActorRequest{Actor: actor.ToObjectRef()})
	if err == nil {
		used := existing.GetActorTemplate().GetName()
		if template != "" && template != used {
			return fmt.Errorf("actor %s already exists with template %s", actor, used)
		}
		if template == "" && !ofAgent.MatchString(used) {
			return fmt.Errorf("actor %s belongs to another agent: its template is %s", actor, used)
		}
		fmt.Printf("actor    %s (exists, template %s)\n", actor, used)
		return nil
	}
	if status.Code(err) != codes.NotFound {
		return fmt.Errorf("get actor %s: %w", actor, err)
	}

	if template == "" {
		if template, err = newestTemplate(ctx, client, actor.Atespace, ofAgent); err != nil {
			return err
		}
		if template == "" {
			return fmt.Errorf("%s has no template with a ready golden snapshot; run tarkan build %s", agent, agent)
		}
	}
	// A new actor starts suspended.
	_, err = client.CreateActor(ctx, &ateapi.CreateActorRequest{Actor: &ateapi.Actor{
		Metadata:      &ateapi.ResourceMetadata{Atespace: actor.Atespace, Name: actor.Name},
		ActorTemplate: &ateapi.ObjectRef{Atespace: actor.Atespace, Name: template},
	}})
	if err != nil {
		return fmt.Errorf("create actor %s: %w", actor, err)
	}
	fmt.Printf("actor    %s (new, template %s)\n", actor, template)
	return nil
}

// templatesOf matches the names that tarkan build gives to an agent's templates:
// <agent>-YYYYmmdd-HHMMSS.
func templatesOf(agent string) *regexp.Regexp {
	return regexp.MustCompile("^" + regexp.QuoteMeta(agent) + `-\d{8}-\d{4,6}$`)
}

// newestTemplate returns "" if no matching template has a golden snapshot.
func newestTemplate(ctx context.Context, client ateapi.ControlClient, atespace string, pattern *regexp.Regexp) (string, error) {
	newest, pageToken := "", ""
	for {
		resp, err := client.ListActorTemplates(ctx, &ateapi.ListActorTemplatesRequest{
			Atespace: atespace,
			Options:  &ateapi.ListOptions{PageSize: 100, PageToken: pageToken},
		})
		if err != nil {
			return "", fmt.Errorf("list templates: %w", err)
		}
		for _, template := range resp.GetActorTemplates() {
			name := template.GetMetadata().GetName()
			ready := template.GetStatus().GetGoldenSnapshotStatus().GetGoldenTag().GetName() != ""
			// The names end in a timestamp, so they sort by time.
			if ready && pattern.MatchString(name) && name > newest {
				newest = name
			}
		}
		pageToken = resp.GetNextPageToken()
		if pageToken == "" {
			return newest, nil
		}
	}
}

// setEgress makes the actor's egress policy match the agent's current one.
func setEgress(ctx context.Context, client ateapi.ControlClient, actor resources.ActorRef, policy *ateapi.EgressPolicy) error {
	current, err := client.GetActorEgressPolicy(ctx, &ateapi.GetActorEgressPolicyRequest{
		Actor: actor.ToObjectRef(), Name: resources.SingletonName,
	})
	switch status.Code(err) {
	case codes.OK:
		// The uid and version in it say which policy is replaced.
		policy.Metadata = current.GetMetadata()
		_, err = client.UpdateActorEgressPolicy(ctx, &ateapi.UpdateActorEgressPolicyRequest{
			Actor: actor.ToObjectRef(), EgressPolicy: policy,
		})
	case codes.NotFound:
		policy.Metadata = &ateapi.ResourceMetadata{Atespace: actor.Atespace, Name: resources.SingletonName}
		_, err = client.CreateActorEgressPolicy(ctx, &ateapi.CreateActorEgressPolicyRequest{
			Actor: actor.ToObjectRef(), EgressPolicy: policy,
		})
	}
	if err != nil {
		return fmt.Errorf("set the egress policy of %s: %w", actor, err)
	}
	return nil
}

// runTask runs the prompt in the actor. over says that nothing runs in the
// agent any more, so the actor can be suspended. The end of stop cancels the
// task in the agent; the end of ctx only stops watching it.
func runTask(ctx, stop context.Context, kubeconfig string, actor resources.ActorRef, prompt string, newContext bool, report reporter) (over bool, err error) {
	connectCtx, cancel := context.WithCancel(ctx)
	defer cancel()
	detach := context.AfterFunc(stop, cancel)
	client, err := connectAgent(connectCtx, kubeconfig, actor, report)
	detach() // from now on stop must not break the connection
	if err != nil {
		// After a stop the actor has no task from here, but it may be waking up.
		return stop.Err() != nil, err
	}
	defer client.Destroy()
	if stop.Err() != nil {
		return true, stop.Err()
	}

	contextID := ""
	if !newContext {
		if contextID, err = lastContext(ctx, client); err != nil {
			return false, err
		}
	}
	state, err := watch(ctx, stop, client, prompt, contextID, report)
	if !state.Terminal() {
		return false, err
	}
	// Someone else may have started a task in another conversation.
	working, listErr := client.ListTasks(ctx, &a2a.ListTasksRequest{Status: a2a.TaskStateWorking, PageSize: 1})
	if listErr != nil {
		return false, errors.Join(err, fmt.Errorf("list the agent's tasks: %w", listErr))
	}
	return working.TotalSize == 0, err
}

// lastContext returns the conversation of the latest task, "" if there is none.
func lastContext(ctx context.Context, client *a2aclient.Client) (string, error) {
	noHistory := 0
	last, err := client.ListTasks(ctx, &a2a.ListTasksRequest{PageSize: 1, HistoryLength: &noHistory})
	if err != nil {
		return "", fmt.Errorf("list the agent's tasks: %w", err)
	}
	if len(last.Tasks) == 0 {
		return "", nil
	}
	return last.Tasks[0].ContextID, nil
}

func runSuspend(ctx context.Context, kubeconfig string, args []string) error {
	if len(args) != 1 {
		return errors.New("usage: dispatcher suspend <atespace>/<actor>")
	}
	actor, ok := parseActor(args[0])
	if !ok {
		return errors.New("usage: dispatcher suspend <atespace>/<actor>")
	}
	return suspend(ctx, kubeconfig, actor)
}

func suspend(ctx context.Context, kubeconfig string, actor resources.ActorRef) error {
	return withSubstrate(ctx, kubeconfig, func(client ateapi.ControlClient) error {
		ctx, cancel := context.WithTimeout(ctx, suspendTimeout)
		defer cancel()
		if _, err := client.SuspendActor(ctx, &ateapi.SuspendActorRequest{Actor: actor.ToObjectRef()}); err != nil {
			return fmt.Errorf("suspend %s: %w", actor, err)
		}
		fmt.Printf("suspended %s\n", actor)
		return nil
	})
}
