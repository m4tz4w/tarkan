package main

import (
	"context"
	"testing"

	"google.golang.org/grpc"

	ateapi "go.ate.dev/substrate/api/ateapi/v1"
)

// fakeAPI answers only ListActorTemplates, one template per page.
type fakeAPI struct {
	ateapi.ControlClient
	templates []*ateapi.ActorTemplate
}

func (f *fakeAPI) ListActorTemplates(_ context.Context, req *ateapi.ListActorTemplatesRequest, _ ...grpc.CallOption) (*ateapi.ListActorTemplatesResponse, error) {
	page := len(req.GetOptions().GetPageToken()) // "", "x", "xx", ...
	resp := &ateapi.ListActorTemplatesResponse{ActorTemplates: f.templates[page : page+1]}
	if page+1 < len(f.templates) {
		resp.NextPageToken = req.GetOptions().GetPageToken() + "x"
	}
	return resp, nil
}

func template(name, goldenTag string) *ateapi.ActorTemplate {
	golden := &ateapi.GoldenSnapshotStatus{}
	if goldenTag != "" {
		golden.GoldenTag = &ateapi.ObjectRef{Name: goldenTag}
	}
	return &ateapi.ActorTemplate{
		Metadata: &ateapi.ResourceMetadata{Name: name},
		Status:   &ateapi.ActorTemplateStatus{GoldenSnapshotStatus: golden},
	}
}

func TestNewestTemplate(t *testing.T) {
	api := &fakeAPI{templates: []*ateapi.ActorTemplate{
		template("coder-20261221-142441", "g"),
		template("coder-20261221-151204", "g"),
		template("coder-20261221-160000", ""),        // golden still building
		template("coder-extra-20261222-000000", "g"), // another agent
		template("coder-20261220-1241", "g"),         // older, minutes only
	}}
	for agent, want := range map[string]string{"coder": "coder-20261221-151204", "nobody": ""} {
		got, err := newestTemplate(context.Background(), api, "work", templatesOf(agent))
		if err != nil || got != want {
			t.Errorf("newest template of %s = %q, %v; want %q", agent, got, err, want)
		}
	}
}
