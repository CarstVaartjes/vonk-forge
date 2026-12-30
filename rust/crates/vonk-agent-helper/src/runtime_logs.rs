//! The failed container's own output: retained per stream for the reader,
//! and read once for why the container exited.
//!
//! * The streams stay apart.  Merging them into one document can only ever show
//!   one tail, and whichever stream is written first is the one silently lost.
//! * What crosses the protocol is the shared failure-log sanitizer's bounded,
//!   redacted head and tail of each stream
//!   ([`vonk_agent_protocol::failure_evidence::sanitize`]): the start of the
//!   log and how it ended.
//! * A cause is named from each stream's last failure line to its end, with
//!   the bound's worth of lines above that line ([`classified`]).  Output far
//!   above it never names the exit: the workload may have recovered from it.
//! * The exception the exit summary carries is the one targeted extraction
//!   kept: the closing `<Type>: <message>` line of the last complete Python
//!   traceback, because the exit summary's `exception=` text is what the
//!   sweep's failure signature and the operator read.  A traceback that ends
//!   in a pointer ("See root cause above") yields to the exception it points
//!   at.

pub use vonk_agent_protocol::failure_evidence::ExitCause;
use vonk_agent_protocol::failure_evidence::sanitize::sanitize_stream;
use vonk_agent_protocol::failure_evidence::{EXIT_CAUSE_FIELD, LOG_TAIL_BYTES};
use vonk_agent_protocol::generated::{ExitAccount, FailureLogTail, HostHelperProcessLogs};

use crate::package_command::STREAM_RETAINED_BYTES;

mod exception;
use exception::{contains, points_elsewhere, python_exception};

/// Lines read back from the container.  The capture is the smaller of these
/// lines and the last `package_command::STREAM_RETAINED_BYTES` (32 KiB) of each
/// stream, which is all the helper's command runner keeps of `docker logs`.
pub const CAPTURE_LINES: &str = "400";

/// Lines that report why a process stopped, matched anywhere in a line: a
/// supervised process prefixes its children's output (`(EngineCore pid=177)
/// ERROR ...`).  The separator is part of `ERROR ` so a line such as
/// `ERROR_CODE=...` is not one.  A native abort (`terminate called ...`) is
/// one: a process never recovers from it.
const FAILURE_HEADERS: [&str; 13] = [
    "Traceback (most recent call last)",
    "RuntimeError:",
    "ValueError:",
    "ImportError:",
    "ModuleNotFoundError:",
    "KeyError:",
    "AssertionError:",
    "Exception:",
    "FATAL",
    "Fatal error",
    "ERROR ",
    "ERROR:",
    "terminate called",
];

/// What an exit is classified from: the stream from [`LOG_TAIL_BYTES`] above
/// the end of its last failure line (or above its end, without one) to its
/// end.  Output further above, such as a warning or a traceback the workload
/// recovered from, never names the exit.
fn classified(stream: &[u8]) -> &[u8] {
    let mut anchor = stream.len();
    let mut offset = 0;
    for line in stream.split_inclusive(|byte| *byte == b'\n') {
        offset += line.len();
        if FAILURE_HEADERS
            .iter()
            .any(|header| contains(line, header.as_bytes()))
        {
            anchor = offset;
        }
    }
    let start = anchor.saturating_sub(LOG_TAIL_BYTES);
    if start == 0 || stream[start - 1] == b'\n' {
        return &stream[start..];
    }
    stream[start..]
        .iter()
        .position(|byte| *byte == b'\n')
        .map_or(&stream[stream.len()..], |index| {
            &stream[start + index + 1..]
        })
}

/// The complete lines of a captured stream.  The command runner keeps the last
/// [`STREAM_RETAINED_BYTES`] of a stream with no marker, so a full capture
/// starts mid-line, and that partial line may hold a credential whose name was
/// cut off: it is dropped before anything is retained.
fn complete_lines(stream: &[u8]) -> &[u8] {
    if stream.len() < STREAM_RETAINED_BYTES {
        return stream;
    }
    stream
        .iter()
        .position(|byte| *byte == b'\n')
        .map_or(&stream[stream.len()..], |index| &stream[index + 1..])
}

/// One stream as the protocol carries it: the shared sanitizer's bounded,
/// redacted head and tail of its complete lines.
pub fn retain(stream: &[u8]) -> FailureLogTail {
    sanitize_stream(complete_lines(stream))
}

