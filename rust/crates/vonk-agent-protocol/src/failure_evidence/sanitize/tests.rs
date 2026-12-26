#![cfg(test)]
use super::*;
use crate::failure_evidence::omission_marker;

/// Scales the fixtures that are sized against the retained bound.
const SCALE: usize = LOG_TAIL_BYTES / 2048;

#[test]
fn a_long_stream_keeps_its_head_and_its_tail_around_the_marked_omission() {
    // Wrong implementation this catches: a plain tail loses the first error
    // a failed start printed; a plain head loses how it ended.
    let text = format!(
        "ERROR first failure\n{}RuntimeError: the engine exited\n",
        "noise line\n".repeat(400 * SCALE)
    );
    let tail = sanitize_stream(text.as_bytes());
    assert!(
        tail.text.starts_with("ERROR first failure\n"),
        "{}",
        tail.text
    );
    assert!(tail.text.ends_with("RuntimeError: the engine exited"));
    assert!(tail.text.len() <= LOG_TAIL_BYTES);
    assert!(tail.truncated);
    let dropped = tail.dropped_bytes.unwrap();
    assert!(
        tail.text
            .contains(&format!("\n{}\n", omission_marker(dropped)))
    );
    let kept = tail.text.len() - omission_marker(dropped).len() - 1;
    // The sanitized text has no final newline.
    assert_eq!(dropped, (text.len() - 1 - kept) as u64);
    assert_eq!(
        tail.dropped_lines,
        Some(text.lines().count() as u64 - tail.text.lines().count() as u64 + 1)
    );
}

#[test]
fn a_short_stream_is_reported_whole() {
    let tail = sanitize_stream(b"first line\nsecond line\n");
    assert_eq!(tail.text, "first line\nsecond line");
    assert_eq!(
        (tail.truncated, tail.dropped_bytes, tail.dropped_lines),
        (false, Some(0), Some(0))
    );
}

#[test]
fn a_credential_on_either_side_of_a_cut_is_redacted() {
    // Wrong implementation this catches: cutting before redacting leaves the
    // value of a line whose `token=` name fell on the other side of the cut.
    // Short words: the filler itself is never an opaque value.
    let filler = |bytes: usize| format!("{:<1$}\n", "ab ".repeat(bytes / 3), bytes - 1);
    let text = format!(
        "{}HF_TOKEN=hunter2-head\n{}HF_TOKEN=hunter2-tail\nthe end\n",
        filler(HEAD_BYTES - 8),
        filler(LOG_TAIL_BYTES),
    );
    let tail = sanitize_stream(text.as_bytes());
    assert!(tail.truncated);
    assert!(!tail.text.contains("hunter2"), "{}", tail.text);
    assert!(tail.text.ends_with("the end"));
}

#[test]
fn a_retained_tail_is_bounded_as_the_shared_clamp_vector_says() {
    // The Controller's bound of the same text is held to this vector too.
    let vector: serde_json::Value = serde_json::from_str(include_str!(
        "../../../../../../agent_protocol/fixtures/log-tail-omission-v1.json"
    ))
    .expect("log-tail omission vector");
    for case in vector["clamps"].as_array().expect("clamp cases") {
        let text = case["text"].as_str().expect("text").to_owned();
        let limit = usize::try_from(case["limit"].as_u64().expect("limit")).unwrap();
        let (kept, dropped) = clamp_retained(text.clone(), limit);
        assert_eq!(kept, case["kept"].as_str().expect("kept"), "{text:?}");
        assert_eq!(
            dropped as u64,
            case["dropped_bytes"].as_u64().expect("dropped"),
            "{text:?}"
        );
    }
}

#[test]
fn a_configuration_line_that_names_tokens_is_not_redacted() {
    // Wrong implementation this catches: a bare ``token`` alternative in the
    // line filter replaced every line that mentioned
    // ``num_speculative_tokens`` with ``[redacted diagnostic line]``, which
    // removed the launch configuration a failed workload is diagnosed from
    // while redacting nothing that was secret.
    let configuration = "vllm: speculative-config {num_speculative_tokens: 7, method: dflash}";
    assert_eq!(sanitize_text(configuration), configuration);
    assert_eq!(
        sanitize_text("tokenizer_config.json was loaded without a token"),
        "tokenizer_config.json was loaded without a token"
    );
    // The credential value itself is still removed.
    assert_eq!(
        sanitize_text("HF_TOKEN=hunter2"),
        "[redacted diagnostic line]"
    );
    assert_eq!(
        sanitize_text("token: hunter2"),
        "[redacted diagnostic line]"
    );
}

#[test]
fn a_helper_tail_is_redacted_without_being_reselected() {
    // The helper chose the window from the whole stream; the engine's cause
    // sits at the front of it. Re-tailing here would discard that cause,
    // which is the defect this keeps out.
    let cause = "RuntimeError: engine core could not bind NCCL to the fabric\n";
    let tail = FailureLogTail {
        text: format!("{cause}{}", "frame\n".repeat(300)),
        truncated: true,
        dropped_bytes: Some(9000),
        dropped_lines: Some(300),
    };
    let sanitized = sanitize_tail(&tail);
    assert!(sanitized.text.contains(cause.trim()), "{}", sanitized.text);
    assert!(sanitized.text.len() <= LOG_TAIL_BYTES);
    assert!(sanitized.truncated);
    assert!(sanitized.dropped_bytes.unwrap_or_default() >= 9000);
    assert_eq!(sanitized.dropped_lines, Some(300));
}

