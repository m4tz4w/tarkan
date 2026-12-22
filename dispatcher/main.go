// Command dispatcher will hand tasks to tarkan's agents. For now it connects to
// Substrate over gRPC and lists the actors.
package main

import (
	"context"
	"flag"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strings"
	"text/tabwriter"
	"time"

	ateapi "go.ate.dev/substrate/api/ateapi/v1"
	"go.ate.dev/substrate/internal/ateclient"
)

func main() {
	home, err := os.UserHomeDir()
	if err != nil {
		log.Fatal(err)
	}
	kubeconfig := flag.String("kubeconfig", filepath.Join(home, ".tarkan/var/kubeconfig"), "kubeconfig of the tarkan cluster")
	atespace := flag.String("atespace", "", "list only the actors of this atespace")
	flag.Parse()

	// With no endpoint and no token file, ateclient port-forwards to the API
	// server and mints a token that is valid for one hour.
	client, err := ateclient.NewClient(context.Background(), *kubeconfig, "", "", "", false)
	if err != nil {
		log.Fatalf("connect to substrate: %v", err)
	}

	actors, err := listActors(client, *atespace)
	client.Close() // stops the port-forward too
	if err != nil {
		log.Fatalf("list actors: %v", err)
	}
	printActors(actors)
}

// listActors asks for one page after another until the server has no more.
func listActors(client ateapi.ControlClient, atespace string) ([]*ateapi.Actor, error) {
	// The deadline travels with the call: the server gives up as well.
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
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
