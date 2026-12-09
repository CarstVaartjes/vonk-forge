//! The uncaught exception a workload printed last, read from its own output:
//! the one targeted extraction the failure evidence keeps, because the exit
//! summary's `exception=` text is what the sweep's failure signature and the
//! operator read.

/// The imperative that sends a reader elsewhere for a failure's cause, and
/// what it sends them to: a place (`above`, `earlier`) or a record that holds
/// a cause (`root cause`, `stack trace`).  Matched as whole lowercase words.
const POINTERS: [&str; 3] = ["see", "check", "refer"];
///
/// `previous` is not a place: it qualifies another noun far more often than it
/// points back (vLLM's "check the difference ... between the current run and
/// the previous run", sglang's "since previous check").
const TARGETS: [&str; 7] = [
    "above",
    "earlier",
    "preceding",
    "root cause",
    "trace",
    "traceback",
    "stacktrace",
];

/// Whether a line names itself as a summary of a cause printed elsewhere.
///
/// vLLM ends a worker failure with "See stack trace for root cause.", its
/// engine with "See root cause above." and its executor with "please check
/// the stack trace above for the root cause"; sglang, torch and others word the
/// same pointer their own way.  The decision is therefore by shape: a pointer
/// followed, in the same sentence, by a place or a record.  The order is what
/// separates a pointer from a cause that uses the same words: sglang's
/// `kernel_run_counter did not increase since previous check` and `Trace file
/// integrity check failed` put the place or record before `check`, and
/// `ValueError: 8192 is above the limit` has no pointer at all.
pub(super) fn points_elsewhere(line: &[u8]) -> bool {
    let text = String::from_utf8_lossy(line).to_lowercase();
    text.split(['.', ';', '!', '?']).any(|sentence| {
        let words: Vec<&str> = sentence
            .split(|character: char| !(character.is_alphanumeric() || character == '_'))
            .filter(|word| !word.is_empty())
            .collect();
        words
            .iter()
            .position(|word| POINTERS.contains(word))
            .is_some_and(|pointer| {
                let after = format!(" {} ", words[pointer + 1..].join(" "));
                TARGETS
                    .iter()
                    .any(|target| after.contains(&format!(" {target} ")))
            })
    })
}

const TRACEBACK: &[u8] = b"Traceback (most recent call last)";

pub(super) fn contains(line: &[u8], needle: &[u8]) -> bool {
    line.len() >= needle.len() && line.windows(needle.len()).any(|window| window == needle)
}

/// The text of a log line without the prefix a supervised process adds
/// (`(APIServer pid=54) `) or the engine's `ERROR 10-06 05:05:21 [file:1] `.
#[expect(
    clippy::string_slice,
    reason = "the index comes from a search or prefix check on this same string, so it sits on a character boundary"
)]
fn line_content(line: &[u8]) -> String {
    let text = String::from_utf8_lossy(line);
    let mut rest: &str = text.trim_end_matches(['\r', '\n']);
    // Only a `(Name pid=N) ` opener is a process prefix; a message line such as
    // `(4, 8) vs (8, 4)` is content.
    if rest.starts_with('(')
        && let Some(index) = rest.find(") ")
        && rest[..index].contains(" pid=")
    {
        rest = &rest[index + 2..];
    }
    let level = rest.trim_start();
    if ["ERROR ", "WARNING ", "INFO "]
        .iter()
        .any(|prefix| level.starts_with(prefix))
        && let Some(index) = level.find("] ")
    {
        return level[index + 2..].to_owned();
    }
    rest.to_owned()
}

/// Whether a line continues a traceback block (frame, source line, caret
/// marker, or the chaining sentence between two blocks) rather than closing it.
fn continues_traceback(line: &[u8]) -> bool {
    let content = line_content(line);
    let trimmed = content.trim_start();
    trimmed.is_empty()
        || content.starts_with(char::is_whitespace)
        || trimmed.starts_with("File \"")
        || trimmed
            .chars()
            .all(|character| matches!(character, '^' | '~' | ' '))
        || trimmed.starts_with("During handling of the above exception")
        || trimmed.starts_with("The above exception was the direct cause")
}

/// Whether a line opens with an exception class (`OSError: ...`,
/// `torch.OutOfMemoryError: ...`) or is one bare (`KeyboardInterrupt`).
fn names_an_exception(line: &[u8]) -> bool {
    let content = line_content(line);
    let name = content.split(':').next().unwrap_or_default().trim();
    let class = name.rsplit('.').next().unwrap_or_default();
    !name.is_empty()
        && name
            .chars()
            .all(|character| character.is_ascii_alphanumeric() || matches!(character, '_' | '.'))
        && class.starts_with(|character: char| character.is_ascii_uppercase())
}

