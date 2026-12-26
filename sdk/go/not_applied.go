package loom

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"slices"
	"strings"
)

// CodeNotApplied is the Code of the Error a call returns when a 2xx answer shows the
// server did not apply a field the request sent: it does not know the field, as an older
// build during a rolling upgrade does not. Fields names them and Stored tells whether a
// write was stored without them; the Error is retryable only when nothing was stored.
const CodeNotApplied = "NOT_APPLIED"

const (
	// audienceField is the field a reply echoes with the audience it was read for. An
	// operation whose row names it also counts a non-blank audienceHeader as an audience
	// sent.
	audienceField  = "audience"
	audienceHeader = "X-Loom-Audience"
	// eachEntry is how a row writes a field of each item of the request's entries.
	eachEntry = "entries[]."
)

// ignoredArgsKey is the key of an answer's ignored_args, as the bytes of a JSON answer
// that carries it hold it.
var ignoredArgsKey = []byte(`"ignored_args"`)

// namesIgnored reports whether answer's bytes hold the ignored_args key with a list for
// its value, after any blanks around the colon. A key whose value is null names no field,
// and every live.query answer carries one.
func namesIgnored(answer []byte) bool {
	for {
		at := bytes.Index(answer, ignoredArgsKey)
		if at < 0 {
			return false
		}
		answer = answer[at+len(ignoredArgsKey):]
		value := bytes.TrimLeft(answer, " \t\r\n")
		if len(value) > 0 && value[0] == ':' && bytes.HasPrefix(bytes.TrimLeft(value[1:], " \t\r\n"), []byte("[")) {
			return true
		}
	}
}

// appliedField is one request field an operation checks was applied, and the answer
// field only a server that applied it sends ("": ignored_args alone tells).
type appliedField struct{ name, proof string }

// notAppliedDetail is what a CodeNotApplied Error adds. It sits behind a pointer, so an
// Error stays comparable.
type notAppliedDetail struct {
	fields []string
	stored bool
}

// Fields names the request fields a CodeNotApplied answer shows were not applied, in the
// order the operation lists them; nil for every other code.
func (e *Error) Fields() []string {
	if e.notApplied == nil {
		return nil
	}
	return slices.Clone(e.notApplied.fields)
}

// Stored reports whether a CodeNotApplied write was stored without Fields: sending it
// again writes it again. It is false for every other code.
func (e *Error) Stored() bool { return e.notApplied != nil && e.notApplied.stored }

// sentFields returns the fields of checked that request sent, in checked's order: a
// top-level field not null, entries[].f when some entry carries f not null, and audience
// also when the request carried the audience header. The entries items are decoded only
// for a row that names a field of them.
func sentFields(checked []appliedField, request map[string]json.RawMessage, audience bool) []appliedField {
	var entries []map[string]json.RawMessage
	if slices.ContainsFunc(checked, func(field appliedField) bool { return strings.HasPrefix(field.name, eachEntry) }) {
		// Entries that are not an array of objects send no field of them.
		_ = json.Unmarshal(request["entries"], &entries)
	}
	var sent []appliedField
	for _, field := range checked {
		name, each := strings.CutPrefix(field.name, eachEntry)
		if each && slices.ContainsFunc(entries, func(item map[string]json.RawMessage) bool { return present(item[name]) }) ||
			!each && (present(request[name]) || name == audienceField && audience) {
			sent = append(sent, field)
		}
	}
	return sent
}

// notNull decodes a top-level value of an answer to whether it is not null, keeping none
// of its bytes.
type notNull bool

func (n *notNull) UnmarshalJSON(raw []byte) error {
	*n = string(raw) != "null"
	return nil
}

// shownAnswer is what the check reads of an answer: whether each top-level field is not
// null, and the names ignored_args holds.
type shownAnswer struct {
	given   map[string]notNull
	ignored []string
}

// readAnswer decodes what the check reads of answer; false when answer is not a JSON
// object. No top-level value is copied, and the answer is read a second time, for
// ignored_args, only when it carries one.
func readAnswer(answer []byte) (shownAnswer, bool) {
	var shown shownAnswer
	if json.Unmarshal(answer, &shown.given) != nil {
		return shown, false
	}
	if shown.given["ignored_args"] {
		var named struct {
			IgnoredArgs []string `json:"ignored_args"`
		}
		// A malformed ignored_args names nothing.
		_ = json.Unmarshal(answer, &named)
		shown.ignored = named.IgnoredArgs
	}
	return shown, true
}

// missingFields returns the names of the sent fields that answer shows were not applied,
// each without its entries[]. prefix: ignored_args names it, or its proof is absent or null.
func missingFields(sent []appliedField, answer shownAnswer) []string {
	var missing []string
	for _, field := range sent {
		bare := strings.TrimPrefix(field.name, eachEntry)
		if slices.Contains(answer.ignored, bare) || field.proof != "" && !bool(answer.given[field.proof]) {
			missing = append(missing, bare)
		}
	}
	return missing
}

// notAppliedMessage is the message every Loom SDK prints for an answer of op that did not
// apply fields. A stored write is never told to be sent again.
func notAppliedMessage(op string, fields []string, stored bool) string {
	done, pronoun := "answered", "them"
	if stored {
		done = "stored the write"
	}
	if len(fields) == 1 {
		pronoun = "it"
	}
	return fmt.Sprintf("%s: this server does not support %s; it %s without %s", op, strings.Join(fields, ", "), done, pronoun)
}

// audienceSent reports whether header carries a non-blank X-Loom-Audience, named in any case.
func audienceSent(header http.Header) bool {
	for name, values := range header {
		if strings.EqualFold(name, audienceHeader) && slices.ContainsFunc(values, func(v string) bool {
			return strings.TrimSpace(v) != ""
		}) {
			return true
		}
	}
	return false
}

// notApplied returns the Error for a status 2xx answer of op that shows a field of its row
// in appliedFieldOperations, sent in payload with header, was not applied; nil for an
// operation with no row, a request that sent none of its fields, and a body that is not a
// JSON object. It reads the raw answer, which a typed output may not hold all of, only
// once a checked field was sent, and, when no sent field has a proof, only when the
// answer's bytes hold the ignored_args key with a list for its value (namesIgnored): the
// row of an op with a contract holds every field it takes, required ones too, with no
// proof, so a call of such an op is decoded a second time only when the server named a
// field, or when the answer holds a list under that key elsewhere, such as in an item.
// Stored is true unless the operation is read-only.
func notApplied(op string, status int, payload, answer []byte, header http.Header, requestID string) *Error {
	checked, ok := appliedFieldOperations[op]
	if !ok {
		return nil
	}
	var request map[string]json.RawMessage
	if json.Unmarshal(payload, &request) != nil {
		return nil
	}
	sent := sentFields(checked, request, audienceSent(header))
	if len(sent) == 0 {
		return nil
	}
	// With no proof among the sent fields only ignored_args tells, so an answer that names
	// no field in it is not decoded.
	if !slices.ContainsFunc(sent, func(field appliedField) bool { return field.proof != "" }) &&
		!namesIgnored(answer) {
		return nil
	}
	shown, ok := readAnswer(answer)
	if !ok {
		return nil
	}
	fields := missingFields(sent, shown)
	if len(fields) == 0 {
		return nil
	}
	stored := !operationPolicies[op].readOnly
	return &Error{
		Op: op, Status: status, Code: CodeNotApplied, Message: notAppliedMessage(op, fields, stored),
		Category: CategoryDependency, Retryable: !stored, RequestID: requestID,
		notApplied: &notAppliedDetail{fields: fields, stored: stored},
	}
}
