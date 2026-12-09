//! Wire value bounds, refused while a document is deserialized.
//!
//! A generated field with a contract constraint decodes through the bounded
//! newtypes here (`#[serde(deserialize_with = "decode::<_, Mirror>")]`); each
//! refuses an out-of-contract value with a fixed message that never repeats the
//! value, which may be signed authority material. The generator
//! (`vonk-wire-codegen`) picks the newtypes from the committed schema and fails
//! on any constraint it cannot express, so no Pydantic rule disappears here.
use serde::{
    Deserialize, Deserializer,
    de::{
        DeserializeOwned, Error as _, MapAccess, Visitor,
        value::{MapAccessDeserializer, StringDeserializer},
    },
};
use serde_json::{Value, value::RawValue};
use std::{collections::BTreeMap, marker::PhantomData, net::IpAddr, sync::OnceLock};

/// A bounded decode type and the plain field value it yields.
pub(crate) trait Wire {
    type Value;
    fn into_value(self) -> Self::Value;
}

/// Decode a field through its bounded mirror type.
pub(crate) fn decode<'de, D: Deserializer<'de>, W: Deserialize<'de> + Wire>(
    deserializer: D,
) -> Result<W::Value, D::Error> {
    W::deserialize(deserializer).map(Wire::into_value)
}

/// Decode a model only from a JSON object: serde's derive also reads a struct
/// from an array of its fields in order.
pub(crate) fn object<'de, D: Deserializer<'de>, T: Deserialize<'de>>(
    deserializer: D,
) -> Result<T, D::Error> {
    struct Object<T>(PhantomData<T>);

    impl<'de, T: Deserialize<'de>> Visitor<'de> for Object<T> {
        type Value = T;

        fn expecting(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            formatter.write_str("a JSON object")
        }

        fn visit_map<M: MapAccess<'de>>(self, members: M) -> Result<T, M::Error> {
            T::deserialize(MapAccessDeserializer::new(members))
        }
    }

    deserializer.deserialize_map(Object(PhantomData))
}

/// Decode a contract word only from a JSON string: serde's derive also reads a
/// unit variant from `{"word": null}`.
pub(crate) fn word<'de, D: Deserializer<'de>, T: DeserializeOwned>(
    deserializer: D,
) -> Result<T, D::Error> {
    T::deserialize(StringDeserializer::<D::Error>::new(String::deserialize(
        deserializer,
    )?))
}

/// A field default from the contract. Every default decodes as its own field
/// type; `generated::tests::every_default_decodes` runs each one.
#[expect(
    clippy::expect_used,
    reason = "a contract default that is not a value of its field is a generator bug the unit test catches"
)]
pub(crate) fn default_value<T: DeserializeOwned>(json: &str) -> T {
    serde_json::from_str(json).expect("a contract default decodes as its field type")
}

impl<W: Wire> Wire for Option<W> {
    type Value = Option<W::Value>;
    fn into_value(self) -> Self::Value {
        self.map(Wire::into_value)
    }
}

impl<W: Wire> Wire for Vec<W> {
    type Value = Vec<W::Value>;
    fn into_value(self) -> Self::Value {
        self.into_iter().map(Wire::into_value).collect()
    }
}

impl<W: Wire> Wire for BTreeMap<String, W> {
    type Value = BTreeMap<String, W::Value>;
    fn into_value(self) -> Self::Value {
        self.into_iter()
            .map(|(key, value)| (key, value.into_value()))
            .collect()
    }
}

/// A value whose own deserializer applies its contract (a generated model).
pub(crate) struct Plain<T>(T);

impl<'de, T: Deserialize<'de>> Deserialize<'de> for Plain<T> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        T::deserialize(deserializer).map(Self)
    }
}

impl<T> Wire for Plain<T> {
    type Value = T;
    fn into_value(self) -> T {
        self.0
    }
}

/// An array with a declared item count.
pub(crate) struct Items<W, const MIN: usize, const MAX: usize>(Vec<W>);

impl<'de, W: Deserialize<'de>, const MIN: usize, const MAX: usize> Deserialize<'de>
    for Items<W, MIN, MAX>
{
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let items = Vec::<W>::deserialize(deserializer)?;
        if !(MIN..=MAX).contains(&items.len()) {
            return Err(D::Error::custom("wire array length is outside its bounds"));
        }
        Ok(Self(items))
    }
}

