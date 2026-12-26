//! The check the client runs on every 2xx answer of an operation.
//!
//! A server a release behind serves a call whose field it does not know: it answers
//! without it, names a top-level field in `ignored_args`, and drops a field of each bulk
//! entry without naming it. `APPLIED_FIELDS` names, per operation, the fields to check and
//! the answer field only a server that applied each one sends (`""`: `ignored_args` alone
//! tells). Every Loom SDK runs the same rule, held to `sdk/testdata/not_applied_vectors.json`.

use std::{collections::HashSet, fmt};

use serde::{
    de::{IgnoredAny, MapAccess, Visitor},
    Deserialize, Deserializer,
};
use serde_json::Value;

use crate::{
    session_protection::decode_answer,
    wire_models::{APPLIED_FIELDS, OP_POLICIES},
    Error,
};

/// The field a reply echoes with the audience it was read for. An operation whose row
/// names it also counts a non-blank `X-Loom-Audience` request header as an audience sent.
const AUDIENCE: &str = "audience";
/// How a row writes a field of each item of the request's `entries`.
const EACH: &str = "entries[].";
/// The key of an answer's `ignored_args`, as the bytes of a JSON answer that carries it
/// hold it.
const IGNORED_ARGS_KEY: &[u8] = b"\"ignored_args\"";

/// Whether `answer`'s bytes hold the `ignored_args` key with a list for its value, after any
/// blanks around the colon. A key whose value is null names no field, and every
/// `live.query` answer carries one.
fn names_ignored(answer: &[u8]) -> bool {
    let key = IGNORED_ARGS_KEY.len();
    let mut rest = answer;
    while let Some(at) = rest.windows(key).position(|w| w == IGNORED_ARGS_KEY) {
        rest = &rest[at + key..];
        let mut value = rest
            .iter()
            .copied()
            .filter(|b| !matches!(b, b' ' | b'\t' | b'\r' | b'\n'));
        if value.next() == Some(b':') && value.next() == Some(b'[') {
            return true;
        }
    }
    false
}

fn given(value: Option<&Value>) -> bool {
    value.is_some_and(|value| !value.is_null())
}

fn bare(field: &str) -> &str {
    field.strip_prefix(EACH).unwrap_or(field)
}

/// Whether the request sent `field`: a top-level field not null, `entries[].f` when some
/// entry carries `f` not null, and `audience` also when the request carried the header.
fn sent(payload: &Value, field: &str, audience_header: bool) -> bool {
    match field.strip_prefix(EACH) {
        Some(name) => payload
            .get("entries")
            .and_then(Value::as_array)
            .is_some_and(|entries| entries.iter().any(|entry| given(entry.get(name)))),
        None => given(payload.get(field)) || (field == AUDIENCE && audience_header),
    }
}

/// What the check reads of an answer object: the names `ignored_args` holds and the
/// top-level fields that are not null. Every other value is skipped, never built.
#[derive(Default)]
pub(crate) struct Shown {
    ignored: Vec<String>,
    given: HashSet<String>,
}

impl<'de> Deserialize<'de> for Shown {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Fields;
        impl<'de> Visitor<'de> for Fields {
            type Value = Shown;
            fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str("an answer object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Shown, A::Error> {
                let mut shown = Shown::default();
                while let Some(key) = map.next_key::<String>()? {
                    if key == "ignored_args" {
                        // An `ignored_args` that is not a list, or an entry that is not a
                        // string, names nothing.
                        if let Value::Array(names) = map.next_value::<Value>()? {
                            shown.ignored = names
                                .into_iter()
                                .filter_map(|name| match name {
                                    Value::String(name) => Some(name),
                                    _ => None,
                                })
                                .collect();
                        }
                    } else if map.next_value::<Option<IgnoredAny>>()?.is_some() {
                        shown.given.insert(key);
                    }
                }
                Ok(shown)
            }
        }
        deserializer.deserialize_map(Fields)
    }
}

/// The fields of `checked` (an operation's row of field and proof) that `payload` sent and
/// `answer` shows were not applied, in the row's order, each with its `entries[].` prefix:
/// `ignored_args` names it (the bare name of `entries[].f`), or its proof is absent or null.
pub(crate) fn missing_fields(
    checked: &[(&str, &str)],
    payload: &Value,
    answer: &Shown,
    audience_header: bool,
) -> Vec<String> {
    checked
        .iter()
        .filter(|(field, proof)| {
            sent(payload, field, audience_header)
                && (answer.ignored.iter().any(|name| name == bare(field))
                    || (!proof.is_empty() && !answer.given.contains(*proof)))
        })
        .map(|(field, _)| (*field).to_owned())
        .collect()
}

/// The field a client built with `require_write_labels` names when it holds a write back.
pub(crate) const WRITE_LABELS: &str = "write_labels";

