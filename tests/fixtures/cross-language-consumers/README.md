# Real consumer corpus

`control/tests/cross_language_consumer_corpus.py --output DIR` emits `corpus.json`
and canonical validation `schemas.json`. Neither generated schema nor document
acceptance is hand maintained: both come from current owning Pydantic models.
The manifest contains raw JSON text, canonical acceptance and normalized text,
explicit consumer scopes, and real HTTP route/status envelopes where available.
Numeric spelling is preserved in input strings. No global integer digit limit is
disabled.

The dedicated hosted workflow compiles `consumer_corpus_probe` and runs production
Rust parsers, the real HTTPS agent client, and `StateStore` writer/reopen/replay.
Python tests additionally execute the actual ASGI app, generated HTTP client and
installed CLI process, preserving the same diagnostics leaf in AgentResult and
JobDetailResponse envelopes. HTTP 422 tests exercise the bounded response reader;
503 tests assert production status classification without claiming body parsing.

Components without HTTP metadata claim component validation only.
OperationProgress has no Rust Controller API parser; compiled plans and stop
payloads have no browser route. Aggregate diagnostics byte bounds and the Python
JSON ingress digit limit are explicitly narrower ingress constraints, not silently
claimed as structural JSON Schema behavior. The browser has no runtime schema
validator: it trusts the same-release Controller and is checked at compile time
against the generated OpenAPI types.

The numeric followup adds unbounded OperationProgress counters to the actual Rust
protocol parser and validates their AgentProgress heartbeat envelope through the
real HTTPS AgentHttpClient. It also exercises the generated build-environment
scalar decoder beyond i64/u64 and with 200-digit signed integers. The owning Rust
RecipeBuilder tests cover rendering into arguments; this corpus does not claim to
run Podman or invent a browser route. Python float fields retain their owner's
finite IEEE754 normalization before bounds checks.
