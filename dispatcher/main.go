// Command dispatcher hands tasks to tarkan's agents. It manages actors through
// Substrate's gRPC API and talks to the agents inside them over A2A.
package main

import (
	"context"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"path/filepath"
)

const usage = `usage: dispatcher [-kubeconfig FILE] COMMAND

  actors [-atespace NAME]                          list the actors
  send [-context ID] <atespace>/<actor> <prompt>   run a task and watch it
`

func main() {
	home, err := os.UserHomeDir()
	if err != nil {
		fail(err)
	}
	kubeconfig := flag.String("kubeconfig", filepath.Join(home, ".tarkan/var/kubeconfig"), "kubeconfig of the tarkan cluster")
	flag.Usage = func() { fmt.Fprint(os.Stderr, usage) }
	flag.Parse()

	// Ctrl+C cancels ctx, and with it every call that is under way.
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt)
	defer stop()

	args := flag.Args()
	if len(args) == 0 {
		flag.Usage()
		os.Exit(2)
	}
	switch args[0] {
	case "actors":
		err = runActors(ctx, *kubeconfig, args[1:])
	case "send":
		err = runSend(ctx, *kubeconfig, args[1:])
	default:
		flag.Usage()
		os.Exit(2)
	}
	if err != nil {
		fail(err)
	}
}

func fail(err error) {
	fmt.Fprintln(os.Stderr, "error:", err)
	os.Exit(1)
}
