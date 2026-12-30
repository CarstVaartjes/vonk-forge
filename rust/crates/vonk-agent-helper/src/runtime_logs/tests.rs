#![cfg(test)]
use super::exception::{EXCEPTION_CHARS, points_elsewhere};
use super::*;
use std::fmt::Write as _;

/// Scales the fixtures that are sized against the retained bound.
const SCALE: usize = LOG_TAIL_BYTES / 2048;

#[test]
fn memory_figures_above_a_traceback_never_cost_its_exception() {
    // Wrong implementation this catches: moving the window's start down
    // after it was placed cut the frame that raised the exception, and then
    // the exception itself, so the exit summary lost it and the exit was
    // unclassified.
    let mut stream = sglang_backend_refusal();
    stream.extend(b"[2026-10-15 08:12:01] Received sigquit from a child process. It usually means the child failed.\n".repeat(28));
    let state = exit(1, false, "");
    for figures in 0..3 {
        let mut stderr =
            b"[2026-10-15 08:11:58] Load weight end. avail mem=50.00 GB, mem usage=64.98 GB.\n"
                .repeat(figures);
        stderr.extend(&stream);
        let capture = CapturedOutput::new(b"", &stderr);
        let output = capture.retained();
        assert!(output.stderr.text.len() <= LOG_TAIL_BYTES);
        assert!(
            exit_summary(Ok(&state), Some(&capture), None).contains("exception=\"AssertionError"),
            "{figures}: {}",
            output.stderr.text
        );
        assert_eq!(
            classify(Some(&state), Some(&capture)),
            ExitCause::PythonException,
            "{figures}: {}",
            output.stderr.text
        );
    }
}

fn worker_then_summary() -> Vec<u8> {
    let mut stream = b"(WorkerProc pid=200) Traceback (most recent call last):\n".to_vec();
    for frame in 0..8 {
        stream.extend_from_slice(
                format!(
                    "(WorkerProc pid=200)   File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/worker/gpu_worker.py\", line {}, in init_device\n",
                    300 + frame
                )
                .as_bytes(),
            );
    }
    stream.extend_from_slice(
        b"(WorkerProc pid=200) RuntimeError: NCCL error in: ncclAllReduce, unhandled cuda error\n",
    );
    stream.extend_from_slice(
            b"(EngineCore pid=177) ERROR 09-18 04:30:01 [core.py:1355] Traceback (most recent call last):\n",
        );
    for frame in 0..8 {
        stream.extend_from_slice(
                format!(
                    "(EngineCore pid=177) ERROR 09-18 04:30:01 [core.py:1355]   File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/executor/multiproc_executor.py\", line {}, in _init_executor\n",
                    210 + frame
                )
                .as_bytes(),
            );
    }
    stream.extend_from_slice(
            b"(EngineCore pid=177) ERROR 09-18 04:30:01 [core.py:1355] Exception: WorkerProc initialization failed due to an exception in a background process. See stack trace for root cause.\n",
        );
    stream
}

