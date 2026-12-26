package loom

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"testing"
)

// The shared read parity vectors: one call per read op of the server's surface census.
// The typed method sends each vector's request and returns the answer unchanged, or the
// refusal's code and status. The other SDKs and the live parity test read the same files;
// tests/read_parity.py states the comparison every one of them makes.

type parityVector struct {
	Op       string          `json:"op"`
	Request  json.RawMessage `json:"request"`
	Answer   json.RawMessage `json:"answer"`
	Volatile []string        `json:"volatile"`
	Refusal  *struct {
		Status int    `json:"status"`
		Code   string `json:"code"`
		Why    string `json:"why"`
	} `json:"refusal"`
}

// parityCall decodes a vector's request into the op's typed input, calls the typed method
// and returns its typed output.
type parityCall func(context.Context, *Client, json.RawMessage) (any, error)

func typedCall[In, Out any](call func(context.Context, *Client, In) (*Out, error)) parityCall {
	return func(ctx context.Context, c *Client, raw json.RawMessage) (any, error) {
		var in In
		if err := json.Unmarshal(raw, &in); err != nil {
			return nil, err
		}
		return call(ctx, c, in)
	}
}

// One entry per vector, written by hand: TestReadParity fails when a vector has none.
var parityCalls = map[string]parityCall{
	"audit.reads": typedCall(func(ctx context.Context, c *Client, in AuditReadsInput) (*AuditReadsOutput, error) {
		return c.Audit.Reads(ctx, WithInput(in))
	}),
	"code.repos": typedCall(func(ctx context.Context, c *Client, in CodeReposInput) (*CodeReposOutput, error) {
		return c.Code.Repos(ctx, WithInput(in))
	}),
	"compliance.export": typedCall(func(ctx context.Context, c *Client, in ComplianceExportInput) (*ComplianceExportOutput, error) {
		return c.Compliance.Export(ctx, in)
	}),
	"content.screen": typedCall(func(ctx context.Context, c *Client, in ContentScreenInput) (*ContentScreenOutput, error) {
		return c.Content.Screen(ctx, in.Text, WithInput(in))
	}),
	"content.screen_terms.list": typedCall(func(ctx context.Context, c *Client, in ContentScreenTermsListInput) (*ContentScreenTermsListOutput, error) {
		return c.Content.ScreenTermsList(ctx, WithInput(in))
	}),
	"context.pack": typedCall(func(ctx context.Context, c *Client, in ContextPackInput) (*ContextPackOutput, error) {
		return c.Context.Pack(ctx, "", WithInput(in))
	}),
	"cost.budget_status": typedCall(func(ctx context.Context, c *Client, in CostBudgetStatusInput) (*CostBudgetStatusOutput, error) {
		return c.Cost.BudgetStatus(ctx, WithInput(in))
	}),
	"cost.summary": typedCall(func(ctx context.Context, c *Client, in CostSummaryInput) (*CostSummaryOutput, error) {
		return c.Cost.Summary(ctx, in)
	}),
	"credentials.list": typedCall(func(ctx context.Context, c *Client, in CredentialsListInput) (*CredentialsListOutput, error) {
		return c.Credentials.List(ctx, WithInput(in))
	}),
	"delegation.admin_consent.list": typedCall(func(ctx context.Context, c *Client, in DelegationAdminConsentListInput) (*DelegationAdminConsentListOutput, error) {
		return c.Delegation.AdminConsentList(ctx, WithInput(in))
	}),
	"delegation.list": typedCall(func(ctx context.Context, c *Client, in DelegationListInput) (*DelegationListOutput, error) {
		return c.Delegation.List(ctx, WithInput(in))
	}),
	"entity.history": typedCall(func(ctx context.Context, c *Client, in EntityHistoryInput) (*EntityHistoryOutput, error) {
		return c.Entity.History(ctx, WithInput(in))
	}),
	"entity.suggestions": typedCall(func(ctx context.Context, c *Client, in EntitySuggestionsInput) (*EntitySuggestionsOutput, error) {
		return c.Entity.Suggestions(ctx, WithInput(in))
	}),
	"erasure.list": typedCall(func(ctx context.Context, c *Client, in ErasureListInput) (*ErasureListOutput, error) {
		return c.Erasure.List(ctx, WithInput(in))
	}),
	"erasure.status": typedCall(func(ctx context.Context, c *Client, in ErasureStatusInput) (*ErasureStatusOutput, error) {
		return c.Erasure.Status(ctx, in.ErasureID, WithInput(in))
	}),
	"governance.labelled_list": typedCall(func(ctx context.Context, c *Client, in GovernanceLabelledListInput) (*GovernanceLabelledListOutput, error) {
		return c.Governance.LabelledList(ctx, in.View, WithInput(in))
	}),
	"identity.members_in": typedCall(func(ctx context.Context, c *Client, in IdentityMembersInInput) (*IdentityMembersInOutput, error) {
		return c.Identity.MembersIn(ctx, in)
	}),
	"insights.query": typedCall(func(ctx context.Context, c *Client, in InsightsQueryInput) (*InsightsQueryOutput, error) {
		return c.Insights.Query(ctx, in.SQL, WithInput(in))
	}),
	"knowledge.access.explain": typedCall(func(ctx context.Context, c *Client, in KnowledgeAccessExplainInput) (*KnowledgeAccessExplainOutput, error) {
		return c.Knowledge.AccessExplain(ctx, in)
	}),
	"knowledge.catalog": typedCall(func(ctx context.Context, c *Client, in KnowledgeCatalogInput) (*KnowledgeCatalogOutput, error) {
		return c.Knowledge.Catalog(ctx, WithInput(in))
	}),
	"knowledge.citations.check": typedCall(func(ctx context.Context, c *Client, in KnowledgeCitationsCheckInput) (*KnowledgeCitationsCheckOutput, error) {
		return c.Knowledge.CitationsCheck(ctx, in)
	}),
	"knowledge.composite.list": typedCall(func(ctx context.Context, c *Client, in KnowledgeCompositeListInput) (*KnowledgeCompositeListOutput, error) {
		return c.Knowledge.CompositeList(ctx, WithInput(in))
	}),
	"knowledge.get": typedCall(func(ctx context.Context, c *Client, in KnowledgeGetInput) (*KnowledgeGetOutput, error) {
		return c.Knowledge.Get(ctx, "", WithInput(in))
	}),
	"knowledge.list": typedCall(func(ctx context.Context, c *Client, in KnowledgeListInput) (*KnowledgeListOutput, error) {
		return c.Knowledge.List(ctx, WithInput(in))
	}),
	"knowledge.query": typedCall(func(ctx context.Context, c *Client, in KnowledgeQueryInput) (*KnowledgeQueryOutput, error) {
		return c.Knowledge.Query(ctx, in)
	}),
	"knowledge.search": typedCall(func(ctx context.Context, c *Client, in KnowledgeSearchInput) (*KnowledgeSearchOutput, error) {
		return c.Knowledge.Search(ctx, in.Query, WithInput(in))
	}),
	"knowledge.source.inspect": typedCall(func(ctx context.Context, c *Client, in KnowledgeSourceInspectInput) (*KnowledgeSourceInspectOutput, error) {
		return c.Knowledge.SourceInspect(ctx, in.Name, WithInput(in))
	}),
	"knowledge.source.list": typedCall(func(ctx context.Context, c *Client, in KnowledgeSourceListInput) (*KnowledgeSourceListOutput, error) {
		return c.Knowledge.SourceList(ctx, WithInput(in))
	}),
	"knowledge.source.list_org": typedCall(func(ctx context.Context, c *Client, in KnowledgeSourceListOrgInput) (*KnowledgeSourceListOrgOutput, error) {
		return c.Knowledge.SourceListOrg(ctx, WithInput(in))
	}),
	"knowledge.source.locate": typedCall(func(ctx context.Context, c *Client, in KnowledgeSourceLocateInput) (*KnowledgeSourceLocateOutput, error) {
		return c.Knowledge.SourceLocate(ctx, in)
	}),
	"knowledge.vector_search_status": typedCall(func(ctx context.Context, c *Client, in KnowledgeVectorSearchStatusInput) (*KnowledgeVectorSearchStatusOutput, error) {
		return c.Knowledge.VectorSearchStatus(ctx, WithInput(in))
	}),
	"live.query": typedCall(func(ctx context.Context, c *Client, in LiveQueryInput) (*LiveQueryOutput, error) {
		return c.Live.Query(ctx, WithInput(in))
	}),
	"live.source.list": typedCall(func(ctx context.Context, c *Client, in LiveSourceListInput) (*LiveSourceListOutput, error) {
		return c.Live.SourceList(ctx, WithInput(in))
	}),
	"memory.search": typedCall(func(ctx context.Context, c *Client, in MemorySearchInput) (*MemorySearchOutput, error) {
		return c.Memory.Search(ctx, in.Query, WithInput(in))
	}),
	"namespace.worklist": typedCall(func(ctx context.Context, c *Client, in NamespaceWorklistInput) (*NamespaceWorklistOutput, error) {
		return c.Namespace.Worklist(ctx, WithInput(in))
	}),
	"ops.capabilities": typedCall(func(ctx context.Context, c *Client, in OpsCapabilitiesInput) (*OpsCapabilitiesOutput, error) {
		return c.Ops.Capabilities(ctx, WithInput(in))
	}),
	"ops.incidents": typedCall(func(ctx context.Context, c *Client, in OpsIncidentsInput) (*OpsIncidentsOutput, error) {
		return c.Ops.Incidents(ctx, WithInput(in))
	}),
	"org.identity_source": typedCall(func(ctx context.Context, c *Client, in OrgIdentitySourceInput) (*OrgIdentitySourceOutput, error) {
		return c.Org.IdentitySource(ctx, WithInput(in))
	}),
	"search.query": typedCall(func(ctx context.Context, c *Client, in SearchQueryInput) (*SearchQueryOutput, error) {
		return c.LoomSearch.Query(ctx, in.Query, WithInput(in))
	}),
	"session.list": typedCall(func(ctx context.Context, c *Client, in SessionListInput) (*SessionListOutput, error) {
		return c.Session.List(ctx, WithInput(in))
	}),
	"session.receipt": typedCall(func(ctx context.Context, c *Client, in SessionReceiptInput) (*SessionReceiptOutput, error) {
		return c.Session.Receipt(ctx, WithInput(in))
	}),
	"tracker.contract": typedCall(func(ctx context.Context, c *Client, in TrackerContractInput) (*TrackerContractOutput, error) {
		return c.Tracker.Contract(ctx, WithInput(in))
	}),
	"tracker.source.inspect": typedCall(func(ctx context.Context, c *Client, in TrackerSourceInspectInput) (*TrackerSourceInspectOutput, error) {
		return c.Tracker.SourceInspect(ctx, WithInput(in))
	}),
}