impl<W: Wire, const MIN: usize, const MAX: usize> Wire for Items<W, MIN, MAX> {
    type Value = Vec<W::Value>;
    fn into_value(self) -> Self::Value {
        self.0.into_value()
    }
}

/// A text rule beyond its length: a contract pattern, constant or format.
pub(crate) trait TextRule {
    fn holds(value: &str) -> bool;
}

/// No rule beyond the length bounds.
pub(crate) struct AnyText;

impl TextRule for AnyText {
    fn holds(_: &str) -> bool {
        true
    }
}

/// Text with a declared length in characters (as JSON Schema and Pydantic
/// count) and a rule.
pub(crate) struct Text<R, const MIN: usize, const MAX: usize>(String, PhantomData<R>);

impl<'de, R: TextRule, const MIN: usize, const MAX: usize> Deserialize<'de> for Text<R, MIN, MAX> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let text = String::deserialize(deserializer)?;
        let length = text.chars().count();
        if length < MIN || length > MAX || !R::holds(&text) {
            return Err(D::Error::custom("wire text does not match its contract"));
        }
        Ok(Self(text, PhantomData))
    }
}

impl<R, const MIN: usize, const MAX: usize> Wire for Text<R, MIN, MAX> {
    type Value = String;
    fn into_value(self) -> String {
        self.0
    }
}

/// A contract pattern, translated from the schema's ECMA-262 form into the
/// engine the schema validator used, compiled once.
pub(crate) struct Pattern {
    source: &'static str,
    compiled: OnceLock<Option<fancy_regex::Regex>>,
}

impl Pattern {
    pub(crate) const fn new(source: &'static str) -> Self {
        Self {
            source,
            compiled: OnceLock::new(),
        }
    }

    /// Whether `value` matches; a pattern that cannot compile, or a match that
    /// exceeds the engine's backtracking limit, matches nothing.
    pub(crate) fn matches(&self, value: &str) -> bool {
        self.compiled
            .get_or_init(|| fancy_regex::Regex::new(self.source).ok())
            .as_ref()
            .is_some_and(|regex| regex.is_match(value).unwrap_or(false))
    }
}

/// A bare SHA-256 digest: 64 lowercase hex digits.
pub(crate) struct Sha256Hex;

impl TextRule for Sha256Hex {
    fn holds(value: &str) -> bool {
        crate::valid_sha256(value)
    }
}

/// An OCI digest: `sha256:` and a bare SHA-256 digest.
pub(crate) struct OciDigest;

impl TextRule for OciDigest {
    fn holds(value: &str) -> bool {
        crate::valid_oci_digest(value)
    }
}

/// A Spark node id: `spk_` and 32 lowercase hex digits.
pub(crate) struct NodeId;

impl TextRule for NodeId {
    fn holds(value: &str) -> bool {
        crate::valid_node_id(value)
    }
}

/// A UUID in its hyphenated wire spelling: `LOWERCASE` when the contract has a
/// pattern (a bare `uuid` format also takes uppercase hex, and it is written
/// lowercase); `V4` also requires the random version and the RFC 4122 variant.
pub(crate) struct WireUuid<const LOWERCASE: bool, const V4: bool>(uuid::Uuid);

impl<'de, const LOWERCASE: bool, const V4: bool> Deserialize<'de> for WireUuid<LOWERCASE, V4> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let text = String::deserialize(deserializer)?;
        let bytes = text.as_bytes();
        let spelled = bytes.len() == 36
            && bytes.iter().enumerate().all(|(index, byte)| {
                if matches!(index, 8 | 13 | 18 | 23) {
                    *byte == b'-'
                } else if LOWERCASE {
                    byte.is_ascii_digit() || (b'a'..=b'f').contains(byte)
                } else {
                    byte.is_ascii_hexdigit()
                }
            });
        let versioned = !V4
            || (bytes.get(14) == Some(&b'4')
                && bytes.get(19).is_some_and(|byte| b"89ab".contains(byte)));
        match uuid::Uuid::parse_str(&text) {
            Ok(value) if spelled && versioned => Ok(Self(value)),
            _ => Err(D::Error::custom("wire UUID does not match its contract")),
        }
    }
}

impl<const LOWERCASE: bool, const V4: bool> Wire for WireUuid<LOWERCASE, V4> {
    type Value = uuid::Uuid;
    fn into_value(self) -> uuid::Uuid {
        self.0
    }
}

/// An IP address in its canonical spelling.
pub(crate) struct CanonicalIp(IpAddr);

