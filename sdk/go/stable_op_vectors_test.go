package loom

import (
	"bytes"
	"encoding/json"
	"errors"
	"io/fs"
	"maps"
	"os"
	"reflect"
	"slices"
	"testing"
)

// The shared stable-op vectors: per op with a contract, one request per input field and
// one answer holding every output field. Each request, beside the op's identity (the
// identity keys its input takes), and the answer are decoded into the op's generated types,
// refusing a field they lack, and encoded back, and must come out equal. The other SDKs
// read the same file.

type stableOpVectors struct {
	Description string                     `json:"description"`
	Identity    map[string]json.RawMessage `json:"identity"`
	Ops         []stableOpVector           `json:"ops"`
}

type stableOpVector struct {
	Op       string                     `json:"op"`
	Contract int                        `json:"contract"`
	Identity map[string]json.RawMessage `json:"identity"`
	Requests []struct {
		Field string                     `json:"field"`
		Body  map[string]json.RawMessage `json:"body"`
	} `json:"requests"`
	Response json.RawMessage `json:"response"`
}

// roundTrip decodes raw into T, refusing a field T lacks, encodes it back and fails
// unless the two are equal as JSON values.
func roundTrip[T any](t *testing.T, raw []byte, what string) {
	t.Helper()
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	var typed T
	if err := decoder.Decode(&typed); err != nil {
		t.Fatalf("%s: %v", what, err)
	}
	back, err := json.Marshal(typed)
	if err != nil {
		t.Fatalf("%s: %v", what, err)
	}
	var want, got map[string]any
	if err := json.Unmarshal(raw, &want); err != nil {
		t.Fatalf("%s: %v", what, err)
	}
	if err := json.Unmarshal(back, &got); err != nil {
		t.Fatalf("%s: %v", what, err)
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("%s: encoded back as %s, want %s", what, back, raw)
	}
}

func typedRoundTrip[In, Out any]() func(*testing.T, []byte, []byte, string) {
	return func(t *testing.T, request, response []byte, what string) {
		roundTrip[In](t, request, what)
		roundTrip[Out](t, response, what+" answer")
	}
}

// The ops this test has types for; a vector of any other op fails.
var stableOpTypes = map[string]func(*testing.T, []byte, []byte, string){
	"assistant.ask":             typedRoundTrip[AssistantAskInput, AssistantAskOutput](),
	"assistant.feedback.submit": typedRoundTrip[AssistantFeedbackSubmitInput, AssistantFeedbackSubmitOutput](),
	"delegation.consent_link":   typedRoundTrip[DelegationConsentLinkInput, DelegationConsentLinkOutput](),
	"delegation.list":           typedRoundTrip[DelegationListInput, DelegationListOutput](),
	"identity.members_in":       typedRoundTrip[IdentityMembersInInput, IdentityMembersInOutput](),
	"insights.catalog":          typedRoundTrip[InsightsCatalogInput, InsightsCatalogOutput](),
	"insights.query":            typedRoundTrip[InsightsQueryInput, InsightsQueryOutput](),
	"knowledge.bulk_add":        typedRoundTrip[KnowledgeBulkAddInput, KnowledgeBulkAddOutput](),
	"knowledge.catalog":         typedRoundTrip[KnowledgeCatalogInput, KnowledgeCatalogOutput](),
	"knowledge.get":             typedRoundTrip[KnowledgeGetInput, KnowledgeGetOutput](),
	"knowledge.query":           typedRoundTrip[KnowledgeQueryInput, KnowledgeQueryOutput](),
	"live.query":                typedRoundTrip[LiveQueryInput, LiveQueryOutput](),
	"memory.bulk_set":           typedRoundTrip[MemoryBulkSetInput, MemoryBulkSetOutput](),
	"memory.set":                typedRoundTrip[MemorySetInput, MemorySetOutput](),
	"search.query":              typedRoundTrip[SearchInput, SearchOutput](),
	"stewardship.get":           typedRoundTrip[StewardshipGetInput, StewardshipGetOutput](),
	"working_memory.set":        typedRoundTrip[WorkingMemorySetInput, WorkingMemorySetOutput](),
}

func TestStableOpVectors(t *testing.T) {
	raw, err := os.ReadFile("../testdata/stable_op_vectors.json")
	if errors.Is(err, fs.ErrNotExist) {
		t.Skip("the stable-op vectors live in the Loom repository, outside this module")
	}
	if err != nil {
		t.Fatal(err)
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	var file stableOpVectors
	if err := decoder.Decode(&file); err != nil {
		t.Fatalf("the vector file: %v", err)
	}
	var ops []string
	for _, vector := range file.Ops {
		ops = append(ops, vector.Op)
	}
	if want := slices.Sorted(maps.Keys(stableOpTypes)); !slices.Equal(ops, want) {
		t.Fatalf("the file holds ops %v, this test has types for %v", ops, want)
	}
	for _, vector := range file.Ops {
		t.Run(vector.Op, func(t *testing.T) {
			for _, request := range vector.Requests {
				// The identity a client sends beside the body, as far as the op takes it.
				body := maps.Clone(vector.Identity)
				maps.Copy(body, request.Body)
				encoded, err := json.Marshal(body)
				if err != nil {
					t.Fatal(err)
				}
				stableOpTypes[vector.Op](t, encoded, vector.Response, vector.Op+" "+request.Field)
			}
		})
	}
}