fn triton_engine_core(engine: &str, opener: &str) -> String {
    let mut stream = String::new();
    for line in [
        opener,
        "Traceback (most recent call last):",
        "  File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/engine/core.py\", line 1318, in run_engine_core",
        "    engine_core = EngineCoreProc(*args, engine_index=dp_rank, **kwargs)",
        "  File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/engine/core.py\", line 1074, in __init__",
        "    super().__init__(",
        "  File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/engine/core.py\", line 143, in __init__",
        "    kv_cache_config = self._initialize_kv_caches(vllm_config)",
        "  File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/engine/core.py\", line 331, in _initialize_kv_caches",
        "    self.model_executor.initialize_from_config(kv_cache_configs)",
        "  File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/executor/abstract.py\", line 124, in initialize_from_config",
        "    compilation_times: list[CompilationTimes] = self.collective_rpc(",
        "                                                ^^^^^^^^^^^^^^^^^^^^",
        "  File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/executor/multiproc_executor.py\", line 416, in collective_rpc",
        "    return future if non_block else future.result()",
        "                                    ^^^^^^^^^^^^^^^",
        "  File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/executor/multiproc_executor.py\", line 91, in result",
        "    return super().result()",
        "           ^^^^^^^^^^^^^^^^",
        "  File \"/usr/lib/python3.12/concurrent/futures/_base.py\", line 449, in result",
        "    return self.__get_result()",
        "           ^^^^^^^^^^^^^^^^^^^",
        "  File \"/usr/lib/python3.12/concurrent/futures/_base.py\", line 401, in __get_result",
        "    raise self._exception",
        "  File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/executor/multiproc_executor.py\", line 95, in _wait_for_response",
        "    response = self.aggregate(self.get_response())",
        "                              ^^^^^^^^^^^^^^^^^^^",
        "  File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/executor/multiproc_executor.py\", line 405, in get_response",
        "    raise RuntimeError(",
        "RuntimeError: Worker failed with error 'Triton Error [CUDA]: an illegal memory access was encountered', please check the stack trace above for the root cause",
    ] {
        writeln!(stream, "{engine}{line}").unwrap();
    }
    stream
}

fn triton_worker() -> String {
    let worker = "(Worker_TP0 pid=512) ERROR 10-25 09:45:46 [multiproc_executor.py:1018] ";
    let traceback = [
        "Traceback (most recent call last):",
        "  File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/executor/multiproc_executor.py\", line 1010, in worker_busy_loop",
        "    output = func(*args, **kwargs)",
        "             ^^^^^^^^^^^^^^^^^^^^^",
        "  File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/worker/gpu_worker.py\", line 708, in compile_or_warm_up_model",
        "    self.model_runner._dummy_run(size, skip_eplb=True, remove_lora=False)",
        "  File \"/usr/local/lib/python3.12/dist-packages/torch/utils/_contextlib.py\", line 124, in decorate_context",
        "    return func(*args, **kwargs)",
        "           ^^^^^^^^^^^^^^^^^^^^^",
        "  File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/worker/gpu_model_runner.py\", line 6156, in _dummy_run",
        "    outputs = self.model(",
        "              ^^^^^^^^^^^",
        "RuntimeError: Triton Error [CUDA]: an illegal memory access was encountered",
    ];
    let mut stream = String::new();
    for index in 0..20 {
        writeln!(stream, "(EngineCore pid=403) INFO 10-25 09:45:{index:02} [gpu_worker.py:707] Compile and warming up model for size {}", 8192 >> (index % 8)).unwrap();
    }
    writeln!(stream, "{worker}WorkerProc hit an exception.").unwrap();
    for line in traceback.iter().chain(&traceback) {
        writeln!(stream, "{worker}{line}").unwrap();
    }
    writeln!(stream, "{worker}").unwrap();
    stream
}

const TRITON_NCCL_AFTER: &str = "NCCL version 2.30.7+cuda13.0\n\n[2026-10-25 09:45:47] spark-bbbb:512:754 [0] misc/strongstream.cc:424 (ncclStrongStreamSynchronize) NCCL WARN Cuda failure 'an illegal memory access was encountered'\n\n[2026-10-25 09:45:47] spark-bbbb:512:754 [0] init.cc:2742 (commDestroySync) NCCL WARN commDestroySync: comm 0x3f51d530 rank 0 sync hostStream error 1\n\n[2026-10-25 09:45:47] spark-bbbb:512:754 [0] allocator.cc:132 (ncclMemFree) NCCL WARN Cuda failure 'an illegal memory access was encountered'\n\n[2026-10-25 09:45:48] spark-bbbb:512:594 [0] include/alloc.h:166 (ncclCudaHostFree) NCCL WARN Cuda failure 'an illegal memory access was encountered'\n(EngineCore pid=403) ERROR 10-25 09:45:51 [multiproc_executor.py:295] Worker proc VllmWorker-0 died unexpectedly (exit code: None), shutting down executor.\n";

