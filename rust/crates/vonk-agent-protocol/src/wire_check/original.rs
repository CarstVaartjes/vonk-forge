//! The original-kind reader: a buffered document keeps each JSON kind and the
//! exact number lexeme, for untagged unions and integer tokens.
use serde::{
    Deserialize, Deserializer,
    de::{Error as _, MapAccess, Visitor},
};
use serde_json::{Value, value::RawValue};

/// Preserve original JSON kinds for a buffered union member. Serde's
/// arbitrary-precision `Value` visitor recognizes a private number-object
/// marker; a real input object must remain an object rather than acquire
/// numeric authority. `RawValue` also works for `from_value` deserializers.
pub(crate) fn original_value<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Value, D::Error> {
    let raw = Box::<RawValue>::deserialize(deserializer)?;
    original(&raw, 0).map_err(D::Error::custom)
}

pub(crate) fn deserialize_integer_number<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<serde_json::Number, D::Error> {
    // serde_json (1.0.154) keeps the sign of a "-0" lexeme; the canonical
    // integer zero has no sign.
    integer_token(deserializer).map(|number| {
        if number.to_string() == "-0" {
            0_u64.into()
        } else {
            number
        }
    })
}

/// The exact integer token: never a fraction, an exponent or another kind.
pub(super) fn integer_token<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<serde_json::Number, D::Error> {
    match original_value(deserializer)? {
        Value::Number(number) if !number.to_string().contains(['.', 'e', 'E']) => Ok(number),
        Value::Null
        | Value::Bool(_)
        | Value::Number(_)
        | Value::String(_)
        | Value::Array(_)
        | Value::Object(_) => Err(D::Error::custom("expected an integer token")),
    }
}

fn original(raw: &RawValue, depth: usize) -> Result<Value, String> {
    // Retain serde_json's nesting resource limit independently of
    // mathematical integer width. Each raw subtree still uses its JSON parser.
    if depth >= 128 {
        return Err("JSON recursion limit exceeded".to_owned());
    }
    match raw.get().trim_start().as_bytes().first() {
        Some(b'{') => {
            let mut deserializer = serde_json::Deserializer::from_str(raw.get());
            Deserializer::deserialize_map(&mut deserializer, OriginalObject { depth })
                .map_err(|error| error.to_string())
        }
        Some(b'[') => {
            let members: Vec<Box<RawValue>> =
                serde_json::from_str(raw.get()).map_err(|error| error.to_string())?;
            members
                .iter()
                .map(|member| original(member, depth + 1))
                .collect::<Result<Vec<_>, _>>()
                .map(Into::into)
        }
        // Only actual scalar tokens reach this visitor. Arbitrary-precision
        // numeric lexemes remain exact; an input map cannot imitate its marker.
        _ => serde_json::from_str(raw.get()).map_err(|error| error.to_string()),
    }
}

struct OriginalObject {
    depth: usize,
}

impl<'de> Visitor<'de> for OriginalObject {
    type Value = Value;

    fn expecting(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str("a JSON object")
    }

    fn visit_map<M: MapAccess<'de>>(self, mut members: M) -> Result<Value, M::Error> {
        let mut object = serde_json::Map::new();
        while let Some((key, raw)) = members.next_entry::<String, Box<RawValue>>()? {
            let value = original(&raw, self.depth + 1).map_err(M::Error::custom)?;
            object.insert(key, value);
        }
        Ok(object.into())
    }
}
