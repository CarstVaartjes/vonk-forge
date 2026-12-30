//! Bounded, sanitized observations captured locally after an operation fails.
//! Fixed local systemd query only; no network, environment dumps or directory scans.

use crate::outcome::{Failure, RefusalBound};
use vonk_agent_protocol::generated::AgentOperation;

mod host;
#[cfg(test)]
use host::bounded_command;
pub use host::collect;

pub use vonk_agent_protocol::failure_evidence::{
    EXIT_CAUSE_FIELD, EXIT_SUMMARY_EXCEPTION_FIELD, ExitAccount, ExitCause, FailureCategory,
    FailureDiagnostics, FailureLogTail, FailureProperty,
};

pub use vonk_agent_protocol::failure_evidence::sanitize::{
    sanitize_stream, sanitize_tail, sanitize_text,
};
pub use vonk_agent_protocol::generated::HostHelperProcessLogs as FailureProcessLogs;

/// The typed facts of a process-exit summary (`exit_code=1 exit_cause=...`):
/// fixed keys with token values, never the workload's exception after them,
/// which may itself read `exit_code=...`.
pub fn exit_facts(text: &str) -> impl Iterator<Item = (&str, &str)> {
    text.split(EXIT_SUMMARY_EXCEPTION_FIELD)
        .next()
        .unwrap_or_default()
        .split_whitespace()
        .filter_map(|token| token.split_once('='))
        .filter(|(key, value)| {
            use vonk_agent_protocol::host_memory_guard_policy::{
                PRESSURE_PROPERTY, RECENT_PROPERTY,
            };
            (matches!(
                *key,
                "exit_code"
                    | EXIT_CAUSE_FIELD
                    | vonk_agent_protocol::failure_evidence::OOM_KILLED_FIELD
                    | "reason"
                    | "trigger"
                    | "mem_available_bytes"
                    | "memory_full_avg10"
                    | "sustained_ms"
                    | "observed_at"
            ) || *key == PRESSURE_PROPERTY
                || *key == RECENT_PROPERTY)
                && value.chars().all(|c| {
                    c.is_ascii_alphanumeric()
                        || c == '_'
                        || c == '-'
                        || c == '.'
                        || c == ':'
                        || c == '+'
                })
        })
}

/// Sanitize a helper's process-exit summary.  The uncaught exception it ends
/// with is the workload's own text and is redacted as a line of its own: a
/// credential in that text then costs the exception, never the exit facts in
/// front of it.
pub fn sanitize_exit_summary(text: &str) -> String {
    match text.split_once(EXIT_SUMMARY_EXCEPTION_FIELD) {
        Some((facts, exception)) => format!(
            "{}{EXIT_SUMMARY_EXCEPTION_FIELD}{}",
            sanitize_text(facts),
            sanitize_text(exception)
        ),
        None => sanitize_text(text),
    }
}

/// How Podman names the step a failed build ended at, as the closing line of its
/// stderr: `Error: building at STEP "<the whole RUN command>": <cause>`.
const PODMAN_STEP_ECHO: &str = "building at STEP ";
/// How Podman closes the echo of a failed RUN step; a heredoc's script may
/// itself contain `": `, so a RUN step ends here, not at the first `": `.
const PODMAN_RUN_CLOSE: &[u8] = b"\": while running runtime:";
/// The bytes of the echoed command kept on that line, so the `build_step`
/// property read from it holds at most about 164 bytes (with the ellipsis).
const ECHOED_STEP_BYTES: usize = 160;

/// Where the echoed step that starts `rest` ends: at a RUN step's close, or for
/// a step without one (COPY, ADD) at the first `": `. Every reader of the
/// echo (the compaction, `exit_properties`) ends the step by this rule.
fn echoed_step_end(rest: &[u8]) -> Option<usize> {
    let find = |needle: &[u8]| {
        rest.windows(needle.len())
            .position(|window| window == needle)
    };
    find(PODMAN_RUN_CLOSE).or_else(|| find(b"\": "))
}

/// The retained tail of a Podman build's stderr, taken after the command
/// Podman echoes on its closing `building at STEP "…": <cause>` line is bounded.
///
/// Podman repeats the whole step there, and a long RUN fills the retained tail
/// by itself: the step's own error lines printed above it were dropped and the
/// evidence was the echoed command. The bytes cut from the echo count as
/// dropped, so the tail's bounds stay truthful.
pub fn podman_stderr_tail(stream: &[u8]) -> FailureLogTail {
    let (compacted, cut) = compact_echoed_step(stream);
    let mut tail = sanitize_stream(&compacted);
    if cut > 0 {
        tail.truncated = true;
        tail.dropped_bytes = tail
            .dropped_bytes
            .map(|known| known.saturating_add(cut as u64));
    }
    tail
}