/// Characters of an uncaught exception carried in the exit summary.  The
/// summary crosses bounded to 480 characters; this leaves room for the exit
/// facts in front of it.
pub(super) const EXCEPTION_CHARS: usize = 300;

/// Whether a line is a traceback frame: `File "...", line N, in f`.
fn is_frame(line: &[u8]) -> bool {
    line_content(line).trim_start().starts_with("File \"")
}

/// The closing lines of every complete Python traceback, in stream order: each
/// one's start and end.
///
/// A traceback is recognised by its opener or by its frames, because a bounded
/// capture may hold the end of a traceback without the line that opened it.  The
/// closing line is the first one after the frames that does not continue them,
/// when it names an exception class.
fn closing_exceptions(stream: &[u8]) -> Vec<(usize, usize)> {
    let mut in_traceback = false;
    let mut found = Vec::new();
    let mut offset = 0;
    for line in stream.split_inclusive(|byte| *byte == b'\n') {
        let start = offset;
        offset += line.len();
        if contains(line, TRACEBACK) || is_frame(line) {
            in_traceback = true;
        } else if in_traceback && !continues_traceback(line) {
            if names_an_exception(line) {
                found.push((start, offset));
            }
            in_traceback = false;
        }
    }
    found
}

/// The exception that explains the stream: the last complete traceback's,
/// unless that one only points at a cause printed above it ("See root cause
/// above") and an earlier traceback names one.
fn closing_exception(stream: &[u8]) -> Option<(usize, usize)> {
    let found = closing_exceptions(stream);
    let (last, earlier) = found.split_last()?;
    if points_elsewhere(&stream[last.0..last.1])
        && let Some(cause) = earlier
            .iter()
            .rev()
            .find(|(start, end)| !points_elsewhere(&stream[*start..*end]))
    {
        return Some(*cause);
    }
    Some(*last)
}

/// The uncaught exception a workload printed last, as one bounded line: the
/// closing `<ExceptionType>: <message>` line of its last complete traceback and
/// the lines its message continues on.  stderr is read first because that is
/// where Python writes a traceback, unless its exception is a pointer that
/// quotes stdout's: vLLM logs a worker's traceback to stdout while its engine
/// core's uncaught pointer to it, quoting the worker's message, ends stderr.
pub(super) fn python_exception(stderr: &[u8], stdout: &[u8]) -> Option<String> {
    let found: Vec<(String, String)> = [stderr, stdout]
        .into_iter()
        .filter_map(|stream| {
            let (start, end) = closing_exception(stream)?;
            let exception = &stream[start..end];
            let mut message = line_content(exception).trim().to_owned();
            for line in stream[end..].split_inclusive(|byte| *byte == b'\n') {
                let content = line_content(line);
                let content = content.trim();
                // The message ends where other output begins: a blank line, a
                // timestamped log line, a line another process or log record
                // wrote, a new traceback, or a line that names its own class
                // (`INFO: ...`, a chained exception).
                if content.is_empty()
                    || content.starts_with('[')
                    || line_prefix(line) != line_prefix(exception)
                    || contains(line, TRACEBACK)
                    || is_frame(line)
                    || names_an_exception(line)
                    || message.chars().count() >= EXCEPTION_CHARS
                {
                    break;
                }
                message.push(' ');
                message.push_str(content);
            }
            Some((
                message.chars().take(EXCEPTION_CHARS).collect::<String>(),
                line_content(exception),
            ))
        })
        .collect();
    let (message, line) = found.first()?;
    // A pointer that quotes another stream's exception (vLLM's "Worker failed
    // with error '<message>'") yields to that exception; any other exception
    // on that stream is unrelated output and the pointer stands.  The quotes
    // are part of the match, so a one-token message (`KeyError: 0`) cannot be
    // found inside the pointer's other text.
    let named = points_elsewhere(line.as_bytes())
        .then(|| {
            found[1..].iter().find(|(_, other)| {
                other.split_once(": ").is_some_and(|(_, said)| {
                    let said = said.trim();
                    !said.is_empty()
                        && (line.contains(&format!("'{said}'"))
                            || line.contains(&format!("\"{said}\"")))
                })
            })
        })
        .flatten();
    Some(named.map_or(message, |(other, _)| other).clone())
}

/// What `line_content` strips from a line: the process and log-record prefix.
#[expect(
    clippy::string_slice,
    reason = "the index comes from a search or prefix check on this same string, so it sits on a character boundary"
)]
fn line_prefix(line: &[u8]) -> String {
    let text = String::from_utf8_lossy(line);
    let text = text.trim_end_matches(['\r', '\n']);
    text[..text.len() - line_content(line).len()].to_owned()
}
