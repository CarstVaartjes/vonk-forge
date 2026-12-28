//! The one sanitizer every failure log passes through, in the helper and in
//! the agent: redaction of whole lines first, then a bounded head and tail
//! with the omitted middle marked by [`omission_marker`].
//!
//! The head keeps the start of the log (the settings the process ran with);
//! the tail keeps how it ended.  Redaction runs on
//! whole lines before any cut, so a cut can never separate a credential from
//! the name that marks it.

use super::{FailureLogTail, LOG_TAIL_BYTES, is_omission_marker, omission_marker};

/// Bytes of the head kept ahead of the omission marker; the tail takes the rest.
pub const HEAD_BYTES: usize = LOG_TAIL_BYTES / 4;
/// Bytes reserved for the omission marker line.
const MARKER_BYTES: usize = 48;
/// What a bounded process-output ring writes ahead of an arbitrary suffix of
/// its stream (`process::DIAGNOSTIC_TRUNCATED` in the agent).
const TRUNCATED_LOG_MARKER: &str = "[earlier diagnostic output truncated]";

/// Credential names whose *value* makes a line sensitive.
///
/// The names are matched as whole words followed by an assignment, because the
/// words themselves appear in the configuration an operator has to read: a bare
/// `token` alternative replaced every line mentioning `num_speculative_tokens`
/// with `[redacted diagnostic line]`, which is exactly the launch configuration
/// a failed workload is diagnosed from.
const CREDENTIAL_NAMES: [&str; 15] = [
    "password",
    "passwd",
    "secret",
    "secret_key",
    "secret-key",
    "token",
    "authorization",
    "cookie",
    "credential",
    "credentials",
    "api_key",
    "api-key",
    "private_key",
    "private-key",
    "private key",
];

/// A name is bounded by non-alphanumeric characters, so `HF_TOKEN=...` and
/// `API_TOKEN=...` are credentials while `num_speculative_tokens` and
/// `tokenizer_config.json` are configuration: only an adjacent *letter or
/// digit* glues a name into a longer word.
fn is_word_byte(byte: u8) -> bool {
    byte.is_ascii_alphanumeric()
}

/// `text` after its opening or closing quote, which JSON inside a string escapes.
fn after_quote(text: &str) -> Option<&str> {
    text.trim_start_matches('\\').strip_prefix(['\'', '"'])
}

/// True when the rest of a quoted value is only punctuation, not a secret.
fn ends_value(rest: &str) -> bool {
    let rest = rest.trim_start();
    rest.is_empty() || rest.starts_with([',', ';', '}', ']', ')'])
}

/// True when `value` carries an actual value rather than `None`, `null` or an
/// empty quoted/container literal used as configuration.
fn has_value(value: &str) -> bool {
    let value = value.trim_start();
    if value.is_empty() {
        return false;
    }
    if let Some(rest) = value
        .strip_prefix("none")
        .or_else(|| value.strip_prefix("null"))
        && ends_value(rest)
    {
        return false;
    }
    if let Some(rest) = after_quote(value)
        .and_then(|inner| inner.trim_start_matches('\\').strip_prefix(['\'', '"']))
        && ends_value(rest)
    {
        return false;
    }
    for empty in ["[]", "{}", "()"] {
        if let Some(rest) = value.strip_prefix(empty)
            && ends_value(rest)
        {
            return false;
        }
    }
    true
}

/// True when `rest` begins with a separator that carries a value. A quoted
/// name (`'hf_token': 'value'`, a dict or JSON dump) also counts with an
/// unquoted value, and a quoted tuple or flag pair (`('token', 'value')`)
/// separates name and value with a comma. Unquoted names require `:` or `=`
/// so diagnostic prose like `missing token, please login` is preserved.
fn carries_value(rest: &str) -> bool {
    let value = if let Some(after) = after_quote(rest) {
        after.trim_start().strip_prefix([':', '=', ','])
    } else {
        rest.trim_start().strip_prefix([':', '='])
    };
    let Some(value) = value else {
        return false;
    };
    has_value(value)
}

/// True when the line carries a credential value rather than the topic's name.
#[expect(
    clippy::string_slice,
    reason = "the index comes from a search or prefix check on this same string, so it sits on a character boundary"
)]
pub fn names_credential_value(line: &str) -> bool {
    let lower = line.to_lowercase();
    if lower.contains("-----begin") || lower.contains("-----end") {
        return true;
    }
    // An authentication scheme always carries its value inline.
    if lower
        .split_whitespace()
        .collect::<Vec<_>>()
        .windows(2)
        .any(|pair| matches!(pair[0].trim_end_matches(':'), "bearer" | "basic"))
    {
        return true;
    }
    let bytes = lower.as_bytes();
    CREDENTIAL_NAMES.iter().any(|name| {
        let mut from = 0;
        while let Some(index) = lower[from..].find(name) {
            let start = from + index;
            let end = start + name.len();
            let whole_word = (start == 0 || !is_word_byte(bytes[start - 1]))
                && (end == lower.len() || !is_word_byte(bytes[end]));
            if whole_word && carries_value(&lower[end..]) {
                return true;
            }
            from = end;
        }
        false
    })
}