/// The message every Loom SDK prints for an answer of `op` that did not apply `fields`. A
/// stored write is never told to be sent again.
pub(crate) fn message(op: &str, fields: &[String], stored: bool) -> String {
    if fields == [WRITE_LABELS] {
        return format!(
            "{op}: this server stores writes unlabelled until every replica runs the label release"
        );
    }
    let done = if stored {
        "stored the write"
    } else {
        "answered"
    };
    let pronoun = if fields.len() == 1 { "it" } else { "them" };
    format!(
        "{op}: this server does not support {}; it {done} without {pronoun}",
        fields.join(", ")
    )
}

/// [`Error::NotApplied`] when the answer of `op` shows a field of its `APPLIED_FIELDS` row
/// that `request` sent was not applied. `None` for an operation with no row, a request that
/// sent none of its fields, and an answer that is not a JSON object, which the caller
/// reports. `stored` is true unless the operation is read-only.
pub(crate) fn not_applied(
    op: &str,
    request: &Value,
    answer: &[u8],
    audience_header: bool,
) -> Option<Error> {
    let (_, checked) = APPLIED_FIELDS.iter().find(|(name, _)| *name == op)?;
    // A call that sends none of the fields has its answer decoded once, by the caller. With
    // no proof among the sent fields only `ignored_args` tells, so an answer whose bytes
    // hold no list under that key (`names_ignored`) is not decoded again: the row of an op
    // with a contract holds every field it takes, required ones too, with no proof.
    let (mut any, mut proved) = (false, false);
    for (field, proof) in checked.iter() {
        if sent(request, field, audience_header) {
            any = true;
            proved |= !proof.is_empty();
        }
    }
    if !any || (!proved && !names_ignored(answer)) {
        return None;
    }
    let answer: Shown = decode_answer(answer).ok()?;
    let missing = missing_fields(checked, request, &answer, audience_header);
    if missing.is_empty() {
        return None;
    }
    let read_only = OP_POLICIES
        .iter()
        .any(|(name, _, read_only, _, _)| *name == op && *read_only);
    Some(Error::NotApplied {
        op: op.into(),
        fields: missing.iter().map(|field| bare(field).to_owned()).collect(),
        stored: !read_only,
    })
}

#[cfg(test)]
mod vectors {
    use std::{collections::HashMap, fmt};

    use serde::{
        de::{MapAccess, Visitor},
        Deserialize, Deserializer,
    };

    use super::*;
    use crate::ErrorCategory;

    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Vectors {
        description: String,
        vectors: Vec<Vector>,
    }

    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Vector {
        name: String,
        op: String,
        read_only: bool,
        /// `None`: the operation's row in the generated table, as a call checks it.
        applied: Option<Row>,
        payload: Value,
        headers: HashMap<String, String>,
        answer: Value,
        raises: Option<Raises>,
    }

    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Raises {
        fields: Vec<String>,
        stored: bool,
        message: Option<String>,
    }

    /// A row's fields and proofs in the file's order, which `Value` does not keep: the
    /// order is the order of the error's fields.
    struct Row(Vec<(String, String)>);