#[test]
fn a_summary_that_asks_to_check_the_trace_above_yields_to_the_worker() {
    // Wrong implementation this catches: the pointer was a list of exact
    // phrases, so vLLM's "please check the stack trace above for the root
    // cause" read as a cause.  Production evidence kept 2048 bytes of the
    // engine core's own frames on both streams and its exit summary named
    // the pointer, not the worker's Triton error that it pointed at.
    let worker_cause = "(Worker_TP0 pid=512) ERROR 10-25 09:45:46 [multiproc_executor.py:1018] RuntimeError: Triton Error [CUDA]: an illegal memory access was encountered\n";
    // Records after the engine's report keep the worker's report out of
    // the plain tail.
    let after = "(EngineCore pid=403) INFO 10-25 09:45:52 [core.py:1] shutting down\n"
        .repeat(LOG_TAIL_BYTES / 32);
    let stdout = triton_worker()
        + &triton_engine_core(
            "(EngineCore pid=403) ERROR 10-25 09:45:46 [core.py:1355] ",
            "EngineCore failed to start.",
        )
        + TRITON_NCCL_AFTER
        + &after;
    let stdout = stdout.as_bytes();
    let plain = String::from_utf8_lossy(&stdout[stdout.len() - LOG_TAIL_BYTES..]);
    assert!(!plain.contains(worker_cause));
    // The retained stdout is the sanitizer's head and tail; the worker's
    // cause between them crosses in the exit summary below.
    assert!(retain(stdout).text.len() <= LOG_TAIL_BYTES);
    // stderr holds only the engine core's uncaught pointer; with no cause
    // above it, it keeps ending on that pointer.
    let stderr = "(EngineCore pid=403) /usr/local/lib/python3.12/dist-packages/torch/cuda/__init__.py:63: FutureWarning: The pynvml package is deprecated.\n".repeat(4)
            + &triton_engine_core("(EngineCore pid=403) ", "Process EngineCore_DP0:");
    let capture = CapturedOutput::new(stdout, stderr.as_bytes());
    let logs = capture.retained();
    assert!(
        logs.stderr
            .text
            .ends_with("please check the stack trace above for the root cause")
    );
    // The pointer quotes the worker's message, so the exit summary names
    // the worker's exception, and stops where the next log record begins.
    let summary = exit_summary(Ok(&exit(1, false, "")), Some(&capture), None);
    assert!(
            summary.ends_with(" exception=\"RuntimeError: Triton Error [CUDA]: an illegal memory access was encountered\""),
            "{summary}"
        );
}

#[test]
fn a_pointer_keeps_the_exit_summary_when_the_other_stream_is_unrelated() {
    // Wrong implementation this catches: preferring any exception on the
    // other stream over a pointer named vLLM's caught, non-fatal registry
    // KeyError as the reason a start failed.
    let mut stdout = String::from(
        "(APIServer pid=55) ERROR 10-25 09:40:02 [registry.py:1033] Error in loading model architecture 'InklingForCausalLM'\n",
    );
    for line in [
        "Traceback (most recent call last):",
        "  File \"/usr/local/lib/python3.12/dist-packages/vllm/model_executor/models/registry.py\", line 1031, in _try_load_model_cls",
        "    return model.load_model_cls()",
        "KeyError: 'model_type'",
    ] {
        writeln!(
            stdout,
            "(APIServer pid=55) ERROR 10-25 09:40:02 [registry.py:1033] {line}"
        )
        .unwrap();
    }
    let stderr = "(APIServer pid=55) Traceback (most recent call last):\n(APIServer pid=55)   File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/engine/utils.py\", line 1250, in wait_for_engine_startup\n(APIServer pid=55)     raise RuntimeError(\n(APIServer pid=55) RuntimeError: Engine core initialization failed. See root cause above. Failed core proc(s): {}\n";
    let capture = CapturedOutput::new(stdout.as_bytes(), stderr.as_bytes());
    let summary = exit_summary(Ok(&exit(1, false, "")), Some(&capture), None);
    assert!(
            summary.ends_with(" exception=\"RuntimeError: Engine core initialization failed. See root cause above. Failed core proc(s): {}\""),
            "{summary}"
        );
}