/// The retained output of one failed container, per stream.
pub fn retain_container(stdout: &[u8], stderr: &[u8]) -> HostHelperProcessLogs {
    HostHelperProcessLogs {
        exit_code: None,
        stdout: retain(stdout),
        stderr: retain(stderr),
    }
}

/// One failed container's captured output: what `docker logs --tail
/// CAPTURE_LINES` printed, as the helper's command runner kept it.  An exit is
/// classified from this alone, and everything it needs is derived once, here:
/// the streams that cross the protocol, the parts a cause is named from
/// ("tails" below), their closing exception, and the closing exception of the
/// whole capture, admitted only when a tail points above itself.
#[derive(Clone, Debug, PartialEq)]
pub struct CapturedOutput {
    retained: HostHelperProcessLogs,
    /// The tails of both streams, lowercased: the words that name a cause.
    classified: String,
    tail_exception: Option<String>,
    /// The cause a tail's pointer ("please check the stack trace above")
    /// sends the reader to: the closing exception of the whole capture.
    /// Without a pointer it is never read, so a traceback the workload logged
    /// and recovered from far above an unrelated exit cannot name that exit.
    pointed_exception: Option<String>,
}

impl CapturedOutput {
    pub fn new(stdout: &[u8], stderr: &[u8]) -> Self {
        let (stdout, stderr) = (complete_lines(stdout), complete_lines(stderr));
        let tails = [classified(stdout), classified(stderr)];
        let points_above = tails.into_iter().any(|tail| {
            tail.split_inclusive(|byte| *byte == b'\n')
                .any(points_elsewhere)
        });
        Self {
            retained: retain_container(stdout, stderr),
            classified: format!(
                "{}\n{}",
                String::from_utf8_lossy(tails[0]),
                String::from_utf8_lossy(tails[1])
            )
            .to_lowercase(),
            tail_exception: python_exception(tails[1], tails[0]),
            pointed_exception: points_above
                .then(|| python_exception(stderr, stdout))
                .flatten(),
        }
    }

    /// The bounded streams the protocol carries.
    pub fn retained(&self) -> &HostHelperProcessLogs {
        &self.retained
    }

    /// The streams, handed to the protocol once the exit is classified.
    pub fn into_retained(self) -> HostHelperProcessLogs {
        self.retained
    }

    /// The exception the exit summary carries: the one a tail's pointer names,
    /// else the tails' own.
    fn exception(&self) -> Option<&str> {
        self.pointed_exception
            .as_deref()
            .or(self.tail_exception.as_deref())
    }
}

/// How the container runtime says the container ended.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ContainerExit {
    pub exit_code: Option<i32>,
    pub oom_killed: Option<bool>,
    /// The runtime's own start/exit error (`exec format error`, a missing
    /// executable, a refused device), empty when it recorded none.
    pub error: String,
    /// When Docker started and finished the container; `None` while unfinished.
    pub started_at: Option<chrono::DateTime<chrono::Utc>>,
    pub finished_at: Option<chrono::DateTime<chrono::Utc>>,
    /// The first NVIDIA Xid code the kernel journal showed during the
    /// container's lifetime; evidence only, never a cause.
    pub gpu_xid: Option<u32>,
    pub host_memory: Option<vonk_agent_protocol::failure_evidence::FailureDiagnostics>,
}

/// Format for `docker container inspect --format`, read back by `parse_exit`.
pub const EXIT_FORMAT: &str = "{{.State.ExitCode}}\t{{.State.OOMKilled}}\t{{.State.StartedAt}}\t{{.State.FinishedAt}}\t{{.State.Error}}";