// parityStamps is what a client adds to a call that does not carry it: the identity it was
// built with, and "-", the placeholder the server reads as no user, session or run.
var parityStamps = map[string]any{
	"org": "acme", "namespace": "team", "agent": "parity", "user_id": "-", "session_id": "-", "run_id": "-",
}

var pointerEscape = strings.NewReplacer("~", "~0", "/", "~1")

// parityNormalized is value without the members volatile points at and without every object
// key whose value is null.
func parityNormalized(value any, volatile []string) any {
	var walk func(v any, at string) any
	walk = func(v any, at string) any {
		switch v := v.(type) {
		case map[string]any:
			kept := map[string]any{}
			for k, x := range v {
				path := at + "/" + pointerEscape.Replace(k)
				if x != nil && !slices.Contains(volatile, path) {
					kept[k] = walk(x, path)
				}
			}
			return kept
		case []any:
			items := make([]any, len(v))
			for i, x := range v {
				items[i] = walk(x, at+"/"+strconv.Itoa(i))
			}
			return items
		default:
			return v
		}
	}
	return walk(value, "")
}

// parityUnstamped is received without the keys its client stamped: a key of parityStamps the
// request does not carry, holding the stamp's value.
func parityUnstamped(received, request map[string]any) map[string]any {
	kept := map[string]any{}
	for k, v := range received {
		if stamp, stamped := parityStamps[k]; stamped && stamp == v {
			if _, asked := request[k]; !asked {
				continue
			}
		}
		kept[k] = v
	}
	return kept
}

