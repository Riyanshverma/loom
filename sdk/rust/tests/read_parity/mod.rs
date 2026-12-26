//! The shared read parity vectors: one call per read op of the server's surface
//! census. The typed method sends each vector's request and returns the answer, or the
//! refusal's code and status. The other SDKs and the live parity test read the same files;
//! `tests/read_parity.py` states the comparison every one of them makes.

use super::*;
use serde_json::{Map, Number};

const VECTORS: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/../testdata/read_parity");

/// What a client adds to a call that does not carry it: the identity it was built with, and
/// "-", the placeholder the server reads as no user, session or run.
const STAMPS: [(&str, &str); 6] = [
    ("org", "acme"),
    ("namespace", "team"),
    ("agent", "parity"),
    ("user_id", "-"),
    ("session_id", "-"),
    ("run_id", "-"),
];

/// One row per vector, written by hand: `the_table_names_every_vector` fails when a
/// vector has none. Each row decodes the request into the op's typed input, calls the
/// typed method and encodes the typed output.
macro_rules! parity {
    ($($op:literal => $method:ident($input:ident)),* $(,)?) => {
        const OPS: &[&str] = &[$($op),*];

        async fn call(client: &Client, op: &str, request: Value) -> Result<Value, Error> {
            match op {
                $($op => {
                    let input: clickhouse_loom::$input =
                        serde_json::from_value(request).expect("the request decodes");
                    let output = client.$method(input).await?;
                    Ok(serde_json::to_value(output).expect("the typed output encodes"))
                })*
                _ => panic!("no parity row for {op}"),
            }
        }
    };
}

parity! {
    "audit.reads" => audit_reads(AuditReadsInput),
    "code.repos" => code_repos(CodeReposInput),
    "compliance.export" => compliance_export(ComplianceExportInput),
    "content.screen" => content_screen(ContentScreenInput),
    "content.screen_terms.list" => content_screen_terms_list(ContentScreenTermsListInput),
    "context.pack" => context_pack(ContextPackInput),
    "cost.budget_status" => cost_budget_status(BudgetStatusInput),
    "cost.summary" => cost_summary(CostSummaryInput),
    "credentials.list" => credentials_list(CredentialsListInput),
    "delegation.admin_consent.list" => delegation_admin_consent_list(AdminConsentListInput),
    "delegation.list" => delegation_list(DelegationListInput),
    "entity.history" => entity_history(EntityHistoryInput),
    "entity.suggestions" => entity_suggestions(EntitySuggestionsInput),
    "erasure.list" => erasure_list(ErasureListInput),
    "erasure.status" => erasure_status(ErasureStatusInput),
    "governance.labelled_list" => governance_labelled_list(GovernanceLabelledListInput),
    "identity.members_in" => identity_members_in(IdentityMembersInInput),
    "insights.query" => insights_query(InsightsQueryInput),
    "knowledge.access.explain" => knowledge_access_explain(KnowledgeAccessExplainInput),
    "knowledge.catalog" => knowledge_catalog(KnowledgeCatalogInput),
    "knowledge.citations.check" => knowledge_citations_check(KnowledgeCitationsCheckInput),
    "knowledge.composite.list" => knowledge_composite_list(CompositeListInput),
    "knowledge.get" => knowledge_get(KnowledgeGetInput),
    "knowledge.list" => knowledge_list(KnowledgeListInput),
    "knowledge.query" => knowledge_query(KnowledgeQueryInput),
    "knowledge.search" => knowledge_search(KnowledgeSearchInput),
    "knowledge.source.inspect" => knowledge_source_inspect(KnowledgeSourceInspectInput),
    "knowledge.source.list" => knowledge_source_list(KnowledgeSourceListInput),
    "knowledge.source.list_org" => knowledge_source_list_org(SourceListOrgInput),
    "knowledge.source.locate" => knowledge_source_locate(KnowledgeSourceLocateInput),
    "knowledge.vector_search_status" => knowledge_vector_search_status(VectorSearchStatusInput),
    "live.query" => live_query(LiveQueryInput),
    "live.source.list" => live_source_list(LiveSourceListInput),
    "memory.search" => memory_search(MemorySearchInput),
    "namespace.worklist" => namespace_worklist(NamespaceWorklistInput),
    "ops.capabilities" => ops_capabilities(OpsCapabilitiesInput),
    "ops.incidents" => ops_incidents(OpsIncidentsInput),
    "org.identity_source" => org_identity_source(OrgIdentitySourceInput),
    "search.query" => search_query(SearchInput),
    "session.list" => session_list(SessionListInput),
    "session.receipt" => session_receipt(SessionReceiptInput),
    "tracker.contract" => tracker_contract(TrackerContractInput),
    "tracker.source.inspect" => tracker_source_inspect(TrackerSourceInspectInput),
}

