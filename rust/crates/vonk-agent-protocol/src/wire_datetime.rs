//! Native Pydantic datetime representation, separate from formatted strings.
use chrono::{DateTime, FixedOffset, SecondsFormat, Timelike};
use serde::{Deserialize, Deserializer, Serializer, ser::Error as _};

fn normalize(value: DateTime<FixedOffset>) -> Result<DateTime<FixedOffset>, &'static str> {
    // Python datetime has microsecond precision and does not represent leap seconds.
    if value.nanosecond() >= 1_000_000_000 {
        return Err("native wire datetime cannot contain a leap second");
    }
    value
        .with_nanosecond(value.nanosecond() / 1_000 * 1_000)
        .ok_or("native wire datetime precision is invalid")
}

pub(crate) fn serialize<S: Serializer>(
    value: &DateTime<FixedOffset>,
    serializer: S,
) -> Result<S::Ok, S::Error> {
    let value = normalize(*value).map_err(S::Error::custom)?;
    let precision = if value.timestamp_subsec_micros() == 0 {
        SecondsFormat::Secs
    } else {
        SecondsFormat::Micros
    };
    serializer.serialize_str(&value.to_rfc3339_opts(precision, true))
}

/// Parse the one wire spelling (`is_rfc3339`) as chrono reads it.
fn parse<E: serde::de::Error>(text: &str) -> Result<DateTime<FixedOffset>, E> {
    if !is_rfc3339(text) {
        return Err(E::custom("wire datetime is not an RFC 3339 date-time"));
    }
    normalize(text.parse().map_err(E::custom)?).map_err(E::custom)
}

pub(crate) fn deserialize<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<DateTime<FixedOffset>, D::Error> {
    parse(&String::deserialize(deserializer)?)
}

// Emitted by vonk-wire-codegen only while the wire carries an optional datetime.
#[expect(
    clippy::ref_option,
    reason = "mirrors the wire field type that serde hands over by reference"
)]
pub(crate) fn serialize_optional<S: Serializer>(
    value: &Option<DateTime<FixedOffset>>,
    serializer: S,
) -> Result<S::Ok, S::Error> {
    match value {
        Some(value) => serialize(value, serializer),
        None => serializer.serialize_none(),
    }
}

pub(crate) fn deserialize_optional<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<DateTime<FixedOffset>>, D::Error> {
    Option::<String>::deserialize(deserializer)?
        .as_deref()
        .map(parse)
        .transpose()
}

/// An RFC 3339 `date-time` as the JSON Schema `format` checks it: a full date,
/// `T` or `t`, a time with an optional fraction, then `Z`, `z` or `±HH:MM`; a
/// leap second only at 23:59 UTC.
pub(crate) fn is_rfc3339(value: &str) -> bool {
    let bytes = value.as_bytes();
    bytes
        .iter()
        .position(|byte| matches!(byte, b'T' | b't'))
        .is_some_and(|split| valid_date(&bytes[..split]) && valid_time(&bytes[split + 1..]))
}

fn digits(text: &[u8]) -> Option<i32> {
    text.iter().try_fold(0, |value, byte| {
        byte.is_ascii_digit()
            .then(|| value * 10 + i32::from(byte - b'0'))
    })
}

fn valid_date(date: &[u8]) -> bool {
    let [y0, y1, y2, y3, b'-', m0, m1, b'-', d0, d1] = *date else {
        return false;
    };
    let (Some(year), Some(month), Some(day)) = (
        digits(&[y0, y1, y2, y3]),
        digits(&[m0, m1]),
        digits(&[d0, d1]),
    ) else {
        return false;
    };
    let leap = (year % 4 == 0 && year % 100 != 0) || year % 400 == 0;
    let days = match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 if leap => 29,
        2 => 28,
        _ => return false,
    };
    (1..=days).contains(&day)
}

fn valid_time(time: &[u8]) -> bool {
    let [h0, h1, b':', n0, n1, b':', s0, s1, ref rest @ ..] = *time else {
        return false;
    };
    let (Some(hour), Some(minute), Some(second)) =
        (digits(&[h0, h1]), digits(&[n0, n1]), digits(&[s0, s1]))
    else {
        return false;
    };
    if hour > 23 || minute > 59 || second > 60 {
        return false;
    }
    let mut rest = rest;
    if let [b'.', fraction @ ..] = rest {
        let length = fraction
            .iter()
            .take_while(|byte| byte.is_ascii_digit())
            .count();
        if length == 0 {
            return false;
        }
        rest = &fraction[length..];
    }
    let (sign, offset) = match rest {
        [b'Z' | b'z'] => return second != 60 || (hour == 23 && minute == 59),
        [b'+', offset @ ..] => (-1, offset),
        [b'-', offset @ ..] => (1, offset),
        _ => return false,
    };
    let [a0, a1, b':', b0, b1] = *offset else {
        return false;
    };
    let (Some(offset_hour), Some(offset_minute)) = (digits(&[a0, a1]), digits(&[b0, b1])) else {
        return false;
    };
    if offset_hour > 23 || offset_minute > 59 {
        return false;
    }
    // A leap second is valid only at 23:59 UTC.
    second != 60
        || (hour * 60 + minute + sign * (offset_hour * 60 + offset_minute)).rem_euclid(24 * 60)
            == 23 * 60 + 59
}
