//! The one place a generated wire type becomes an untyped JSON document.
//!
//! Protocol data is typed everywhere else. The few operations that are
//! inherently about the JSON document (canonical byte form, round-tripping a
//! value constructed in Rust through the generated deserializer) are expressed here, on a newtype, so the rest of
//! the workspace never names `serde_json::Value`.
//! `tests/typed_wire.rs` in `vonk-agent` fails when `Value` appears elsewhere.
use serde::{Serialize, de::DeserializeOwned};
use serde_json::Value;
use std::collections::BTreeMap;

/// A generated wire value rendered as a JSON document.
///
/// Reason: canonical bytes, strict round-trips and rewriting string members by name (prose redaction)
/// are properties of the document form; the document never leaves this type.
pub struct WireDocument(Value);

impl WireDocument {
    pub fn of<T: Serialize>(value: &T) -> Result<Self, serde_json::Error> {
        serde_json::to_value(value).map(Self)
    }

    /// Whether the document is an object whose members are all null.
    pub fn is_object_of_nulls(&self) -> bool {
        self.0
            .as_object()
            .is_some_and(|object| object.values().all(Value::is_null))
    }

    /// Canonical bytes: object members in sorted key order, no whitespace.
    pub fn canonical_bytes(self) -> Result<Vec<u8>, serde_json::Error> {
        serde_json::to_vec(&sort_members(self.0))
    }

    /// Parse through the type's generated deserializer.
    pub fn into_typed<T: DeserializeOwned>(self) -> Result<T, serde_json::Error> {
        serde_json::from_value(self.0)
    }

    /// Replace each string member named one of `names`, at any depth, where
    /// `rewrite` returns a new string; every other member is kept as it is.
    pub fn rewrite_named_strings(
        &mut self,
        names: &[&str],
        rewrite: &impl Fn(&str) -> Option<String>,
    ) {
        fn walk(value: &mut Value, names: &[&str], rewrite: &impl Fn(&str) -> Option<String>) {
            match value {
                Value::Array(items) => {
                    for item in items {
                        walk(item, names, rewrite);
                    }
                }
                Value::Object(members) => {
                    for (name, member) in members.iter_mut() {
                        match member {
                            Value::String(text) if names.contains(&name.as_str()) => {
                                if let Some(rewritten) = rewrite(text) {
                                    *text = rewritten;
                                }
                            }
                            Value::Null
                            | Value::Bool(_)
                            | Value::Number(_)
                            | Value::String(_)
                            | Value::Array(_)
                            | Value::Object(_) => walk(member, names, rewrite),
                        }
                    }
                }
                Value::Null | Value::Bool(_) | Value::Number(_) | Value::String(_) => {}
            }
        }
        walk(&mut self.0, names, rewrite);
    }
}

/// `value` with each string member named one of `names`, at any depth,
/// replaced where `rewrite` returns a new string, read back through the
/// generated deserializer so the result still meets its contract.
pub fn rewrite_named_strings<T: Serialize + DeserializeOwned>(
    value: &T,
    names: &[&str],
    rewrite: impl Fn(&str) -> Option<String>,
) -> Result<T, serde_json::Error> {
    let mut document = WireDocument::of(value)?;
    document.rewrite_named_strings(names, &rewrite);
    document.into_typed()
}

/// `value` without its top-level members that `names` lists and `core` does not
/// have, read back through the generated deserializer; `None` when `value` has
/// none of them.
pub fn without_named_members<T: Serialize + DeserializeOwned>(
    value: &T,
    core: &T,
    names: &[String],
) -> Result<Option<T>, serde_json::Error> {
    let (mut document, core) = (WireDocument::of(value)?, WireDocument::of(core)?);
    let Some(members) = document.0.as_object_mut() else {
        return Ok(None);
    };
    let sent = members.len();
    members.retain(|name, _| core.0.get(name).is_some() || !names.contains(name));
    if members.len() == sent {
        return Ok(None);
    }
    document.into_typed().map(Some)
}

/// Validate a value constructed in Rust: it reads back through its own
/// generated deserializer, which applies every contract bound.
pub fn validate_generated<T: Serialize + DeserializeOwned>(value: &T) -> Result<(), String> {
    revalidate(value)
        .map(|_| ())
        .map_err(|_| "wire value does not meet its contract".to_owned())
}

/// Round-trip a value through its generated deserializer, so a message its own
/// contract refuses never survives as a typed value.
pub fn revalidate<T: Serialize + DeserializeOwned>(value: &T) -> Result<T, serde_json::Error> {
    WireDocument::of(value)?.into_typed()
}

#[expect(
    clippy::wildcard_enum_match_arm,
    reason = "every other error passes through unchanged"
)]
fn sort_members(value: Value) -> Value {
    match value {
        Value::Object(values) => Value::Object(
            values
                .into_iter()
                .map(|(key, value)| (key, sort_members(value)))
                .collect::<BTreeMap<_, _>>()
                .into_iter()
                .collect(),
        ),
        Value::Array(values) => Value::Array(values.into_iter().map(sort_members).collect()),
        other => other,
    }
}