/// Read the five fields of `EXIT_FORMAT`; the error text, last, may hold tabs.
/// Docker's zero time (`0001-01-01T00:00:00Z`, "never") reads as `None`.
pub fn parse_exit(output: &[u8]) -> Option<ContainerExit> {
    let text = std::str::from_utf8(output).ok()?.trim_end_matches('\n');
    let mut fields = text.splitn(5, '\t');
    let exit_code = fields.next()?.trim().parse::<i32>().ok()?;
    let oom_killed = match fields.next()?.trim() {
        "true" => Some(true),
        "false" => Some(false),
        _ => None,
    };
    let mut time = || {
        chrono::DateTime::parse_from_rfc3339(fields.next()?.trim())
            .ok()
            .map(|at| at.with_timezone(&chrono::Utc))
            .filter(|at| at.timestamp() > 0)
    };
    let started_at = time();
    let finished_at = time();
    let error: String = fields
        .next()
        .unwrap_or("")
        .chars()
        .filter(|c| !c.is_control())
        .take(160)
        .collect();
    Some(ContainerExit {
        exit_code: Some(exit_code),
        oom_killed,
        error,
        started_at,
        finished_at,
        gpu_xid: None,
        host_memory: None,
    })
}

fn has(text: &str, needles: &[&str]) -> bool {
    needles.iter().any(|needle| text.contains(needle))
}

/// Classify from the exit state first (it is authoritative), then from the
/// container's own words in the classified tails ([`classified`]).  A tail can miss the line that names a cause: a two-Spark vLLM
/// start ends in kilobytes of C++ frames below the engine's `RuntimeError:
/// Worker failed with error 'CUDA error: no kernel image ...`, and the tail
/// holds only the frames and the pointer to it.  So an exit the tails leave
/// unclassified is read once more from the closing exception of the whole
/// capture, admitted only when a tail points above; never from an incidental
/// line, nor from a traceback with no pointer to it.
pub fn classify(exit: Option<&ContainerExit>, output: Option<&CapturedOutput>) -> ExitCause {
    let cause = classify_retained(
        exit,
        output.map(|output| output.classified.as_str()),
        output.is_some_and(|output| output.tail_exception.is_some()),
    );
    if cause != ExitCause::Unclassified {
        return cause;
    }
    match output.and_then(|output| output.pointed_exception.as_deref()) {
        Some(exception) => {
            named_cause(&exception.to_lowercase()).unwrap_or(ExitCause::PythonException)
        }
        None => cause,
    }
}

/// The specific cause a workload's own words name, most specific first.
fn named_cause(output: &str) -> Option<ExitCause> {
    if has(
        output,
        &[
            "no kernel image is available",
            "nokernelimagefordevice",
            "unsupported gpu architecture",
            "invalid device function",
        ],
    ) {
        return Some(ExitCause::UnsupportedGpuArch);
    }
    if has(
        output,
        &[
            "unknown argument",
            "unrecognized argument",
            "unrecognized option",
            "invalid argument",
            "error: invalid",
            "usage:",
        ],
    ) {
        return Some(ExitCause::BadArguments);
    }
    if has(
        output,
        &[
            "no such file or directory",
            "failed to open",
            "file not found",
            "failed to load model",
            "error loading model",
        ],
    ) {
        return Some(ExitCause::MissingFile);
    }
    None
}

/// `classify` over the classified tails alone; `tail_exception` says
/// whether they close on an uncaught exception.
fn classify_retained(
    exit: Option<&ContainerExit>,
    output: Option<&str>,
    tail_exception: bool,
) -> ExitCause {
    if exit.is_some_and(|exit| exit.host_memory.is_some()) {
        return ExitCause::HostMemoryExhausted;
    }
    let output = output.unwrap_or_default();
    let runtime_error = exit.map_or_default(|e| e.error.to_lowercase());
    let code = exit.and_then(|e| e.exit_code);
    // Only the runtime's own OOM fact names this cause. A bare 137 is just a
    // SIGKILL (an engine killing its own process tree after an exception, the
    // host guard, `docker kill`), so it is read like the other signal exits.
    if exit.and_then(|e| e.oom_killed) == Some(true) {
        return ExitCause::OomKilled;
    }
    if has(&runtime_error, &["exec format error"]) {
        return ExitCause::ImageArchMismatch;
    }
    if has(
        &runtime_error,
        &[
            "executable file not found",
            "no such file",
            "not found in $path",
        ],
    ) || code == Some(127)
    {
        return ExitCause::MissingFile;
    }
    if !runtime_error.is_empty() {
        return ExitCause::StartRefused;
    }
    if let Some(cause) = named_cause(output) {
        return cause;
    }
    // An uncaught exception is the workload's own account of why it stopped.
    // It ranks below the specific causes above, which an exception often
    // carries (`FileNotFoundError: ... No such file or directory`), and above
    // the bare signal, which is how a process that already reported its
    // exception may still end.
    if tail_exception {
        return ExitCause::PythonException;
    }
    if matches!(code, Some(134 | 135 | 137 | 139)) {
        return ExitCause::CrashedBySignal;
    }
    ExitCause::Unclassified
}

