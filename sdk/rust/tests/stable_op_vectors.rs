//! The shared stable-op vectors: per op with a contract, one request per input field and
//! one answer holding every output field. Each request, beside the op's identity (the
//! identity keys its input takes), and the answer go through the op's generated request and
//! response types and back, and must come out equal: a field the types drop or rename fails.
//! The other SDKs read the same file.

use std::collections::BTreeSet;

use serde::{de::DeserializeOwned, Serialize};
use serde_json::Value;

const FILE: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../testdata/stable_op_vectors.json"
);

/// The ops this test has types for; a vector of any other op fails.
const OPS: &[&str] = &[
    "assistant.ask",
    "assistant.feedback.submit",
    "delegation.consent_link",
    "delegation.list",
    "identity.members_in",
    "insights.catalog",
    "insights.query",
    "knowledge.bulk_add",
    "knowledge.catalog",
    "knowledge.get",
    "knowledge.query",
    "live.query",
    "memory.bulk_set",
    "memory.set",
    "search.query",
    "stewardship.get",
    "working_memory.set",
];

fn round_trip<T: DeserializeOwned + Serialize>(value: &Value, what: &str) {
    let typed: T =
        serde_json::from_value(value.clone()).unwrap_or_else(|error| panic!("{what}: {error}"));
    let back = serde_json::to_value(typed).unwrap_or_else(|error| panic!("{what}: {error}"));
    assert_eq!(&back, value, "{what}");
}

fn check(op: &str, request: &Value, response: &Value, what: &str) {
    use clickhouse_loom as loom;
    let answer = format!("{op} answer");
    match op {
        "assistant.ask" => {
            round_trip::<loom::AssistantAskInput>(request, what);
            round_trip::<loom::AssistantAskOutput>(response, &answer);
        }
        "assistant.feedback.submit" => {
            round_trip::<loom::AssistantFeedbackSubmitInput>(request, what);
            round_trip::<loom::AssistantFeedbackSubmitOutput>(response, &answer);
        }
        "delegation.consent_link" => {
            round_trip::<loom::DelegationConsentLinkInput>(request, what);
            round_trip::<loom::DelegationConsentLinkOutput>(response, &answer);
        }
        "delegation.list" => {
            round_trip::<loom::DelegationListInput>(request, what);
            round_trip::<loom::DelegationListOutput>(response, &answer);
        }
        "identity.members_in" => {
            round_trip::<loom::IdentityMembersInInput>(request, what);
            round_trip::<loom::IdentityMembersInOutput>(response, &answer);
        }
        "insights.catalog" => {
            round_trip::<loom::InsightsCatalogInput>(request, what);
            round_trip::<loom::InsightsCatalogOutput>(response, &answer);
        }
        "insights.query" => {
            round_trip::<loom::InsightsQueryInput>(request, what);
            round_trip::<loom::InsightsQueryOutput>(response, &answer);
        }
        "knowledge.bulk_add" => {
            round_trip::<loom::KnowledgeBulkAddInput>(request, what);
            round_trip::<loom::KnowledgeBulkAddOutput>(response, &answer);
        }
        "knowledge.catalog" => {
            round_trip::<loom::KnowledgeCatalogInput>(request, what);
            round_trip::<loom::KnowledgeCatalogOutput>(response, &answer);
        }
        "knowledge.get" => {
            round_trip::<loom::KnowledgeGetInput>(request, what);
            round_trip::<loom::KnowledgeGetOutput>(response, &answer);
        }
        "knowledge.query" => {
            round_trip::<loom::KnowledgeQueryInput>(request, what);
            round_trip::<loom::KnowledgeQueryOutput>(response, &answer);
        }
        "live.query" => {
            round_trip::<loom::LiveQueryInput>(request, what);
            round_trip::<loom::LiveQueryOutput>(response, &answer);
        }
        "memory.bulk_set" => {
            round_trip::<loom::MemoryBulkSetInput>(request, what);
            round_trip::<loom::MemoryBulkSetOutput>(response, &answer);
        }
        "memory.set" => {
            round_trip::<loom::MemorySetInput>(request, what);
            round_trip::<loom::MemorySetOutput>(response, &answer);
        }
        "search.query" => {
            round_trip::<loom::SearchInput>(request, what);
            round_trip::<loom::SearchOutput>(response, &answer);
        }
        "stewardship.get" => {
            round_trip::<loom::StewardshipGetInput>(request, what);
            round_trip::<loom::StewardshipGetOutput>(response, &answer);
        }
        "working_memory.set" => {
            round_trip::<loom::WorkingMemorySetInput>(request, what);
            round_trip::<loom::WorkingMemoryMutationOutput>(response, &answer);
        }
        other => panic!("{other}: no typed round trip for this op; add it to OPS and here"),
    }
}

#[test]
fn each_request_and_answer_keeps_every_field() {
    let raw = std::fs::read_to_string(FILE).unwrap_or_else(|error| panic!("{FILE}: {error}"));
    let file: Value = serde_json::from_str(&raw).expect("the vector file");
    let vectors = file["ops"].as_array().expect("ops");
    let ops: BTreeSet<&str> = vectors
        .iter()
        .map(|vector| vector["op"].as_str().expect("op"))
        .collect();
    assert_eq!(ops, OPS.iter().copied().collect::<BTreeSet<_>>());
    for vector in vectors {
        let op = vector["op"].as_str().expect("op");
        // The identity a client sends beside the body, as far as the op takes it.
        let identity = vector["identity"].as_object().expect("identity");
        for request in vector["requests"].as_array().expect("requests") {
            let field = request["field"].as_str().expect("field");
            let mut body = identity.clone();
            body.extend(request["body"].as_object().expect("body").clone());
            check(
                op,
                &Value::Object(body),
                &vector["response"],
                &format!("{op} {field}"),
            );
        }
    }
}