/// Redact `text` line by line: a line naming a credential value is replaced
/// whole, URLs lose their credentials, query and fragment, and opaque values
/// are replaced.  Control characters other than newline and tab are dropped.
#[expect(
    clippy::string_slice,
    reason = "the index comes from a search or prefix check on this same string, so it sits on a character boundary"
)]
pub fn sanitize_text(text: &str) -> String {
    let text: String = text
        .chars()
        .filter(|character| {
            (!character.is_control() || matches!(character, '\n' | '\t'))
                && !matches!(*character as u32, 0x200b..=0x200f | 0x202a..=0x202e | 0x2060..=0x206f)
        })
        .collect();
    text.lines()
        .map(|line| {
            if names_credential_value(line) {
                return "[redacted diagnostic line]".to_owned();
            }
            // Whitespace is kept as written: a traceback's indentation is
            // its structure.  Every piece ends in at most one whitespace
            // character, which follows the word it is split from.
            line.split_inclusive(char::is_whitespace)
                .map(|piece| {
                    let word = piece.trim_end_matches(char::is_whitespace);
                    redact_word(word) + &piece[word.len()..]
                })
                .collect()
        })
        .collect::<Vec<_>>()
        .join("\n")
}

fn redact_word(word: &str) -> String {
    if let Ok(mut url) = url::Url::parse(word)
        && matches!(url.scheme(), "http" | "https")
    {
        #[expect(
            clippy::let_underscore_must_use,
            reason = "clearing credentials from a URL that cannot carry them reports nothing to act on"
        )]
        let _ = url.set_username("");
        #[expect(
            clippy::let_underscore_must_use,
            reason = "clearing credentials from a URL that cannot carry them reports nothing to act on"
        )]
        let _ = url.set_password(None);
        url.set_query(None);
        url.set_fragment(None);
        return url.to_string();
    }
    redact_opaque_runs(word)
}

/// An opaque value is a 40+ character run of base64-ish characters within a
/// word, bounded by anything else (a quote, comma, colon, bracket): a quote or
/// comma around a value never hides it. A run that touches a `.` is part of a
/// dotted name (a path, a module, a host) and is kept whole.
fn redact_opaque_runs(word: &str) -> String {
    let charset = |c: char| c.is_ascii_alphanumeric() || "+/=_-".contains(c);
    let mut out = String::with_capacity(word.len());
    let mut segment = String::new();
    let flush = |segment: &mut String, out: &mut String| {
        if segment.len() >= 40 && segment.chars().all(charset) {
            out.push_str(&redact_opaque(segment));
        } else {
            out.push_str(segment);
        }
        segment.clear();
    };
    for c in word.chars() {
        if charset(c) || c == '.' {
            segment.push(c);
        } else {
            flush(&mut segment, &mut out);
            out.push(c);
        }
    }
    flush(&mut segment, &mut out);
    out
}

/// One opaque value. It is kept only as a `name=value` field whose value is a
/// refusal code of the contract (its own enum decides):
/// `error_code=helper_request_plan_binding_invalid`. Anything else, name
/// included, is redacted whole: a UUID or a short value behind a name may be a
/// credential, and so may the name.
fn redact_opaque(token: &str) -> String {
    match token.split_once('=') {
        Some((name, value))
            if is_field_name(name)
                && value
                    .parse::<crate::generated::SecurityRefusalReason>()
                    .is_ok() =>
        {
            token.to_owned()
        }
        _ => "[redacted opaque value]".to_owned(),
    }
}

