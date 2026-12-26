package loom

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"net/http"
	"os"
	"reflect"
	"testing"
)

type notAppliedVectors struct {
	Description string             `json:"description"`
	Vectors     []notAppliedVector `json:"vectors"`
}

type notAppliedVector struct {
	Name     string                     `json:"name"`
	Op       string                     `json:"op"`
	ReadOnly bool                       `json:"read_only"`
	Applied  *appliedRow                `json:"applied"`
	Payload  map[string]json.RawMessage `json:"payload"`
	Headers  map[string]string          `json:"headers"`
	Answer   json.RawMessage            `json:"answer"`
	Raises   *notAppliedRaises          `json:"raises"`
}

type notAppliedRaises struct {
	Fields  []string `json:"fields"`
	Stored  bool     `json:"stored"`
	Message *string  `json:"message"`
}

// appliedRow is a row's fields and proofs in the file's order, which a map does not keep:
// the order is the order of the error's fields.
type appliedRow []appliedField

func (r *appliedRow) UnmarshalJSON(raw []byte) error {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	if token, err := decoder.Token(); err != nil || token != json.Delim('{') {
		return fmt.Errorf("a row is an object of request field to proof field: %s", raw)
	}
	for decoder.More() {
		var field, proof string
		token, err := decoder.Token()
		if err != nil {
			return err
		}
		field, _ = token.(string)
		if err := decoder.Decode(&proof); err != nil {
			return err
		}
		*r = append(*r, appliedField{name: field, proof: proof})
	}
	return nil
}

// TestNotAppliedVectors holds the check to the vectors every Loom SDK reads: the missing
// fields, and the Error built from them. A vector with a null row also goes through
// notApplied on the answer's bytes, as a call does.
func TestNotAppliedVectors(t *testing.T) {
	raw, err := os.ReadFile("../testdata/not_applied_vectors.json")
	if errors.Is(err, fs.ErrNotExist) {
		t.Skip("the not-applied vectors live in the Loom repository, outside this module")
	}
	if err != nil {
		t.Fatal(err)
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	var file notAppliedVectors
	if err := decoder.Decode(&file); err != nil {
		t.Fatalf("the vector file: %v", err)
	}
	if file.Description == "" || len(file.Vectors) == 0 {
		t.Fatal("the vector file holds no description or no vector")
	}
	names := map[string]bool{}
	for _, vector := range file.Vectors {
		if vector.Name == "" || names[vector.Name] {
			t.Fatalf("vector name %q is empty or repeated", vector.Name)
		}
		names[vector.Name] = true
		t.Run(vector.Name, func(t *testing.T) {
			header := http.Header{}
			for name, value := range vector.Headers {
				// As sent: a name keeps its case, which the check must not depend on.
				header[name] = append(header[name], value)
			}
			// A null row is the op's row in the generated table, as a call checks it.
			applied := appliedFieldOperations[vector.Op]
			if vector.Applied != nil {
				applied = *vector.Applied
			}
			answer, ok := readAnswer(vector.Answer)
			if !ok {
				t.Fatalf("answer %s is not a JSON object", vector.Answer)
			}
			// A null row is also checked as a call checks it: on the answer's bytes, through
			// the scan that decides whether to decode them.
			if vector.Applied == nil {
				payload, err := json.Marshal(vector.Payload)
				if err != nil {
					t.Fatal(err)
				}
				got := notApplied(vector.Op, 200, payload, vector.Answer, header, "")
				if vector.Raises == nil {
					if got != nil {
						t.Fatalf("notApplied = %v, want nil", got)
					}
				} else if got == nil || !reflect.DeepEqual(got.Fields(), vector.Raises.Fields) || got.Stored() != vector.Raises.Stored {
					t.Fatalf("notApplied = %v, want %v with stored %v", got, vector.Raises.Fields, vector.Raises.Stored)
				}
			}
			fields := missingFields(sentFields(applied, vector.Payload, audienceSent(header)), answer)
			if vector.Raises == nil {
				if len(fields) != 0 {
					t.Fatalf("missing = %v, want none", fields)
				}
				return
			}
			if !reflect.DeepEqual(fields, vector.Raises.Fields) {
				t.Fatalf("missing = %v, want %v", fields, vector.Raises.Fields)
			}
			stored := !vector.ReadOnly
			if stored != vector.Raises.Stored {
				t.Fatalf("stored = %v, want %v", stored, vector.Raises.Stored)
			}
			if message := vector.Raises.Message; message != nil {
				if got := notAppliedMessage(vector.Op, fields, stored); got != *message {
					t.Fatalf("message = %q, want %q", got, *message)
				}
			}
		})
	}
}

// TestAnIgnoredArgsKeyCountsOnlyWithAList holds the scan that spares a second decode: the
// key counts only with a list for its value, so an answer with "ignored_args": null, as
// every live.query answer has, is not decoded again.
func TestAnIgnoredArgsKeyCountsOnlyWithAList(t *testing.T) {
	for _, tc := range []struct {
		answer string
		want   bool
	}{
		{`{"ignored_args":["limit"]}`, true},
		{"{\"ignored_args\" :\n\t[\"limit\"]}", true},
		{`{"ignored_args":null,"items":[]}`, false},
		{`{"ignored_args": null, "note": "ignored_args"}`, false},
		{`{"rows":[]}`, false},
		{`{"ignored_args":null,"items":[{"ignored_args":["x"]}]}`, true},
	} {
		if got := namesIgnored([]byte(tc.answer)); got != tc.want {
			t.Errorf("namesIgnored(%s) = %v, want %v", tc.answer, got, tc.want)
		}
	}
}

// TestAnAnswerIsReadWhenItCanShowAFieldNotApplied holds the check's shortcut: a sent field
// with no proof is told by ignored_args alone, so an answer that names none passes unread,
// and a sent field with a proof still has the answer read.
func TestAnAnswerIsReadWhenItCanShowAFieldNotApplied(t *testing.T) {
	payload := []byte(`{"query": "x", "snippet_chars": 80}`)
	if err := notApplied("search.query", 200, payload, []byte(`{"results": []}`), http.Header{}, ""); err != nil {
		t.Fatalf("an answer that names no ignored_args: %v", err)
	}
	named := []byte(`{"results": [], "ignored_args": ["snippet_chars"]}`)
	err := notApplied("search.query", 200, payload, named, http.Header{}, "")
	if err == nil || !reflect.DeepEqual(err.Fields(), []string{"snippet_chars"}) || err.Stored() {
		t.Fatalf("an answer that names snippet_chars: %v", err)
	}
	header := http.Header{"X-Loom-Audience": {"group:g"}}
	err = notApplied("search.query", 200, payload, []byte(`{"results": []}`), header, "")
	if err == nil || !reflect.DeepEqual(err.Fields(), []string{"audience"}) {
		t.Fatalf("an audience the answer does not echo: %v", err)
	}
}