#[test]
fn a_one_token_exception_is_not_read_into_a_pointer() {
    // Wrong implementation this catches: matching the other stream's
    // message anywhere in the pointer let `RuntimeError: 1` take over the
    // summary because vLLM's pointer lists `{'EngineCore_DP0': 1}`.
    let stdout = "(APIServer pid=55) Traceback (most recent call last):\n(APIServer pid=55)   File \"/app/probe.py\", line 9, in probe\n(APIServer pid=55) RuntimeError: 1\n";
    let stderr = "(APIServer pid=55) Traceback (most recent call last):\n(APIServer pid=55)   File \"/usr/local/lib/python3.12/dist-packages/vllm/v1/engine/utils.py\", line 1250, in wait_for_engine_startup\n(APIServer pid=55)     raise RuntimeError(\n(APIServer pid=55) RuntimeError: Engine core initialization failed. See root cause above. Failed core proc(s): {'EngineCore_DP0': 1}\n";
    let capture = CapturedOutput::new(stdout.as_bytes(), stderr.as_bytes());
    let summary = exit_summary(Ok(&exit(1, false, "")), Some(&capture), None);
    assert!(
        summary.ends_with("Failed core proc(s): {'EngineCore_DP0': 1}\""),
        "{summary}"
    );
}

#[test]
fn a_parenthesised_message_line_is_not_a_process_prefix() {
    // Wrong implementation this catches: any `(...) ` opener was stripped
    // as a process prefix, so a message continuing on `(4, 8) vs (8, 4)`
    // looked like another process's line and was cut off.
    let stderr = "Traceback (most recent call last):\n  File \"/app/load.py\", line 3, in load\nValueError: weight shape mismatch for lm_head:\n(4, 8) vs (8, 4)\n";
    let exception = python_exception(stderr.as_bytes(), b"").expect("an exception");
    assert_eq!(
        exception,
        "ValueError: weight shape mismatch for lm_head: (4, 8) vs (8, 4)"
    );
}

#[test]
fn a_pointer_is_decided_by_shape_not_by_phrase() {
    // Wrong implementations this catches: a phrase list misses another
    // wording of the same pointer, a rule that ignores word order reads a
    // cause as a pointer, and `previous` as a place reads vLLM's OOM hint
    // ("check ... the previous run") as one.  Every line is a real upstream message
    // (vLLM v0.27.0, sglang main, torch 2.14.0, CPython).
    for pointer in [
        "Exception: WorkerProc initialization failed due to an exception in a background process. See stack trace for root cause.",
        "RuntimeError: Engine core initialization failed. See root cause above. Failed core proc(s): {}",
        "RuntimeError: Worker failed with error 'x', please check the stack trace above for the root cause",
        "EngineDeadError: EngineCore encountered an issue. See stack trace (above) for the root cause.",
        "RuntimeError: Initialization failed. Please see the error messages above.",
        "the kernels failed to build, see the warning above",
        "RuntimeError: We ran into an error when deserializing the saved file. Please check the warnings above for possible errors.",
        "(Refer to the full stack trace above for more information.)",
    ] {
        assert!(points_elsewhere(pointer.as_bytes()), "{pointer}");
    }
    for cause in [
        "RuntimeError: kv-canary: kernel_run_counter did not increase since previous check for tags=[DECODE] at step=128; canary path is not executing",
        "Trace file integrity check failed: Expecting value: line 1 column 1 (char 0)",
        "RuntimeError: vLLM failed to compile the model. The most likely reason for this is that a previous compilation failed, leading to a corrupted compilation artifact. We recommend trying to remove ~/.cache/vllm/torch_compile_cache and try again to see the real issue.",
        "Use `torch._assert()` to raise a hard AssertionError when the check fails. This error will propagate back the user code that called the compiled function (i.e. Dynamo will not trace any exception handling).",
        "To enable traceback see: https://pytorch.org/docs/stable/elastic/errors.html",
        "Initial free memory 101.2 GiB, reserved 80.0 GiB memory for KV Cache as specified by kv_cache_memory_bytes config and skipped memory profiling. This does not respect the gpu_memory_utilization config. Only use kv_cache_memory_bytes config when you want manual control of KV cache memory size. If OOM'ed, check the difference of initial free memory between the current run and the previous run where kv_cache_memory_bytes is suggested and update it correspondingly.",
        "Previous Traceback:",
        "ValueError: Should be unreachable - `return params` above must be reached: params=None",
        "The above exception was the direct cause of the following exception:",
        "During handling of the above exception, another exception occurred:",
        "CUDA kernel errors might be asynchronously reported at some other API call, so the stacktrace below might be incorrect.",
    ] {
        assert!(!points_elsewhere(cause.as_bytes()), "{cause}");
    }
}

