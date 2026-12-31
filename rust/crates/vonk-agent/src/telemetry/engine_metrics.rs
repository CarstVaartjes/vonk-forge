//! Engine readings. The agent leaves one small target file per ready run in its
//! runtime directory; the monitor, which cannot read the agent's database,
//! scrapes each target's Prometheus `/metrics` on the Spark's own address and turns the
//! families it recognises into an `EngineReading`. A run without a fresh
//! target, a slow or oversized reply, or an unknown metric format simply has
//! no reading in that sample.

use std::{
    net::{IpAddr, SocketAddr},
    path::Path,
    time::{Duration, SystemTime},
};

use futures_util::{StreamExt, stream};
use uuid::Uuid;
use vonk_agent_protocol::generated::{EngineFormat, EngineReading, EngineTarget};

use super::read_bounded_text;

/// The agent's runtime directory, shared read-only with the monitor.
pub const RUNTIME_DIRECTORY: &str = "/run/vonk-forge-agent";
/// The directory below the agent's runtime directory that holds the targets.
pub const TARGETS_DIRECTORY: &str = "engine-targets";
/// One total deadline for all engines of a sample.
pub const SCRAPE_DEADLINE: Duration = Duration::from_millis(750);
const MAX_BODY_BYTES: usize = 2 * 1024 * 1024;
const SCRAPE_CONCURRENCY: usize = 8;
/// The agent rewrites a ready run's target on every observation (seconds, not
/// minutes); an older file belongs to a run nobody observes any more.
const TARGET_MAX_AGE: Duration = Duration::from_secs(120);

/// Publish where a ready run listens (the address its readiness probe uses). Atomic, so the monitor never reads half a file.
pub fn write_target(
    directory: &Path,
    run_id: Uuid,
    address: IpAddr,
    port: u16,
) -> std::io::Result<()> {
    std::fs::create_dir_all(directory)?;
    let body = serde_json::to_vec(&EngineTarget {
        run_id,
        address: address.to_string(),
        port,
    })
    .map_err(|error| std::io::Error::other(error.to_string()))?;
    let temporary = tempfile::NamedTempFile::new_in(directory)?;
    std::fs::write(temporary.path(), body)?;
    temporary
        .persist(directory.join(format!("{run_id}.json")))
        .map_err(|error| error.error)?;
    Ok(())
}

/// A run that is not ready (or not running) has no target.
pub fn remove_target(directory: &Path, run_id: Uuid) {
    #[expect(
        clippy::let_underscore_must_use,
        reason = "best-effort filesystem step: a failure leaves state the next pass reconciles"
    )]
    let _ = std::fs::remove_file(directory.join(format!("{run_id}.json")));
}

fn fresh_targets(directory: &Path) -> Vec<EngineTarget> {
    let Ok(entries) = std::fs::read_dir(directory) else {
        return Vec::new();
    };
    entries
        .flatten()
        .filter(|entry| {
            entry
                .metadata()
                .and_then(|meta| meta.modified())
                .ok()
                .and_then(|modified| SystemTime::now().duration_since(modified).ok())
                .is_some_and(|age| age <= TARGET_MAX_AGE)
        })
        .filter_map(|entry| {
            let text = read_bounded_text(&entry.path())?;
            vonk_agent_protocol::parse_strict::<EngineTarget>(text.as_bytes()).ok()
        })
        .collect()
}

/// Scrape every fresh target at once. Whatever has answered when the deadline
/// passes is returned; the rest is omitted from this sample.
pub async fn scrape_engines(directory: &Path, deadline: Duration) -> Vec<EngineReading> {
    let targets = fresh_targets(directory);
    if targets.is_empty() {
        return Vec::new();
    }
    let Ok(client) = reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .build()
    else {
        return Vec::new();
    };
    let client = &client;
    let until = tokio::time::Instant::now() + deadline;
    let mut pending = stream::iter(targets)
        .map(|target| async move {
            let address = target.address.parse::<IpAddr>().ok()?;
            let body = fetch(client, SocketAddr::new(address, target.port), until).await?;
            parse_engine(&body, target.run_id)
        })
        .buffer_unordered(SCRAPE_CONCURRENCY);
    let mut readings = Vec::new();
    let deadline = tokio::time::sleep(deadline);
    tokio::pin!(deadline);
    loop {
        tokio::select! {
            next = pending.next() => match next {
                Some(reading) => readings.extend(reading),
                None => break,
            },
            () = &mut deadline => break,
        }
    }
    readings
}