/// The stream with the echoed step's command bounded, and the bytes it cut.
///
/// The command ends by [`echoed_step_end`], the rule `exit_properties` reads
/// the step by: what follows is Podman's cause (a COPY names the missing source
/// there), and it is kept whole. The cut falls on a
/// word boundary so a redactable value is never split into an unredactable
/// remainder; a heredoc's line breaks become spaces so the step stays one line.
fn compact_echoed_step(stream: &[u8]) -> (std::borrow::Cow<'_, [u8]>, usize) {
    use std::borrow::Cow;
    let marker = format!("{PODMAN_STEP_ECHO}\"");
    let Some(start) = find_last(stream, marker.as_bytes()) else {
        return (Cow::Borrowed(stream), 0);
    };
    let command_start = start + marker.len();
    let Some(close) = echoed_step_end(&stream[command_start..]) else {
        return (Cow::Borrowed(stream), 0);
    };
    if close <= ECHOED_STEP_BYTES {
        return (Cow::Borrowed(stream), 0);
    }
    let command = &stream[command_start..command_start + close];
    let kept = command[..=ECHOED_STEP_BYTES]
        .iter()
        .rposition(u8::is_ascii_whitespace)
        .map_or(&command[..0], |cut| &command[..cut]);
    let ellipsis = " …".as_bytes();
    let mut compacted = Vec::with_capacity(stream.len() - close + kept.len() + ellipsis.len());
    compacted.extend_from_slice(&stream[..command_start]);
    compacted.extend(kept.iter().map(|&byte| match byte {
        b'\n' | b'\r' => b' ',
        byte => byte,
    }));
    compacted.extend_from_slice(ellipsis);
    compacted.extend_from_slice(&stream[command_start + close..]);
    (Cow::Owned(compacted), close - kept.len())
}

fn find_last(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .rposition(|window| window == needle)
}

/// The evidence a failed action reports: the rejected container's own output
/// when the helper read it, and otherwise the rejection's bounded detail.
///
/// A single detail string is the last resort, not the shape of the evidence:
/// merging a container's two streams into one tail is what discarded the
/// engine's own explanation of why a workload exited.
pub fn diagnostic_logs(
    process_logs: Option<&FailureProcessLogs>,
    diagnostic: Option<&str>,
) -> Option<FailureProcessLogs> {
    if let Some(logs) = process_logs {
        return Some(logs.clone());
    }
    diagnostic.map(detail_logs)
}

/// A single bounded detail string as the evidence of a failure that captured no
/// process output: the detail is the stderr tail, stdout is empty.
pub fn detail_logs(detail: &str) -> FailureProcessLogs {
    FailureProcessLogs {
        exit_code: None,
        stdout: sanitize_stream(&[]),
        stderr: sanitize_stream(detail.as_bytes()),
    }
}

pub fn category(code: &str) -> FailureCategory {
    let code = code.to_lowercase();
    for (markers, category) in [
        (
            &[
                "permission",
                "denied",
                "namespace",
                "sandbox",
                "policy",
                "mapping",
                "proc-mount",
            ][..],
            FailureCategory::PlatformPolicy,
        ),
        (
            &["space", "storage", "capacity", "memory-limit"][..],
            FailureCategory::Capacity,
        ),
        (
            &["digest", "integrity", "verification", "checksum"][..],
            FailureCategory::Digest,
        ),
        (&["timeout", "deadline"][..], FailureCategory::Timeout),
        (
            &[
                "network",
                "connection",
                "download",
                "upstream",
                "rate_limit",
            ][..],
            FailureCategory::Network,
        ),
    ] {
        if markers.iter().any(|marker| code.contains(marker)) {
            return category;
        }
    }
    FailureCategory::Runtime
}

/// The diagnostics of a stopped run whose inspection answered with the host
/// memory guard's receipt (its sanitized summary), or `None` for any other.
pub fn host_memory_receipt(summary: &str) -> Option<FailureDiagnostics> {
    (ExitCause::of_summary(summary) == Some(ExitCause::HostMemoryExhausted)).then(|| {
        from_failure(
            &AgentOperation::RecipeStart,
            &Failure::new(
                vonk_agent_protocol::generated::FailureCode::WorkloadHostMemoryExhausted.as_str(),
            )
            .diagnostic(summary)
            .exit_summary(Some(summary))
            .exit_account(Some(ExitAccount {
                cause: ExitCause::HostMemoryExhausted,
                code: None,
                signal: None,
            })),
        )
    })
}