#[test]
fn the_streams_are_retained_independently() {
    let stderr = "Traceback (most recent call last):\n  File \"x.py\", line 1, in f\nException: WorkerProc initialization failed\n";
    let logs = retain_container(b"stdout before the failure\n", stderr.as_bytes());
    assert_eq!(logs.stdout.text, "stdout before the failure");
    assert!(
        logs.stderr
            .text
            .ends_with("Exception: WorkerProc initialization failed")
    );
    assert!(!logs.stderr.text.contains("stdout before"));
}

fn exit(code: i32, oom: bool, error: &str) -> ContainerExit {
    ContainerExit {
        exit_code: Some(code),
        oom_killed: Some(oom),
        error: error.to_owned(),
        started_at: None,
        finished_at: None,
        gpu_xid: None,
        host_memory: None,
    }
}

fn captured(stdout: &str, stderr: &str) -> CapturedOutput {
    CapturedOutput::new(stdout.as_bytes(), stderr.as_bytes())
}

#[test]
fn the_exit_state_is_read_back_from_the_inspect_format() {
    let state = parse_exit(b"137\ttrue\t0001-01-01T00:00:00Z\t0001-01-01T00:00:00Z\t\n").unwrap();
    assert_eq!(state, exit(137, true, ""));
    let state = parse_exit(
        b"1\tfalse\t2026-10-01T00:00:00Z\t2026-10-01T00:10:00.5Z\tfailed: exec\tformat error\n",
    )
    .unwrap();
    assert_eq!(state.error, "failed: execformat error");
    assert!(state.started_at.is_some() && state.finished_at.is_some());
    assert!(parse_exit(b"not-a-number\ttrue\t").is_none());
    assert!(parse_exit(b"").is_none());
}

#[test]
fn common_exit_causes_are_named() {
    // Wrong implementation this catches: every exit read as `unclassified`,
    // which is how a silent OOM-kill looked like any other crash.
    let silent = captured("", "");
    for (state, output, cause) in [
        (exit(137, true, ""), &silent, ExitCause::OomKilled),
        (exit(137, false, ""), &silent, ExitCause::CrashedBySignal),
        (
            exit(255, false, "exec format error"),
            &silent,
            ExitCause::ImageArchMismatch,
        ),
        (exit(127, false, ""), &silent, ExitCause::MissingFile),
        (
            exit(1, false, ""),
            &captured("", "error: unknown argument: --foo\n"),
            ExitCause::BadArguments,
        ),
        (
            exit(1, false, ""),
            &captured(
                "",
                "gguf_init_from_file: failed to open '/models/x.gguf': No such file or directory\n",
            ),
            ExitCause::MissingFile,
        ),
        (
            exit(1, false, ""),
            &captured(
                "",
                "CUDA error: no kernel image is available for execution on the device\n",
            ),
            ExitCause::UnsupportedGpuArch,
        ),
        (exit(139, false, ""), &silent, ExitCause::CrashedBySignal),
        (exit(3, false, ""), &silent, ExitCause::Unclassified),
    ] {
        assert_eq!(classify(Some(&state), Some(output)), cause, "{state:?}");
    }
    // A normal GPU banner is not a failure marker.
    assert_eq!(
        classify(
            Some(&exit(3, false, "")),
            Some(&captured(
                "Device 0: NVIDIA GB10, compute capability 12.1\n",
                ""
            ))
        ),
        ExitCause::Unclassified
    );
}