/// The typed account of an exited container, beside [`exit_summary`].
///
/// A Unix exit status above 128 names the signal that ended the process; a
/// status that is not a signal ending carries no signal.
pub fn exit_account(
    exit: Result<&ContainerExit, &'static str>,
    output: Option<&CapturedOutput>,
) -> ExitAccount {
    let code = exit
        .ok()
        .and_then(|state| state.exit_code)
        .and_then(|code| u32::try_from(code).ok())
        .filter(|code| *code <= 255);
    let signal = code
        .and_then(|code| code.checked_sub(128))
        .filter(|signal| (1..=64).contains(signal));
    ExitAccount {
        cause: classify(exit.ok(), output),
        code,
        signal,
    }
}

/// The one-line, machine-readable account of an exited container.  It is never
/// empty: when the runtime could not be asked, that is itself the account, so a
/// process-exit failure always says either what happened or why that is unknown.
pub fn exit_summary(
    exit: Result<&ContainerExit, &'static str>,
    output: Option<&CapturedOutput>,
    log_error: Option<&'static str>,
) -> String {
    if let Ok(state) = exit
        && let Some(evidence) = &state.host_memory
    {
        return crate::host_memory_guard::summary(evidence);
    }
    let cause = classify(exit.ok(), output);
    let logs = output.map(CapturedOutput::retained);
    let mut parts = Vec::new();
    match exit {
        Ok(state) => {
            if let Some(code) = state.exit_code {
                parts.push(format!("exit_code={code}"));
            }
            if let Some(oom) = state.oom_killed {
                parts.push(format!("oom_killed={oom}"));
            }
            if !state.error.is_empty() {
                parts.push(format!("runtime_error={:?}", state.error));
            }
            if let Some(code) = state.gpu_xid {
                parts.push(format!("gpu_xid={code}"));
            }
        }
        Err(reason) => parts.push(format!("exit_state_unavailable={reason:?}")),
    }
    parts.push(format!("{EXIT_CAUSE_FIELD}={}", cause.token()));
    match (logs, log_error) {
        (Some(logs), _) if logs.stdout.text.is_empty() && logs.stderr.text.is_empty() => {
            parts.push("no_output=true".to_owned());
        }
        (None, Some(reason)) => parts.push(format!("logs_unavailable={reason:?}")),
        (None, None) => parts.push("logs_unavailable=\"not captured\"".to_owned()),
        _ => {}
    }
    let mut summary = parts.join(" ");
    // The exception is the summary's last field: it is the workload's own free
    // text, so a reader takes the facts before it as tokens.  It is carried for
    // every cause, because a named cause such as `missing_file` still reads
    // better with the path the exception names.
    if let Some(exception) = output.and_then(CapturedOutput::exception) {
        summary.push_str(vonk_agent_protocol::failure_evidence::EXIT_SUMMARY_EXCEPTION_FIELD);
        summary = format!("{summary}{exception:?}");
    }
    summary
}

/// The diagnostic an exited workload's rejection carries: its exit summary,
/// then why its output could not be read. A host-memory-guard summary is all
/// typed facts and keeps its own bound; every other summary is cut at
/// `EXIT_SUMMARY_CHARS`. The reason stays a separate token so the last fact
/// (`observed_at`) is never glued to it.
pub fn exited_diagnostic(exit_summary: &str, capture_error: Option<&str>) -> String {
    use vonk_agent_protocol::failure_evidence::{
        EXIT_SUMMARY_CHARS, ExitCause as Cause, HOST_MEMORY_SUMMARY_CHARS,
    };
    let bound = if Cause::of_summary(exit_summary) == Some(Cause::HostMemoryExhausted) {
        HOST_MEMORY_SUMMARY_CHARS
    } else {
        EXIT_SUMMARY_CHARS
    };
    match capture_error {
        Some(reason) => format!("{exit_summary} ; {reason}"),
        None => exit_summary.to_owned(),
    }
    .chars()
    .take(bound)
    .collect()
}

#[cfg(test)]
mod tests;