/// The body of `GET /metrics`, if the engine answers 200 within the size cap.
async fn fetch(
    client: &reqwest::Client,
    endpoint: SocketAddr,
    deadline: tokio::time::Instant,
) -> Option<String> {
    let response = client
        .get(format!("http://{endpoint}/metrics"))
        .send()
        .await
        .ok()?;
    if response.status() != reqwest::StatusCode::OK {
        return None;
    }
    let mut body = Vec::new();
    let mut chunks = response.bytes_stream();
    while let Some(chunk) = tokio::time::timeout_at(deadline, chunks.next())
        .await
        .ok()?
    {
        body.extend_from_slice(&chunk.ok()?);
        if body.len() > MAX_BODY_BYTES {
            return None;
        }
    }
    String::from_utf8(body).ok()
}

/// One reading field a metric family feeds.
#[derive(Clone, Copy)]
enum Field {
    PromptTokens,
    GenerationTokens,
    CachedPromptTokens,
    Preemptions,
    DraftTokens,
    AcceptedTokens,
    Running,
    Waiting,
    KvRatio,
    KvUsedTokens,
    KvPoolTokens,
    TtftSum,
    TtftCount,
    TpotSum,
    TpotCount,
    PrefillSum,
    PrefillCount,
    DecodeSum,
    DecodeCount,
    E2eSum,
    E2eCount,
}

/// A format's metric-name prefix and its name tables (names after the prefix).
struct Format {
    format: EngineFormat,
    prefix: &'static str,
    /// `(name, field)`; a name may feed several fields.
    names: &'static [(&'static str, Field)],
    /// Families whose series feed a field by one label's value:
    /// `(name, label, value, field)`.
    by_label: &'static [(&'static str, &'static str, &'static str, Field)],
}

const TENSORFOLD: Format = Format {
    format: EngineFormat::Tensorfold,
    prefix: "tensorfold:",
    names: &[
        ("prompt_tokens_total", Field::PromptTokens),
        ("generation_tokens_total", Field::GenerationTokens),
        ("prompt_tokens_cached_total", Field::CachedPromptTokens),
        ("preemptions_total", Field::Preemptions),
        ("spec_decode_num_draft_tokens_total", Field::DraftTokens),
        (
            "spec_decode_num_accepted_tokens_total",
            Field::AcceptedTokens,
        ),
        ("requests_running", Field::Running),
        ("requests_waiting", Field::Waiting),
        ("kv_cache_usage_ratio", Field::KvRatio),
        ("time_to_first_token_seconds_sum", Field::TtftSum),
        ("time_to_first_token_seconds_count", Field::TtftCount),
        ("request_time_per_output_token_seconds_sum", Field::TpotSum),
        (
            "request_time_per_output_token_seconds_count",
            Field::TpotCount,
        ),
        ("request_prefill_seconds_sum", Field::PrefillSum),
        ("request_prefill_seconds_count", Field::PrefillCount),
        ("request_decode_seconds_sum", Field::DecodeSum),
        ("request_decode_seconds_count", Field::DecodeCount),
        ("e2e_request_latency_seconds_sum", Field::E2eSum),
        ("e2e_request_latency_seconds_count", Field::E2eCount),
    ],
    by_label: &[],
};

/// vLLM (v0.30.0 `PrometheusStatLogger`); gr8 serves the same names.
const VLLM: Format = Format {
    format: EngineFormat::Vllm,
    prefix: "vllm:",
    names: &[
        ("prompt_tokens_total", Field::PromptTokens),
        ("generation_tokens_total", Field::GenerationTokens),
        ("prompt_tokens_cached_total", Field::CachedPromptTokens),
        ("num_preemptions_total", Field::Preemptions),
        ("spec_decode_num_draft_tokens_total", Field::DraftTokens),
        (
            "spec_decode_num_accepted_tokens_total",
            Field::AcceptedTokens,
        ),
        ("num_requests_running", Field::Running),
        ("num_requests_waiting", Field::Waiting),
        ("kv_cache_usage_perc", Field::KvRatio),
        ("time_to_first_token_seconds_sum", Field::TtftSum),
        ("time_to_first_token_seconds_count", Field::TtftCount),
        ("request_time_per_output_token_seconds_sum", Field::TpotSum),
        (
            "request_time_per_output_token_seconds_count",
            Field::TpotCount,
        ),
        ("request_prefill_time_seconds_sum", Field::PrefillSum),
        ("request_prefill_time_seconds_count", Field::PrefillCount),
        ("request_decode_time_seconds_sum", Field::DecodeSum),
        ("request_decode_time_seconds_count", Field::DecodeCount),
        ("e2e_request_latency_seconds_sum", Field::E2eSum),
        ("e2e_request_latency_seconds_count", Field::E2eCount),
    ],
    by_label: &[],
};