fn sglang_backend_refusal() -> Vec<u8> {
    let mut stream =
        b"[2026-10-15 08:12:00] server_args=ServerArgs(model_path='/models/gpt-oss')\n".to_vec();
    stream.extend(b"Traceback (most recent call last):\n");
    for (index, function) in [
        "<module>",
        "main",
        "prepare_server_args",
        "from_cli_args",
        "__init__",
        "__post_init__",
        "_handle_model_specific_adjustments",
        "_handle_attention_backend_compatibility",
    ]
    .iter()
    .cycle()
    .take(24 * SCALE)
    .enumerate()
    {
        stream.extend(
                format!(
                    "  File \"/sgl-workspace/sglang/python/sglang/srt/server_args.py\", line {}, in {function}\n    self.{function}()\n",
                    100 + index
                )
                .into_bytes(),
            );
    }
    stream.extend(b"AssertionError: GptOssForCausalLM requires one of ['triton', 'trtllm_mha', 'fa3', 'fa4', 'ascend', 'intel_amx', 'intel_xpu', 'aiter'] attention backend, but got the following backends\n");
    stream.extend(b"- Prefill: flashinfer\n- Decode: flashinfer\n");
    stream
}

#[test]
fn a_multi_line_exception_message_is_retained_to_its_last_line() {
    // Wrong implementation this catches: the window ended on the
    // `AssertionError` line, so the live capture stopped at "but got the
    // following backends" and dropped the backends it named.
    let stream = sglang_backend_refusal();
    assert!(stream.len() > LOG_TAIL_BYTES);
    let tail = retain(&stream);
    assert!(tail.text.ends_with("- Decode: flashinfer"), "{}", tail.text);
    assert!(tail.text.contains("AssertionError: GptOssForCausalLM"));
    // The frame that raised it stays above it.
    assert!(
        tail.text
            .contains("in _handle_attention_backend_compatibility"),
        "{}",
        tail.text
    );
    assert!(tail.truncated);
    assert!(tail.text.len() <= LOG_TAIL_BYTES);
}

#[test]
fn an_uncaught_python_exception_is_named_with_its_message() {
    let output = captured("", std::str::from_utf8(&sglang_backend_refusal()).unwrap());
    let state = exit(1, false, "");
    assert_eq!(
        classify(Some(&state), Some(&output)),
        ExitCause::PythonException
    );
    let summary = exit_summary(Ok(&state), Some(&output), None);
    assert!(
            summary.starts_with("exit_code=1 oom_killed=false exit_cause=python_exception exception=\"AssertionError: GptOssForCausalLM requires one of ["),
            "{summary}"
        );
    assert!(
        summary.contains(
            "but got the following backends - Prefill: flashinfer - Decode: flashinfer\""
        ),
        "{summary}"
    );
    // The helper sends at most 480 characters; the facts and the
    // exception both fit.
    assert!(summary.chars().count() <= 480, "{summary}");
}

/// Live shape (2026-10-28): sglang raises at startup, then SIGKILLs its own
/// process tree, so Docker reports 137 with OOMKilled=false.
const SGLANG_SELF_KILL: &str = "Traceback (most recent call last):\n  File \"/sgl/engine.py\", line 9, in init\nRuntimeError: Hybrid (mamba/linear-attention) state cache is too small\nReceived sigquit from a child process. It usually means the child failed.\nkill_process_tree called: parent_pid=55, include_parent=True\n";