fn vectors() -> Vec<(String, Value)> {
    let mut paths: Vec<_> = std::fs::read_dir(VECTORS)
        .unwrap_or_else(|error| panic!("{VECTORS}: {error}"))
        .map(|entry| entry.unwrap().path())
        .filter(|path| path.extension().is_some_and(|ext| ext == "json"))
        .collect();
    paths.sort();
    paths
        .into_iter()
        .map(|path| {
            let stem = path.file_stem().unwrap().to_string_lossy().into_owned();
            let raw = std::fs::read_to_string(&path).unwrap();
            (stem, serde_json::from_str(&raw).unwrap())
        })
        .collect()
}

/// One spelling per number: an integer as an integer, whether it was written `1` or `1.0`.
fn number(n: &Number) -> Value {
    if n.as_i64().is_some() || n.as_u64().is_some() {
        return Value::Number(n.clone());
    }
    let f = n.as_f64().expect("a JSON number");
    if f.fract() == 0.0 && f.abs() < 9.0e15 {
        json!(f as i64)
    } else {
        json!(f)
    }
}

/// `value` without the members `volatile` points at and without every object key whose
/// value is null.
fn normalized(value: &Value, volatile: &[String], at: &str) -> Value {
    match value {
        Value::Object(fields) => Value::Object(
            fields
                .iter()
                .filter_map(|(key, item)| {
                    let path = format!("{at}/{}", key.replace('~', "~0").replace('/', "~1"));
                    (!item.is_null() && !volatile.contains(&path))
                        .then(|| (key.clone(), normalized(item, volatile, &path)))
                })
                .collect::<Map<_, _>>(),
        ),
        Value::Array(items) => Value::Array(
            items
                .iter()
                .enumerate()
                .map(|(i, item)| normalized(item, volatile, &format!("{at}/{i}")))
                .collect(),
        ),
        Value::Number(n) => number(n),
        other => other.clone(),
    }
}

/// Whether `returned` holds every member of `answer` with the same value. A typed output
/// writes a field the server left off with the field's declared default, so it can hold
/// members the answer does not.
fn holds(returned: &Value, answer: &Value) -> bool {
    match (returned, answer) {
        (Value::Object(have), Value::Object(want)) => want
            .iter()
            .all(|(key, item)| have.get(key).is_some_and(|got| holds(got, item))),
        (Value::Array(have), Value::Array(want)) => {
            have.len() == want.len() && have.iter().zip(want).all(|(got, item)| holds(got, item))
        }
        _ => returned == answer,
    }
}

/// `received` without the keys its client stamped: a key of `STAMPS` the request does not
/// carry, holding the stamp's value.
fn unstamped(received: &Value, request: &Value) -> Value {
    let mut kept = received.as_object().cloned().unwrap_or_default();
    kept.retain(|key, value| {
        request.get(key).is_some()
            || !STAMPS
                .iter()
                .any(|(stamp, stamped)| *stamp == key.as_str() && *value == **stamped)
    });
    Value::Object(kept)
}

#[test]
fn the_table_names_every_vector() {
    let stems: Vec<String> = vectors().into_iter().map(|(stem, _)| stem).collect();
    let mut ops: Vec<&str> = OPS.to_vec();
    ops.sort_unstable();
    assert_eq!(ops, stems);
}

#[tokio::test]
async fn each_vector_gets_its_answer_or_refusal() {
    for (op, vector) in vectors() {
        let refusal = &vector["refusal"];
        let answered = if refusal.is_null() {
            response(200, &vector["answer"], "Content-Type: application/json\r\n")
        } else {
            let body = json!({"detail": {"code": refusal["code"], "message": refusal["why"]}});
            let status = refusal["status"].as_u64().unwrap() as u16;
            response(status, body, "Content-Type: application/json\r\n")
        };
        let server = Server::new(vec![answered]);
        let client = Client::builder("acme", "team", "parity")
            .base_url(&server.url)
            .api_key("made-up")
            .build()
            .unwrap();
        let outcome = call(&client, &op, vector["request"].clone()).await;
        if refusal.is_null() {
            let volatile: Vec<String> = serde_json::from_value(vector["volatile"].clone()).unwrap();
            let returned = outcome.unwrap_or_else(|error| panic!("{op}: {error}"));
            let returned = normalized(&returned, &volatile, "");
            let answer = normalized(&vector["answer"], &volatile, "");
            assert!(
                holds(&returned, &answer),
                "{op}: the answer\n{returned:#}\ndoes not hold\n{answer:#}"
            );
        } else {
            let Err(Error::Api(error)) = &outcome else {
                panic!("{op}: {outcome:?} is not the refusal");
            };
            assert_eq!(
                (error.code.as_str(), u64::from(error.status)),
                (
                    refusal["code"].as_str().unwrap(),
                    refusal["status"].as_u64().unwrap()
                ),
                "{op}: the refusal"
            );
        }
        let sent = server.request().await;
        assert_eq!(sent.line, format!("POST /v1/{op} HTTP/1.1"));
        assert_eq!(
            normalized(&unstamped(&sent.body, &vector["request"]), &[], ""),
            normalized(&vector["request"], &[], ""),
            "{op}: the request"
        );
    }
}