func parityJSON(t *testing.T, raw []byte) any {
	t.Helper()
	var value any
	if err := json.Unmarshal(raw, &value); err != nil {
		t.Fatalf("not JSON: %v: %s", err, raw)
	}
	return value
}

func TestReadParity(t *testing.T) {
	if _, err := os.Stat("../testdata/read_parity"); errors.Is(err, os.ErrNotExist) {
		t.Skip("the read parity vectors live in the Loom repository, outside this module")
	}
	paths, err := filepath.Glob("../testdata/read_parity/*.json")
	if err != nil {
		t.Fatal(err)
	}
	stems := make([]string, 0, len(paths))
	for _, path := range paths {
		stems = append(stems, strings.TrimSuffix(filepath.Base(path), ".json"))
	}
	listed := make([]string, 0, len(parityCalls))
	for op := range parityCalls {
		listed = append(listed, op)
	}
	slices.Sort(listed)
	if !slices.Equal(listed, stems) {
		t.Fatalf("parityCalls holds %v; the vectors are %v", listed, stems)
	}
	for _, path := range paths {
		raw, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		var vector parityVector
		if err := json.Unmarshal(raw, &vector); err != nil {
			t.Fatalf("%s: %v", path, err)
		}
		t.Run(vector.Op, func(t *testing.T) { checkParity(t, vector) })
	}
}