/// `SGLang` (v0.5.22 `observability/metrics_collector.py`). Its own
/// `prompt_tokens_total` and `generation_tokens_total` count a request when it
/// finishes; `realtime_tokens_total` counts every prefill batch and decode
/// step by `mode`, so the token fields read that (absent before v0.5.8). Prompt
/// tokens include cached ones, as the reading's `prompt_tokens` does
/// everywhere: `prefill_compute` plus `prefill_cache`. Its `token_usage` is
/// rounded to two decimals, so it is a coarse KV ratio. `num_retracted_reqs`
/// is a non-cumulative gauge and is intentionally ignored in favour of the
/// cumulative `num_retracted_requests_total` counter (absent until incremented).
const SGLANG: Format = Format {
    format: EngineFormat::Sglang,
    prefix: "sglang:",
    names: &[
        ("num_retracted_requests_total", Field::Preemptions),
        ("num_running_reqs", Field::Running),
        ("num_queue_reqs", Field::Waiting),
        ("token_usage", Field::KvRatio),
        ("time_to_first_token_seconds_sum", Field::TtftSum),
        ("time_to_first_token_seconds_count", Field::TtftCount),
        ("request_time_per_output_token_seconds_sum", Field::TpotSum),
        (
            "request_time_per_output_token_seconds_count",
            Field::TpotCount,
        ),
        ("e2e_request_latency_seconds_sum", Field::E2eSum),
        ("e2e_request_latency_seconds_count", Field::E2eCount),
    ],
    by_label: &[
        (
            "realtime_tokens_total",
            "mode",
            "prefill_compute",
            Field::PromptTokens,
        ),
        (
            "realtime_tokens_total",
            "mode",
            "prefill_cache",
            Field::PromptTokens,
        ),
        (
            "realtime_tokens_total",
            "mode",
            "prefill_cache",
            Field::CachedPromptTokens,
        ),
        (
            "realtime_tokens_total",
            "mode",
            "decode",
            Field::GenerationTokens,
        ),
    ],
};

/// llama.cpp server (`tools/server/server-task.cpp`, `--metrics`). Its
/// `prompt_tokens_total` excludes cached tokens, so `prompt_tokens` adds
/// `prompt_tokens_cached_total`. Its token counters move when a slot finishes
/// or a prompt batch is flushed; only `n_decode_total` moves on every step, and
/// no reading field carries it.
const LLAMA_CPP: Format = Format {
    format: EngineFormat::LlamaCpp,
    prefix: "llamacpp:",
    names: &[
        ("prompt_tokens_total", Field::PromptTokens),
        ("prompt_tokens_cached_total", Field::PromptTokens),
        ("prompt_tokens_cached_total", Field::CachedPromptTokens),
        ("tokens_predicted_total", Field::GenerationTokens),
        ("spec_decode_num_draft_tokens_total", Field::DraftTokens),
        (
            "spec_decode_num_accepted_tokens_total",
            Field::AcceptedTokens,
        ),
        ("requests_processing", Field::Running),
        ("requests_deferred", Field::Waiting),
    ],
    by_label: &[],
};

/// `ds41-fast` (`knapcio/ds41-fast`, `front/src/main.rs`). KV usage is derived
/// from `ds41_kv_used_tokens / ds41_kv_pool_tokens` when both are present.
const DS41_FAST: Format = Format {
    format: EngineFormat::Ds41Fast,
    prefix: "ds41_",
    names: &[
        ("prompt_tokens_total", Field::PromptTokens),
        ("emitted_tokens_total", Field::GenerationTokens),
        ("prefix_reused_tokens_total", Field::CachedPromptTokens),
        ("draft_tokens_total", Field::DraftTokens),
        ("accepted_tokens_total", Field::AcceptedTokens),
        ("active_slots", Field::Running),
        ("queue_depth", Field::Waiting),
        ("kv_used_tokens", Field::KvUsedTokens),
        ("kv_pool_tokens", Field::KvPoolTokens),
        ("time_to_first_token_seconds_sum", Field::TtftSum),
        ("time_to_first_token_seconds_count", Field::TtftCount),
        ("request_duration_seconds_sum", Field::E2eSum),
        ("request_duration_seconds_count", Field::E2eCount),
    ],
    by_label: &[],
};