    impl<'de> Deserialize<'de> for Row {
        fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
            struct Pairs;
            impl<'de> Visitor<'de> for Pairs {
                type Value = Row;
                fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                    f.write_str("an object of request field to proof field")
                }
                fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Row, A::Error> {
                    let mut pairs = Vec::new();
                    while let Some(pair) = map.next_entry()? {
                        pairs.push(pair);
                    }
                    Ok(Row(pairs))
                }
            }
            deserializer.deserialize_map(Pairs)
        }
    }

    /// Every vector gives the outcome every Loom SDK gives it: the fields, whether the
    /// write stood, and the message; a vector with a null row also goes through
    /// `not_applied` on the answer's bytes, as a call does. The file is read at run time
    /// from the repository, and a missing or empty file fails.
    #[test]
    fn the_shared_vectors_give_each_outcome() {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../testdata/not_applied_vectors.json"
        );
        let raw = std::fs::read_to_string(path).unwrap_or_else(|error| panic!("{path}: {error}"));
        let file: Vectors = serde_json::from_str(&raw).expect("the vector file");
        assert!(!file.description.is_empty());
        assert!(!file.vectors.is_empty(), "the vector file holds no vector");
        let mut names = std::collections::HashSet::new();
        for vector in &file.vectors {
            assert!(
                names.insert(vector.name.as_str()),
                "vector name {:?} is repeated",
                vector.name
            );
            let checked: Vec<(&str, &str)> = match &vector.applied {
                Some(row) => row
                    .0
                    .iter()
                    .map(|(field, proof)| (field.as_str(), proof.as_str()))
                    .collect(),
                None => APPLIED_FIELDS
                    .iter()
                    .find(|(name, _)| *name == vector.op)
                    .map(|(_, row)| row.to_vec())
                    .unwrap_or_default(),
            };
            let audience_header = vector.headers.iter().any(|(name, value)| {
                name.eq_ignore_ascii_case("x-loom-audience") && !value.trim().is_empty()
            });
            // A null row is also checked as a call checks it: on the answer's bytes,
            // through the scan that decides whether to decode them.
            if vector.applied.is_none() {
                let bytes = serde_json::to_vec(&vector.answer).expect("an answer");
                let got = not_applied(&vector.op, &vector.payload, &bytes, audience_header);
                match (&vector.raises, got) {
                    (None, got) => assert!(got.is_none(), "{}: {got:?}", vector.name),
                    (Some(raises), Some(Error::NotApplied { fields, stored, .. })) => {
                        assert_eq!(fields, raises.fields, "{}", vector.name);
                        assert_eq!(stored, raises.stored, "{}", vector.name);
                    }
                    (Some(_), got) => panic!("{}: {got:?}", vector.name),
                }
            }
            let answer = Shown::deserialize(&vector.answer).expect("an answer object");
            let missing: Vec<String> =
                missing_fields(&checked, &vector.payload, &answer, audience_header)
                    .iter()
                    .map(|field| bare(field).to_owned())
                    .collect();
            let Some(raises) = &vector.raises else {
                assert!(missing.is_empty(), "{}: {missing:?}", vector.name);
                continue;
            };
            assert_eq!(missing, raises.fields, "{}", vector.name);
            let error = Error::NotApplied {
                op: vector.op.clone(),
                fields: missing,
                stored: !vector.read_only,
            };
            assert_eq!(!vector.read_only, raises.stored, "{}", vector.name);
            assert_eq!(error.category(), ErrorCategory::Dependency);
            assert_eq!(error.retryable(), !raises.stored, "{}", vector.name);
            if let Some(message) = &raises.message {
                assert_eq!(&error.to_string(), message, "{}", vector.name);
            }
        }
    }

    #[test]
    fn an_operation_without_a_row_or_a_sent_field_is_not_checked() {
        let ignored = br#"{"ignored_args": ["person_email"]}"#;
        assert!(not_applied(
            "memory.get",
            &json(r#"{"person_email": "a"}"#),
            ignored,
            false
        )
        .is_none());
        assert!(not_applied(
            "erasure.list",
            &json(r#"{"org": "acme"}"#),
            b"not json",
            false
        )
        .is_none());
        let Some(Error::NotApplied { fields, stored, .. }) = not_applied(
            "erasure.list",
            &json(r#"{"person_email": "a"}"#),
            ignored,
            false,
        ) else {
            panic!("erasure.list was not refused");
        };
        assert_eq!((fields, stored), (vec!["person_email".to_owned()], false));
    }

    /// A sent field with no proof is told by `ignored_args` alone, so an answer that names
    /// none passes unread, and a sent field with a proof still has the answer read.
    #[test]
    fn an_answer_is_read_when_it_can_show_a_field_not_applied() {
        let payload = json(r#"{"query": "x", "snippet_chars": 80}"#);
        let plain = br#"{"results": []}"#;
        assert!(not_applied("search.query", &payload, plain, false).is_none());
        let named = br#"{"results": [], "ignored_args": ["snippet_chars"]}"#;
        let Some(Error::NotApplied { fields, stored, .. }) =
            not_applied("search.query", &payload, named, false)
        else {
            panic!("an answer that names snippet_chars was not refused");
        };
        assert_eq!((fields, stored), (vec!["snippet_chars".to_owned()], false));
        let Some(Error::NotApplied { fields, .. }) =
            not_applied("search.query", &payload, plain, true)
        else {
            panic!("an audience the answer does not echo was not refused");
        };
        assert_eq!(fields, ["audience"]);
    }

    /// The key counts only with a list for its value, so an answer with
    /// `"ignored_args": null`, as every `live.query` answer has, is not decoded again.
    #[test]
    fn an_ignored_args_key_counts_only_with_a_list() {
        let cases: [(&[u8], bool); 6] = [
            (br#"{"ignored_args":["limit"]}"#, true),
            (b"{\"ignored_args\" :\n\t[\"limit\"]}", true),
            (br#"{"ignored_args":null,"items":[]}"#, false),
            (br#"{"ignored_args": null, "note": "ignored_args"}"#, false),
            (br#"{"rows":[]}"#, false),
            (
                br#"{"ignored_args":null,"items":[{"ignored_args":["x"]}]}"#,
                true,
            ),
        ];
        for (answer, want) in cases {
            assert_eq!(
                names_ignored(answer),
                want,
                "{}",
                String::from_utf8_lossy(answer)
            );
        }
    }

    fn json(text: &str) -> Value {
        serde_json::from_str(text).unwrap()
    }
}