#[test]
fn a_bare_137_is_never_an_oom_kill() {
    // Class guard: only the runtime's own OOM fact names `oom_killed`; a
    // 137 with OOMKilled=false is a plain SIGKILL, whatever the log says.
    let output = captured("", SGLANG_SELF_KILL);
    assert_eq!(
        classify(Some(&exit(137, false, "")), Some(&output)),
        ExitCause::PythonException
    );
    for tail in ["", SGLANG_SELF_KILL, "Killed\n", "out of memory\n"] {
        assert_ne!(
            classify(Some(&exit(137, false, "")), Some(&captured("", tail))),
            ExitCause::OomKilled,
            "{tail:?}"
        );
    }
    assert_eq!(
        classify(Some(&exit(137, true, "")), Some(&output)),
        ExitCause::OomKilled
    );
    assert!(ExitCause::CrashedBySignal.skipped_cleanup());
}

#[test]
fn an_exception_message_is_bounded() {
    let mut stream =
        b"Traceback (most recent call last):\n  File \"x.py\", line 1, in f\n".to_vec();
    stream.extend(format!("ValueError: {}\n", "x ".repeat(400)).into_bytes());
    let exception = python_exception(&stream, b"").expect("an exception");
    assert!(exception.starts_with("ValueError: x x"), "{exception}");
    assert_eq!(exception.chars().count(), EXCEPTION_CHARS);
    // An exception line longer than the whole budget still yields a
    // bounded window rather than a slice past the line's end.
    stream.extend(format!("ValueError: {}\n", "x ".repeat(2000 * SCALE)).into_bytes());
    let tail = retain(&stream);
    assert!(tail.text.len() <= LOG_TAIL_BYTES);
    assert!(tail.truncated);
}

#[test]
fn a_named_cause_keeps_its_name_and_carries_the_exception() {
    let stderr = "Traceback (most recent call last):\n  File \"/app/load.py\", line 3, in load\n    open(path)\nFileNotFoundError: [Errno 2] No such file or directory: '/models/x.gguf'\n";
    let state = exit(1, false, "");
    let output = captured("", stderr);
    assert_eq!(
        classify(Some(&state), Some(&output)),
        ExitCause::MissingFile
    );
    let summary = exit_summary(Ok(&state), Some(&output), None);
    assert!(
        summary.contains("exit_cause=missing_file exception=\"FileNotFoundError: [Errno 2]"),
        "{summary}"
    );
}

#[test]
fn output_that_is_not_a_traceback_is_not_an_exception() {
    // A capitalised `Word:` line outside a traceback is ordinary output.
    let output = captured(
        "INFO: Started server process\nWARNING: low memory\n",
        "Error: model not ready\n",
    );
    let state = exit(3, false, "");
    assert_eq!(
        classify(Some(&state), Some(&output)),
        ExitCause::Unclassified
    );
    assert!(!exit_summary(Ok(&state), Some(&output), None).contains("exception="));
}

#[test]
fn an_exit_summary_is_never_empty_and_names_what_could_not_be_read() {
    // The class guard: whatever the helper could or could not read, a
    // process-exit failure says what happened or why that is unknown.
    let states: [Result<&ContainerExit, &'static str>; 2] = [
        Ok(&ContainerExit {
            exit_code: Some(1),
            oom_killed: Some(false),
            error: String::new(),
            started_at: None,
            finished_at: None,
            gpu_xid: None,
            host_memory: None,
        }),
        Err("inspect failed"),
    ];
    let empty = captured("", "");
    let some = captured("", "boom\n");
    for state in states {
        for (output, error) in [
            (None, Some("log command failed")),
            (None, None),
            (Some(&empty), None),
            (Some(&some), None),
        ] {
            let summary = exit_summary(state, output, error);
            assert!(summary.contains("exit_cause="), "{summary}");
            assert!(
                summary.contains("exit_code=") || summary.contains("exit_state_unavailable="),
                "{summary}"
            );
            if output.is_none() {
                assert!(summary.contains("logs_unavailable="), "{summary}");
            }
            if output == Some(&empty) {
                assert!(summary.contains("no_output=true"), "{summary}");
            }
        }
    }
}