#[test]
fn sanitizing_a_helper_tail_preserves_unknown_and_overflowed_counts() {
    // A bounded helper observation can expand during secret redaction.
    // Neither an absent original count nor an overflowing sum is a known
    // physical count; reporting zero or u64::MAX would invent evidence.
    for prior in [None, Some(u64::MAX)] {
        let tail = FailureLogTail {
            text: "token=x\n".repeat(200 * SCALE),
            truncated: false,
            dropped_bytes: prior,
            dropped_lines: None,
        };
        let sanitized = sanitize_tail(&tail);
        assert!(sanitized.truncated);
        assert!(sanitized.text.len() <= LOG_TAIL_BYTES);
        assert_eq!(sanitized.dropped_bytes, None);
        assert_eq!(sanitized.dropped_lines, None);
    }
}

#[test]
fn a_typed_field_survives_the_opaque_value_rule() {
    // Wrong implementation this catches: judging `name=value` as one
    // opaque word erased `error_code=helper_request_plan_binding_invalid`
    // (46 characters) from a Controller grant refusal, so the evidence
    // named no cause. Only a contract code survives behind a name; the
    // Controller applies the same cases.
    let vector: serde_json::Value = serde_json::from_str(include_str!(
            "../../../../../../agent_protocol/src/vonk_agent_protocol/vectors/opaque-value-redaction-v1.json"
        ))
        .unwrap();
    for case in vector["cases"].as_array().unwrap() {
        let text = case["text"].as_str().unwrap();
        assert_eq!(
            sanitize_text(text),
            case["redacted"].as_str().unwrap(),
            "{text}"
        );
    }
    // Wrong implementation: keeping any short value behind a name leaked
    // `key=hf_...`, `sessionid=<hex>` and `PGPASSWORD=...` from workload
    // tails. Only a contract code survives, never a UUID.
    for case in ["must_not_contain", "named_secrets"]
        .iter()
        .flat_map(|name| vector[name].as_array().unwrap())
    {
        let text = case["text"].as_str().unwrap();
        let secret = case["secret"].as_str().unwrap();
        assert!(!sanitize_text(text).contains(secret), "{text}");
    }
    for text in vector["named_configuration"].as_array().unwrap() {
        let text = text.as_str().unwrap();
        assert_eq!(sanitize_text(text), text);
    }
}

#[test]
fn a_traceback_keeps_its_indentation_while_its_secrets_are_redacted() {
    // Wrong implementation this catches: rebuilding each line from its
    // words moved every frame of a traceback to the left margin, so the
    // evidence no longer showed which call raised and which line it ran.
    let digest = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08";
    let traceback = format!(
        "Traceback (most recent call last):\n  File \"/opt/engine/fetch.py\", line 88, in fetch\n    response = session.get(url,\theaders=headers)\n  File \"/opt/engine/session.py\", line 12, in get\n        Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.e30.ZRrHA1JJJW8opsbCGfG_HACGpVUMN_a9IV7pAx_Zmeo\nPermissionError: blob  {digest} was refused\n"
    );
    assert_eq!(
        sanitize_text(&traceback),
        "Traceback (most recent call last):\n  File \"/opt/engine/fetch.py\", line 88, in fetch\n    response = session.get(url,\theaders=headers)\n  File \"/opt/engine/session.py\", line 12, in get\n[redacted diagnostic line]\nPermissionError: blob  [redacted opaque value] was refused"
    );
}

/// The helper's shape: failure lines kept from above its window, the
/// omission marker, then the window that ends the stream.
fn helper_retained(causes: &str, tail: &str) -> FailureLogTail {
    FailureLogTail {
        text: format!("{causes}{}\n{tail}", omission_marker(41_234)),
        truncated: true,
        dropped_bytes: Some(41_234),
        dropped_lines: Some(400),
    }
}

#[test]
fn a_retained_tail_that_grows_past_the_bound_keeps_its_cause_and_its_end() {
    // Wrong implementation this catches: redaction grows the helper's
    // text past the bound and the bound cuts from the front, which is
    // where the helper put the engine's own error.
    let causes = "(EngineCore pid=178) ERROR 10-15 11:33:50 [core.py:708] EngineCore failed to start.\n(EngineCore pid=178) ValueError: Gemma4 vision tower rejects max_num_batched_tokens=2048\n";
    let tail = format!(
        "{}(APIServer pid=55) RuntimeError: Engine core initialization failed. See root cause above.\n",
        "(APIServer pid=55)   File \"/usr/lib/vllm/engine.py\", line 9, in wait\ntoken: v\n"
            .repeat(21 * SCALE)
    );
    let retained = helper_retained(causes, &tail);
    assert!(retained.text.len() <= LOG_TAIL_BYTES);
    assert!(sanitize_text(&retained.text).len() > LOG_TAIL_BYTES);

    let sanitized = sanitize_tail(&retained);
    assert!(sanitized.text.starts_with(causes), "{}", sanitized.text);
    assert!(sanitized.text.contains("[41234 bytes omitted]\n"));
    assert!(
        sanitized
            .text
            .ends_with("RuntimeError: Engine core initialization failed. See root cause above."),
        "{}",
        sanitized.text
    );
    assert!(!sanitized.text.contains("token: v"));
    assert!(sanitized.text.len() <= LOG_TAIL_BYTES);
    assert!(sanitized.truncated);
    assert!(sanitized.dropped_bytes.unwrap_or_default() > 41_234);
}