/// A diagnostic field name (`error_code`): a short identifier.
fn is_field_name(name: &str) -> bool {
    let mut characters = name.chars();
    name.len() <= 32
        && characters
            .next()
            .is_some_and(|first| first.is_ascii_alphabetic() || first == '_')
        && characters.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

/// One process stream as failure evidence: redacted, then bounded to
/// [`LOG_TAIL_BYTES`] as a head and a tail with the omitted middle marked.
///
/// A bare carriage return separates progress lines as a newline does.  A stream
/// that a bounded ring announced as a suffix ([`TRUNCATED_LOG_MARKER`]) starts
/// mid-line: that partial line may hold a credential whose name was cut off,
/// so it is discarded, and the counts of what was dropped are unknown.
pub fn sanitize_stream(bytes: &[u8]) -> FailureLogTail {
    // A line is judged whole before its bare carriage returns split it:
    // `API_KEY=\rhunter2` names a credential that neither part names alone.
    let decoded = String::from_utf8_lossy(bytes)
        .replace("\r\n", "\n")
        .split('\n')
        .map(|line| {
            if line.contains('\r') && names_credential_value(&line.replace('\r', "")) {
                "[redacted diagnostic line]"
            } else {
                line
            }
        })
        .collect::<Vec<_>>()
        .join("\n")
        .replace('\r', "\n");
    let (text, announced) = match decoded.strip_prefix(TRUNCATED_LOG_MARKER) {
        Some(rest) => (
            rest.strip_prefix('\n')
                .and_then(|rest| rest.split_once('\n'))
                .map_or("", |(_, complete)| complete),
            true,
        ),
        None => (decoded.as_str(), false),
    };
    let safe = sanitize_text(text);
    let total_lines = safe.lines().count();
    let (kept, dropped) = head_and_tail(safe, LOG_TAIL_BYTES);
    let retained_lines = kept
        .lines()
        .filter(|line| !is_omission_marker(line))
        .count();
    FailureLogTail {
        truncated: announced || dropped > 0,
        dropped_bytes: (!announced).then_some(dropped as u64),
        dropped_lines: (!announced).then_some(total_lines.saturating_sub(retained_lines) as u64),
        text: kept,
    }
}

/// `text` within `limit` bytes: whole as it is when it fits, otherwise its
/// first whole lines within [`HEAD_BYTES`], the omission marker, and its end,
/// with the bytes omitted.
#[expect(
    clippy::string_slice,
    reason = "the index comes from a search or prefix check on this same string, so it sits on a character boundary"
)]
fn head_and_tail(text: String, limit: usize) -> (String, usize) {
    if text.len() <= limit {
        return (text, 0);
    }
    let head = text[..text.floor_char_boundary(HEAD_BYTES.min(limit / 4))]
        .rfind('\n')
        .map_or("", |end| &text[..=end]);
    let (tail, _) = clamp_tail(
        text[head.len()..].to_owned(),
        limit - head.len() - MARKER_BYTES,
    );
    let dropped = text.len() - head.len() - tail.len();
    (
        format!("{head}{}\n{tail}", omission_marker(dropped as u64)),
        dropped,
    )
}

/// Keep the end of `text` within `limit` bytes, preferring a line boundary, and
/// report how many bytes that dropped.
///
/// The bound is applied from the front because the end is what happened last.
/// Cutting the end instead would keep stale lines and discard the failure.
#[expect(
    clippy::string_slice,
    reason = "the index comes from a search or prefix check on this same string, so it sits on a character boundary"
)]
pub fn clamp_tail(text: String, limit: usize) -> (String, usize) {
    if text.len() <= limit {
        return (text, 0);
    }
    let mut cut = text.len() - limit;
    while cut < text.len() && !text.is_char_boundary(cut) {
        cut += 1;
    }
    if let Some(index) = text[cut..].find('\n')
        && cut + index + 1 < text.len()
    {
        cut += index + 1;
    }
    (text[cut..].to_owned(), cut)
}

/// Keep the front of `text` within `limit` bytes, ending on a line boundary
/// when one fits.
#[expect(
    clippy::string_slice,
    reason = "the index comes from a search or prefix check on this same string, so it sits on a character boundary"
)]
fn keep_front(text: &str, limit: usize) -> &str {
    if text.len() <= limit {
        return text;
    }
    let cut = text.floor_char_boundary(limit);
    match text[..cut].rfind('\n') {
        Some(index) => &text[..=index],
        None => &text[..cut],
    }
}

/// Bound a retained text without losing its shape: the lines it kept ahead of
/// its omission marker, the marker, and its end.  Text with no marker is one
/// tail and keeps its end.  The Controller's `_keep_retained` bounds the same
/// text the same way (`agent_protocol/fixtures/log-tail-omission-v1.json`).
#[expect(
    clippy::string_slice,
    reason = "the index comes from a search or prefix check on this same string, so it sits on a character boundary"
)]
pub fn clamp_retained(text: String, limit: usize) -> (String, usize) {
    if text.len() <= limit {
        return (text, 0);
    }
    let mut start = 0;
    let marker = text.split_inclusive('\n').find_map(|line| {
        let range = start..start + line.len();
        start = range.end;
        is_omission_marker(line.trim_end_matches('\n')).then_some(range)
    });
    let Some(marker) = marker else {
        return clamp_tail(text, limit);
    };
    let (causes, tail) = (&text[..marker.start], &text[marker.end..]);
    let budget = limit.saturating_sub(marker.len());
    // The head takes at most half of the bound; the tail takes whatever it
    // leaves.
    let causes = keep_front(causes, (budget / 2).max(budget.saturating_sub(tail.len())));
    let (tail, _) = clamp_tail(tail.to_owned(), budget - causes.len());
    let kept = format!("{causes}{}{tail}", &text[marker]);
    let dropped = text.len() - kept.len();
    (kept, dropped)
}

/// Apply the redaction to a tail another party already bounded (the helper's,
/// or an older helper's window), without re-selecting it: it is only shrunk to
/// the bound, keeping both sides of its omission marker, and the bytes that
/// cost are added to its drop count.
pub fn sanitize_tail(tail: &FailureLogTail) -> FailureLogTail {
    let safe = sanitize_text(&tail.text);
    let (safe, dropped) = clamp_retained(safe, LOG_TAIL_BYTES);
    FailureLogTail {
        text: safe,
        truncated: tail.truncated || dropped > 0,
        dropped_bytes: tail
            .dropped_bytes
            .and_then(|known| known.checked_add(dropped as u64)),
        dropped_lines: tail.dropped_lines,
    }
}

#[cfg(test)]
mod tests;