/// `tessera` (`kindlingai/tessera`, `engine/settings/src/metrics.rs` and
/// `engine/speculate/core/src/spec_len.rs`). Checked before `VLLM` because
/// `tessera` also exports two `vllm:kv_*` gauges alongside its `tessera:` set.
const TESSERA: Format = Format {
    format: EngineFormat::Tessera,
    prefix: "tessera:",
    names: &[
        ("prompt_tokens_total", Field::PromptTokens),
        ("generation_tokens_total", Field::GenerationTokens),
        ("prompt_tokens_cached_total", Field::CachedPromptTokens),
        ("preemptions_total", Field::Preemptions),
        ("spec_draft_tokens_total", Field::DraftTokens),
        ("spec_accepted_tokens_total", Field::AcceptedTokens),
        ("requests_running", Field::Running),
        ("requests_waiting", Field::Waiting),
    ],
    by_label: &[],
};

/// `rexl3` (`REXL3/REXL3`, `crates/server/src/observability.rs` and
/// `crates/server/src/http.rs`). Prefers `rexl3_kv_cache_usage_ratio` and
/// falls back to `rexl3_kv_pool_tokens_used / rexl3_kv_pool_tokens` when the
/// ratio is absent.
const REXL3: Format = Format {
    format: EngineFormat::Rexl3,
    prefix: "rexl3_",
    names: &[
        ("prompt_tokens_total", Field::PromptTokens),
        ("completion_tokens_total", Field::GenerationTokens),
        ("prefill_tokens_cached_total", Field::CachedPromptTokens),
        ("spec_drafted_total", Field::DraftTokens),
        ("spec_accepted_total", Field::AcceptedTokens),
        ("active_sequences", Field::Running),
        ("prefilling_sequences", Field::Running),
        ("queue_depth", Field::Waiting),
        ("kv_cache_usage_ratio", Field::KvRatio),
        ("kv_pool_tokens_used", Field::KvUsedTokens),
        ("kv_pool_tokens", Field::KvPoolTokens),
        ("request_ttft_seconds_sum", Field::TtftSum),
        ("request_ttft_seconds_count", Field::TtftCount),
        ("request_e2e_seconds_sum", Field::E2eSum),
        ("request_e2e_seconds_count", Field::E2eCount),
    ],
    by_label: &[],
};

/// Recognise the format by the metric-name prefix and read the families its
/// table names. Other prefixes have no reading.
pub fn parse_engine(body: &str, run_id: Uuid) -> Option<EngineReading> {
    // TESSERA must precede VLLM because tessera also emits two vllm:kv_* lines.
    let format = [
        TENSORFOLD, TESSERA, VLLM, SGLANG, LLAMA_CPP, DS41_FAST, REXL3,
    ]
    .into_iter()
    .find(|format| body.lines().any(|line| line.starts_with(format.prefix)))?;
    let mut kv_used_tokens: Option<f64> = None;
    let mut kv_pool_tokens: Option<f64> = None;
    let mut reading = EngineReading {
        run_id,
        format: format.format,
        prompt_tokens: None,
        generation_tokens: None,
        cached_prompt_tokens: None,
        preemptions: None,
        spec_decode_draft_tokens: None,
        spec_decode_accepted_tokens: None,
        requests_running: None,
        requests_waiting: None,
        kv_cache_usage_ratio: None,
        ttft_seconds_sum: None,
        ttft_seconds_count: None,
        time_per_output_token_seconds_sum: None,
        time_per_output_token_seconds_count: None,
        prefill_seconds_sum: None,
        prefill_seconds_count: None,
        decode_seconds_sum: None,
        decode_seconds_count: None,
        e2e_seconds_sum: None,
        e2e_seconds_count: None,
    };
    for line in body.lines().filter(|line| !line.starts_with('#')) {
        let Some((name, labels, value)) = split_sample(line) else {
            continue;
        };
        let Some(name) = name.strip_prefix(format.prefix) else {
            continue;
        };
        for (_, field) in format.names.iter().filter(|(known, _)| *known == name) {
            add(
                &mut reading,
                &mut kv_used_tokens,
                &mut kv_pool_tokens,
                *field,
                value,
            );
        }
        for (_, _, _, field) in format.by_label.iter().filter(|(known, label, wanted, _)| {
            *known == name && label_value(labels, label) == Some(*wanted)
        }) {
            add(
                &mut reading,
                &mut kv_used_tokens,
                &mut kv_pool_tokens,
                *field,
                value,
            );
        }
    }
    if reading.kv_cache_usage_ratio.is_none()
        && let (Some(used), Some(pool)) = (kv_used_tokens, kv_pool_tokens)
        && used.is_finite()
        && pool.is_finite()
        && pool > 0.0
    {
        let ratio = used / pool;
        if (0.0..=1.0).contains(&ratio) {
            reading.kv_cache_usage_ratio = Some(ratio);
        }
    }
    // Finite samples can still sum past f64::MAX; such a sum is unusable, like a
    // non-finite sample, so the field is absent. (Counts saturate instead.)
    for sum in [
        &mut reading.ttft_seconds_sum,
        &mut reading.time_per_output_token_seconds_sum,
        &mut reading.prefill_seconds_sum,
        &mut reading.decode_seconds_sum,
        &mut reading.e2e_seconds_sum,
    ] {
        *sum = sum.filter(|value| value.is_finite());
    }
    Some(reading)
}