#[test]
fn a_pointer_summary_yields_to_the_traceback_above_it() {
    // Wrong implementation this catches: the exit summary carried vLLM's
    // "See stack trace for root cause" pointer instead of the worker's own
    // exception printed above it, so every NCCL, CUDA and config failure
    // read the same in the sweep's failure signature.
    let output = CapturedOutput::new(b"", &worker_then_summary());
    let summary = exit_summary(Ok(&exit(1, false, "")), Some(&output), None);
    assert!(
        summary.ends_with(
            "exception=\"RuntimeError: NCCL error in: ncclAllReduce, unhandled cuda error\""
        ),
        "{summary}"
    );
}

#[test]
fn a_cause_well_above_the_end_of_a_capture_still_names_the_exit() {
    // Wrong implementation this catches: classifying a fixed window at the
    // stream's end, so 13-20 KiB of shutdown lines below the cause (well
    // within a 32 KiB capture) leave the exit unclassified.
    let traceback = "Traceback (most recent call last):\n  File \"/app/serve.py\", line 9, in main\n    start()\nRuntimeError: engine failed to start\n";
    let cuda = "(EngineCore pid=177) ERROR 12-09 10:00:01 [core.py:708] RuntimeError: Worker failed with error 'CUDA error: no kernel image is available for execution on the device'\n";
    for (cause, code, expected) in [
        (traceback, 1, ExitCause::PythonException),
        (cuda, 137, ExitCause::UnsupportedGpuArch),
        (cuda, 1, ExitCause::UnsupportedGpuArch),
    ] {
        for shutdown_kib in [13, 20] {
            let mut stderr = "INFO 12-09 10:00:00 [loader.py:88] Loading checkpoint shard\n"
                .repeat(5 * 1024 / 61);
            stderr.push_str(cause);
            let line = "INFO 12-09 10:00:02 [launcher.py:40] Shutting down FastAPI HTTP server.\n";
            stderr.push_str(&line.repeat(shutdown_kib * 1024 / line.len()));
            let capture = CapturedOutput::new(b"", stderr.as_bytes());
            let state = exit(code, false, "");
            assert_eq!(
                classify(Some(&state), Some(&capture)),
                expected,
                "{shutdown_kib} KiB"
            );
            if expected == ExitCause::PythonException {
                let summary = exit_summary(Ok(&state), Some(&capture), None);
                assert!(
                    summary.contains("exception=\"RuntimeError: engine failed to start"),
                    "{summary}"
                );
            }
        }
    }
}

#[test]
fn the_exit_account_carries_the_code_signal_and_cause_beside_the_summary() {
    // Wrong implementation this catches: the account loses the signal or
    // carries the summary's raw exit status as a cause.
    let killed = exit_account(Ok(&exit(137, false, "")), None);
    assert_eq!(
        killed,
        ExitAccount {
            cause: ExitCause::CrashedBySignal,
            code: Some(137),
            signal: Some(9),
        }
    );
    let terminated = exit_account(Ok(&exit(143, false, "")), None);
    assert_eq!(terminated.signal, Some(15));
    assert_eq!(terminated.cause, ExitCause::Unclassified);
    let no_signal = exit_account(Ok(&exit(1, false, "")), None);
    assert_eq!(no_signal.code, Some(1));
    assert_eq!(no_signal.signal, None);
    assert_eq!(no_signal.cause, ExitCause::Unclassified);
    let unreadable = exit_account(Err("could not inspect"), None);
    assert_eq!(
        unreadable,
        ExitAccount {
            cause: ExitCause::Unclassified,
            code: None,
            signal: None,
        }
    );
}