func checkParity(t *testing.T, vector parityVector) {
	status, body := http.StatusOK, []byte(vector.Answer)
	if refusal := vector.Refusal; refusal != nil {
		status = refusal.Status
		body, _ = json.Marshal(map[string]any{"detail": map[string]any{"code": refusal.Code, "message": refusal.Why}})
	}
	var paths []string
	var sent []byte
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		paths = append(paths, r.URL.Path)
		sent, _ = io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		_, _ = w.Write(body)
	}))
	defer srv.Close()
	client := New(Config{BaseURL: srv.URL, APIKey: "made-up", Org: "acme", Namespace: "team", Agent: "parity"})

	out, err := parityCalls[vector.Op](context.Background(), client, vector.Request)
	if refusal := vector.Refusal; refusal != nil {
		var refused *Error
		if !errors.As(err, &refused) || refused.Code != refusal.Code || refused.Status != refusal.Status {
			t.Fatalf("error = %v, want %s with status %d", err, refusal.Code, refusal.Status)
		}
	} else {
		if err != nil {
			t.Fatal(err)
		}
		returned, err := json.Marshal(out)
		if err != nil {
			t.Fatal(err)
		}
		got := parityNormalized(parityJSON(t, returned), vector.Volatile)
		want := parityNormalized(parityJSON(t, vector.Answer), vector.Volatile)
		if !reflect.DeepEqual(got, want) {
			t.Fatalf("answer\n got: %v\nwant: %v", got, want)
		}
	}
	if want := []string{"/v1/" + vector.Op}; !slices.Equal(paths, want) {
		t.Fatalf("requests %v, want %v", paths, want)
	}
	request, _ := parityJSON(t, vector.Request).(map[string]any)
	received, _ := parityJSON(t, sent).(map[string]any)
	if got, want := parityNormalized(parityUnstamped(received, request), nil), parityNormalized(request, nil); !reflect.DeepEqual(got, want) {
		t.Fatalf("request body\n got: %v\nwant: %v", got, want)
	}
}