impl<'de> Deserialize<'de> for CanonicalIp {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let text = String::deserialize(deserializer)?;
        match text.parse::<IpAddr>() {
            Ok(address) if address.to_string() == text => Ok(Self(address)),
            _ => Err(D::Error::custom("wire IP address is not canonical")),
        }
    }
}

impl Wire for CanonicalIp {
    type Value = IpAddr;
    fn into_value(self) -> IpAddr {
        self.0
    }
}

/// An integer type read from an integer token and compared with declared bounds.
pub(crate) trait Bounded: Sized {
    /// Read an integer token: never a fraction, exponent or other kind. `-0`
    /// is zero only for a signed type, as serde reads it.
    fn read<'de, D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error>;
    /// Whether the value lies in `MIN..=MAX`, where `i128::MIN` and
    /// `i128::MAX` stand for "no bound".
    fn within(&self, minimum: i128, maximum: i128) -> bool;
}

macro_rules! bounded_machine_integer {
    ($($type:ty: $read:ident),*) => {$(
        impl Bounded for $type {
            fn read<'de, D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
                integer_token(deserializer)?
                    .$read()
                    .and_then(|value| Self::try_from(value).ok())
                    .ok_or_else(|| D::Error::custom("wire integer is outside its type"))
            }

            fn within(&self, minimum: i128, maximum: i128) -> bool {
                (minimum..=maximum).contains(&i128::from(*self))
            }
        }
    )*};
}
bounded_machine_integer!(u8: as_u64, u16: as_u64, u32: as_u64, u64: as_u64, i64: as_i64);

impl Bounded for crate::integer::Integer {
    fn read<'de, D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        Self::deserialize(deserializer)
    }

    fn within(&self, minimum: i128, maximum: i128) -> bool {
        let text = self.to_string();
        match text.parse::<i128>() {
            Ok(value) => (minimum..=maximum).contains(&value),
            Err(_) if text.starts_with('-') => minimum == i128::MIN,
            Err(_) => maximum == i128::MAX,
        }
    }
}

/// An integer with declared bounds (a constant has equal bounds).
pub(crate) struct Int<T, const MIN: i128, const MAX: i128>(T);

impl<'de, T: Bounded, const MIN: i128, const MAX: i128> Deserialize<'de> for Int<T, MIN, MAX> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let value = T::read(deserializer)?;
        if !value.within(MIN, MAX) {
            return Err(D::Error::custom("wire integer is outside its bounds"));
        }
        Ok(Self(value))
    }
}

impl<T, const MIN: i128, const MAX: i128> Wire for Int<T, MIN, MAX> {
    type Value = T;
    fn into_value(self) -> T {
        self.0
    }
}

/// A finite float with declared integral bounds (`i128::MIN`/`i128::MAX`: no
/// bound); `EXCLUSIVE` makes the lower bound exclusive.
pub(crate) struct Float<const MIN: i128, const MAX: i128, const EXCLUSIVE: bool>(f64);

impl<'de, const MIN: i128, const MAX: i128, const EXCLUSIVE: bool> Deserialize<'de>
    for Float<MIN, MAX, EXCLUSIVE>
{
    #[expect(
        clippy::cast_precision_loss,
        reason = "contract float bounds are small integers, exact in f64"
    )]
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let value = f64::deserialize(deserializer)?;
        let above = MIN == i128::MIN
            || if EXCLUSIVE {
                value > MIN as f64
            } else {
                value >= MIN as f64
            };
        let below = MAX == i128::MAX || value <= MAX as f64;
        if !value.is_finite() || !above || !below {
            return Err(D::Error::custom("wire number is outside its bounds"));
        }
        Ok(Self(value))
    }
}

impl<const MIN: i128, const MAX: i128, const EXCLUSIVE: bool> Wire for Float<MIN, MAX, EXCLUSIVE> {
    type Value = f64;
    fn into_value(self) -> f64 {
        self.0
    }
}

/// A boolean contract constant.
pub(crate) struct Flag<const VALUE: bool>;

impl<'de, const VALUE: bool> Deserialize<'de> for Flag<VALUE> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        if bool::deserialize(deserializer)? != VALUE {
            return Err(D::Error::custom("wire flag does not match its contract"));
        }
        Ok(Self)
    }
}

impl<const VALUE: bool> Wire for Flag<VALUE> {
    type Value = bool;
    fn into_value(self) -> bool {
        VALUE
    }
}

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
fn integer_token<'de, D: Deserializer<'de>>(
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

#[cfg(test)]
mod tests;
