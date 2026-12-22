package main

import (
	"context"
	"flag"
	"fmt"
	"os"
	"strings"
	"text/tabwriter"
	"time"

	ateapi "go.ate.dev/substrate/api/ateapi/v1"
	"go.ate.dev/substrate/internal/ateclient"
)

func runActors(ctx context.Context, kubeconfig string, args []string) error {
	flags := flag.NewFlagSet("actors", flag.ExitOnError)
	atespace := flags.String("atespace", "", "list only the actors of this atespace")
	flags.Parse(args)

	return withSubstrate(ctx, kubeconfig, func(client ateapi.ControlClient) error {
		actors, err := listActors(ctx, client, *atespace)
		if err != nil {
			return fmt.Errorf("list actors: %w", err)
		}
		printActors(actors)
		return nil
	})
}

// withSubstrate connects to Substrate's API for the time of one do call. The
// token of a connection is valid for one hour and a task can take longer, so
// connections are not kept while a task runs.
func withSubstrate(ctx context.Context, kubeconfig string, do func(ateapi.ControlClient) error) error {
	// With no endpoint and no token file, ateclient port-forwards to the API
	// server and mints the token itself.
	client, err := ateclient.NewClient(ctx, kubeconfig, "", "", "", false)
	if err != nil {
		return fmt.Errorf("connect to substrate: %w", err)
	}
	defer client.Close() // stops the port-forward too
	return do(client)
}

// listActors asks for one page after another until the server has no more.
func listActors(ctx context.Context, client ateapi.ControlClient, atespace string) ([]*ateapi.Actor, error) {
	// The deadline travels with the call: the server gives up as well.
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()

	var actors []*ateapi.Actor
	pageToken := ""
	for {
		resp, err := client.ListActors(ctx, &ateapi.ListActorsRequest{
			Atespace: atespace,
			Options:  &ateapi.ListOptions{PageSize: 100, PageToken: pageToken},
		})
		if err != nil {
			return nil, err
		}
		actors = append(actors, resp.GetActors()...)
		pageToken = resp.GetNextPageToken()
		if pageToken == "" {
			return actors, nil
		}
	}
}

func printActors(actors []*ateapi.Actor) {
	table := tabwriter.NewWriter(os.Stdout, 0, 0, 3, ' ', 0)
	fmt.Fprintln(table, "ATESPACE\tNAME\tTEMPLATE\tSTATE")
	for _, actor := range actors {
		// Get methods are safe on missing messages: they return empty values.
		state := strings.TrimPrefix(actor.GetStatus().GetState().String(), "ACTOR_STATE_")
		fmt.Fprintf(table, "%s\t%s\t%s\t%s\n", actor.GetMetadata().GetAtespace(),
			actor.GetMetadata().GetName(), actor.GetActorTemplate().GetName(), state)
	}
	table.Flush()
}