#[test]
fn oversized_causes_keep_their_first_lines_and_leave_room_for_the_end() {
    // The causes keep their front and the tail its end, each within its
    // share, so neither side of the marker crowds the other out.
    let causes = "(EngineCore pid=178) ERROR first failure\n".to_owned()
        + &"(EngineCore pid=178) ERROR repeated\n".repeat(60);
    let tail = "frame\n".repeat(300) + "the process exited";
    let sanitized = sanitize_tail(&helper_retained(&causes, &tail));
    assert!(
        sanitized
            .text
            .starts_with("(EngineCore pid=178) ERROR first failure\n")
    );
    assert!(sanitized.text.contains("bytes omitted]\nframe\n"));
    assert!(sanitized.text.ends_with("the process exited"));
    assert!(sanitized.text.len() <= LOG_TAIL_BYTES);
}

#[test]
fn redaction_and_ring_keep_final_failure_without_credentials() {
    let text = format!(
        "{}\nAuthorization: Bearer sensitive\nhttps://user:pass@example.test/file?signature=hidden\npermission denied mounting proc\n",
        "noise\n".repeat(5000)
    );
    let tail = sanitize_stream(text.as_bytes());
    assert!(tail.truncated);
    assert!(tail.text.contains("permission denied mounting proc"));
    for secret in ["sensitive", "user:pass", "signature", "hidden"] {
        assert!(!tail.text.contains(secret));
    }
    assert!(tail.text.len() <= LOG_TAIL_BYTES);
}

#[test]
fn announced_truncation_discards_the_partial_first_source_line() {
    // A bounded output ring prepends this marker to an arbitrary byte
    // suffix. If capture began after an Authorization/Bearer marker, the
    // first suffix fragment cannot be safely redacted and must be discarded
    // to its next line boundary.
    let tail =
        sanitize_stream(format!("{TRUNCATED_LOG_MARKER}\n=hunter2\npermission denied").as_bytes());
    assert_eq!(tail.text, "permission denied");
    assert!(tail.truncated);
    assert_eq!((tail.dropped_bytes, tail.dropped_lines), (None, None));
    // Without a boundary there is no trustworthy complete diagnostic line.
    let tail = sanitize_stream(format!("{TRUNCATED_LOG_MARKER}\n=hunter2").as_bytes());
    assert!(tail.text.is_empty(), "unexpected content");
}

#[test]
fn a_credential_split_by_a_bare_carriage_return_is_redacted() {
    // Wrong implementation this catches: splitting at the carriage return
    // before judging the line, so neither `API_KEY=` nor `hunter2` names a
    // credential and the short value survives.
    let tail = sanitize_stream(b"loading\nAPI_KEY=\rhunter2\nready\n");
    assert!(!tail.text.contains("hunter2"), "{}", tail.text);
    assert!(tail.text.ends_with("ready"));
}

#[test]
fn a_carriage_return_progress_stream_keeps_its_final_failure() {
    // Podman progress may use bare carriage returns instead of linefeeds.
    let text = format!(
        "{}permission denied during image build",
        "copying layer 98%\r".repeat(300 * SCALE)
    );
    let tail = sanitize_stream(text.as_bytes());
    assert!(tail.truncated);
    assert!(
        tail.text
            .ends_with("\npermission denied during image build"),
        "{}",
        tail.text
    );
    assert!(tail.text.len() <= LOG_TAIL_BYTES);
}

#[test]
fn an_oversized_line_keeps_a_valid_bounded_end() {
    let text = format!("{}permission denied", "🧱".repeat(700 * SCALE));
    let tail = sanitize_stream(text.as_bytes());
    assert!(tail.truncated);
    assert!(tail.text.ends_with("permission denied"));
    assert!(tail.text.len() <= LOG_TAIL_BYTES);
}

#[test]
fn clamp_tail_keeps_an_oversized_final_line_ending_in_newline() {
    // Wrong implementation this catches: moving past the only newline in
    // the retained window drops the entire oversized final line.
    let text = format!("{}permission denied\n", "x".repeat(LOG_TAIL_BYTES + 128));
    let (kept, dropped) = clamp_tail(text, LOG_TAIL_BYTES);
    assert!(kept.ends_with("permission denied\n"), "{kept}");
    assert!(kept.len() <= LOG_TAIL_BYTES);
    assert!(dropped > 0);
}