/// `name{labels} value` into the family name, its label text and its number.
fn split_sample(line: &str) -> Option<(&str, &str, f64)> {
    let (series, value) = line.trim().rsplit_once(' ')?;
    let (name, labels) = series.split_once('{').unwrap_or((series, ""));
    let value = value
        .parse::<f64>()
        .ok()
        .filter(|value| value.is_finite())?;
    Some((name, labels.strip_suffix('}').unwrap_or(labels), value))
}

/// The value of `key` in a label text `a="x",b="y"`. Values the engines use
/// for the labels read here hold no quote or comma.
fn label_value<'a>(labels: &'a str, key: &str) -> Option<&'a str> {
    labels.split(',').find_map(|pair| {
        let (name, value) = pair.split_once('=')?;
        (name.trim() == key)
            .then(|| value.trim().strip_prefix('"')?.strip_suffix('"'))
            .flatten()
    })
}

/// Sum across label sets, as a counter or gauge of the whole engine; the KV
/// ratio is per pool, so the fullest pool stands for the engine.
#[expect(
    clippy::cast_possible_truncation,
    clippy::cast_precision_loss,
    clippy::cast_sign_loss,
    reason = "the range check bounds the float to a non-negative value that fits u64"
)]
fn add(
    reading: &mut EngineReading,
    kv_used_tokens: &mut Option<f64>,
    kv_pool_tokens: &mut Option<f64>,
    field: Field,
    value: f64,
) {
    fn add_seconds(slot: &mut Option<f64>, value: f64) {
        *slot = Some(slot.unwrap_or(0.0) + value);
    }
    fn add_count(slot: &mut Option<u64>, value: Option<u64>) {
        if let Some(value) = value {
            *slot = Some(slot.unwrap_or(0).saturating_add(value));
        }
    }
    let count = (0.0..=i64::MAX as f64)
        .contains(&value)
        .then_some(value as u64);
    match field {
        Field::PromptTokens => add_count(&mut reading.prompt_tokens, count),
        Field::GenerationTokens => add_count(&mut reading.generation_tokens, count),
        Field::CachedPromptTokens => add_count(&mut reading.cached_prompt_tokens, count),
        Field::Preemptions => add_count(&mut reading.preemptions, count),
        Field::DraftTokens => add_count(&mut reading.spec_decode_draft_tokens, count),
        Field::AcceptedTokens => add_count(&mut reading.spec_decode_accepted_tokens, count),
        Field::Running => add_count(&mut reading.requests_running, count),
        Field::Waiting => add_count(&mut reading.requests_waiting, count),
        Field::KvRatio if (0.0..=1.0).contains(&value) => {
            reading.kv_cache_usage_ratio =
                Some(reading.kv_cache_usage_ratio.unwrap_or(0.0).max(value));
        }
        Field::KvUsedTokens if value >= 0.0 => {
            *kv_used_tokens = Some(kv_used_tokens.unwrap_or(0.0) + value);
        }
        Field::KvPoolTokens if value >= 0.0 => {
            *kv_pool_tokens = Some(kv_pool_tokens.unwrap_or(0.0) + value);
        }
        Field::KvRatio | Field::KvUsedTokens | Field::KvPoolTokens => {}
        Field::TtftSum => add_seconds(&mut reading.ttft_seconds_sum, value),
        Field::TtftCount => add_count(&mut reading.ttft_seconds_count, count),
        Field::TpotSum => add_seconds(&mut reading.time_per_output_token_seconds_sum, value),
        Field::TpotCount => add_count(&mut reading.time_per_output_token_seconds_count, count),
        Field::PrefillSum => add_seconds(&mut reading.prefill_seconds_sum, value),
        Field::PrefillCount => add_count(&mut reading.prefill_seconds_count, count),
        Field::DecodeSum => add_seconds(&mut reading.decode_seconds_sum, value),
        Field::DecodeCount => add_count(&mut reading.decode_seconds_count, count),
        Field::E2eSum => add_seconds(&mut reading.e2e_seconds_sum, value),
        Field::E2eCount => add_count(&mut reading.e2e_seconds_count, count),
    }
}

#[cfg(test)]
mod tests;