pub fn from_failure(operation: &AgentOperation, failure: &Failure) -> FailureDiagnostics {
    let phase = failure
        .stage
        .map_or_else(|| operation.to_string(), |stage| stage.to_string());
    let code = [
        failure.code.map(|code| code.to_string()),
        failure.diagnostic.clone(),
        failure.helper_error_code.map(|code| code.to_string()),
    ]
    .into_iter()
    .flatten()
    .collect::<Vec<_>>()
    .join(" ");
    let mut value = collect(&phase, &code, &[], &[]);
    value.exit_account.clone_from(&failure.exit_account);
    value
        .model_store_layout
        .clone_from(&failure.model_store_layout);
    value.page_cache.clone_from(&failure.page_cache);
    value.readiness_refused_status = failure.readiness_refused_status.map(u32::from);
    if let Some(logs) = &failure.process_logs {
        value.process_exit_code = logs.exit_code;
        value.stdout = logs.stdout.clone();
        value.stderr = logs.stderr.clone();
    }
    if let Some(property) = failure.refusal_bound.as_ref().and_then(refusal_property) {
        value.preflight.push(property);
    }
    for property in exit_properties(failure) {
        if value.preflight.len() < vonk_agent_protocol::failure_evidence::MAX_PREFLIGHT_PROPERTIES {
            value.preflight.push(property);
        }
    }
    let exit_cause = failure
        .exit_account
        .as_ref()
        .map(|account| account.cause)
        .or_else(|| {
            failure
                .diagnostic
                .as_deref()
                .and_then(ExitCause::of_summary)
        });
    if matches!(
        exit_cause,
        Some(ExitCause::OomKilled | ExitCause::HostMemoryExhausted)
    ) {
        value.category = FailureCategory::Capacity;
    }
    value
}

/// The stable facts of how a process ended, as discrete properties: the exit
/// code and cause the helper reported for a container, and the failing step and
/// exit status of an image build (read from the build's own retained output).
/// Names and values are fixed tokens or bounded integers, never free text.
#[expect(
    clippy::string_slice,
    reason = "the index comes from a search or prefix check on this same string, so it sits on a character boundary"
)]
fn exit_properties(failure: &Failure) -> Vec<FailureProperty> {
    let mut found = Vec::new();
    let mut push = |name: &str, value: String| {
        found.push(FailureProperty {
            name: name.into(),
            value: value.chars().take(256).collect(),
        });
    };
    // The helper's whole exit summary when the failure kept one: the wire
    // diagnostic is a bounded copy that can cut its facts.
    if let Some(text) = failure
        .exit_summary
        .as_deref()
        .or(failure.diagnostic.as_deref())
    {
        for (key, value) in exit_facts(text) {
            push(key, value.to_owned());
        }
    }
    if let Some(logs) = &failure.process_logs {
        let text = format!("{}\n{}", logs.stdout.text, logs.stderr.text);
        if let Some(step) = text
            .lines()
            .rev()
            .find_map(|line| line.split_once(PODMAN_STEP_ECHO).map(|(_, rest)| rest))
        {
            // `"RUN python3 x.py": while running runtime: exit status 1`
            let command = echoed_step_end(step.as_bytes())
                .map_or(step, |end| &step[..end])
                .trim_matches('"');
            push("build_step", command.to_owned());
            if let Some((_, status)) = step.rsplit_once("exit status ") {
                let digits: String = status.chars().take_while(char::is_ascii_digit).collect();
                if !digits.is_empty() {
                    push("exit_code", digits);
                }
            }
        }
    }
    found
}

/// The refusing rule and the measured bound of a refused request, when the
/// failure carries them. Only the stable rule code and two bounded integers
/// cross; the offending argument itself is never read.
fn refusal_property(bound: &RefusalBound) -> Option<FailureProperty> {
    let rule: String = bound
        .rule
        .chars()
        .filter(|character| character.is_ascii_alphanumeric() || *character == '_')
        .take(64)
        .collect();
    if rule.is_empty() {
        return None;
    }
    let observed = bound.observed;
    let value = match bound.limit {
        Some(limit) => format!("rule={rule} limit={limit} observed={observed}"),
        None => format!("rule={rule} observed={observed}"),
    };
    Some(FailureProperty {
        name: "request_refusal".into(),
        value: value.chars().take(256).collect(),
    })
}

#[cfg(test)]
mod tests;
