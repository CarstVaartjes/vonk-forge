#![cfg(test)]

use serde_json::json;

use crate::render::render;
use crate::schema::prepare;

#[test]
fn only_unbounded_integer_schemas_use_the_lossless_scalar() {
    let mut free = json!({"type":"integer"});
    prepare(&mut free);
    assert_eq!(free, json!({"type":"integer","format":"vonk-integer"}));
    let mut lower_only = json!({"type":"integer","minimum":0});
    prepare(&mut lower_only);
    assert_eq!(lower_only, free);
    let mut counter = json!({"type":"integer","minimum":0,"maximum":u64::MAX});
    prepare(&mut counter);
    assert_eq!(counter, json!({"type":"integer","format":"uint64"}));
    let mut scalar = json!({"type":"integer","minimum":i64::MIN,"maximum":i64::MAX});
    prepare(&mut scalar);
    assert_eq!(scalar, json!({"type":"integer","format":"int64"}));
}

#[test]
fn byte_representation_requires_canonical_byte_bounds() {
    let mut byte = json!({"type":"integer","format":"uint8","minimum":0,"maximum":255});
    prepare(&mut byte);
    assert_eq!(byte, json!({"type":"integer","format":"uint8"}));
    let mut wide = json!({"type":"integer","format":"uint8","minimum":0,"maximum":256});
    prepare(&mut wide);
    assert_eq!(wide, json!({"type":"integer","format":"uint32"}));
    let mut signed = json!({"type":"integer","format":"uint8","minimum":-1,"maximum":255});
    prepare(&mut signed);
    assert_eq!(signed, json!({"type":"integer","format":"int64"}));
    let mut unbounded = json!({"type":"integer","format":"uint8","minimum":0});
    prepare(&mut unbounded);
    assert_eq!(unbounded, json!({"type":"integer","format":"vonk-integer"}));
}

/// The committed Rust wire is the rendering of the committed schema, so a
/// plain `cargo build` needs neither Python nor a generator run. The Python
/// side checks the schema against the Pydantic models
/// (`tests/test_generated_contracts.py`).
#[test]
fn committed_wire_code_matches_the_committed_schema() {
    let protocol = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../vonk-agent-protocol");
    let schema = protocol.join("schema/wire.json");
    let rendered = render(schema.to_str().unwrap()).unwrap();
    let committed = std::fs::read_to_string(protocol.join("src/generated.rs")).unwrap();
    assert!(
        rendered == committed,
        "src/generated.rs is stale; run scripts/dev/generate-agent-wire"
    );
}

#[test]
fn annotations_do_not_remove_identically_named_properties() {
    let mut schema = json!({"type":"object", "description":"metadata", "properties": {
        "description":{"type":"string", "maxLength":256},
        "default":{"type":"boolean"}, "title":{"type":"string"}, "not":{"type":"integer"}
    },"required":["description","default","title","not"]});
    prepare(&mut schema);
    assert!(schema.get("description").is_none());
    assert_eq!(schema["properties"]["description"]["type"], "string");
    assert_eq!(schema["properties"]["default"]["type"], "boolean");
    assert_eq!(schema["properties"]["title"]["type"], "string");
    assert_eq!(schema["properties"]["not"]["type"], "integer");
}

#[test]
fn a_constraint_rust_does_not_honour_fails_rendering() {
    for (field, keyword) in [
        (json!({"type":"string","format":"email"}), "format"),
        (
            json!({"type":"array","items":{"type":"integer"},"uniqueItems":true}),
            "uniqueItems",
        ),
        (
            json!({"type":"object","propertyNames":{"pattern":"^a"}}),
            "propertyNames",
        ),
    ] {
        let schema = json!({"$defs": {"Model": {
            "type": "object",
            "properties": {"field": field},
            "required": ["field"],
        }}});
        let path =
            std::env::temp_dir().join(format!("vonk-wire-{}-{keyword}.json", std::process::id()));
        std::fs::write(&path, schema.to_string()).unwrap();
        let error = render(path.to_str().unwrap()).unwrap_err().to_string();
        std::fs::remove_file(&path).unwrap();
        assert!(error.starts_with(path.to_str().unwrap()), "{error}");
        assert!(
            error.contains(&format!("#/$defs/Model/properties/field/{keyword}")),
            "{error}"
        );
    }
}

/// Render the committed schema with one extra model holding `field` (the
/// policy constants need the real contract around it).
fn render_model(name: &str, field: &serde_json::Value, required: bool) -> Result<String, String> {
    let committed = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../vonk-agent-protocol/schema/wire.json");
    let mut schema: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(committed).unwrap()).unwrap();
    schema["$defs"]["Model"] = json!({
        "type": "object",
        "additionalProperties": false,
        "properties": {"field": field},
        "required": if required { json!(["field"]) } else { json!([]) },
    });
    let path = std::env::temp_dir().join(format!("vonk-wire-{}-{name}.json", std::process::id()));
    std::fs::write(&path, schema.to_string()).unwrap();
    let rendered = render(path.to_str().unwrap()).map_err(|error| error.to_string());
    std::fs::remove_file(&path).unwrap();
    rendered
}

#[test]
fn a_constraint_no_bound_type_can_carry_fails_rendering() {
    for (name, field, keyword) in [
        ("bool", json!({"type": "boolean", "minimum": 1}), "minimum"),
        (
            "union",
            json!({"anyOf": [{"type": "string"}, {"type": "integer"}], "format": "date-time"}),
            "format",
        ),
        (
            "nullable-union",
            json!({"anyOf": [{"type": "string"}, {"type": "integer"}, {"type": "null"}],
                   "maxLength": 3, "default": null}),
            "maxLength",
        ),
        (
            "ref",
            json!({"$ref": "#/$defs/AgentOperation", "maxLength": 3}),
            "maxLength",
        ),
        (
            "nullable-ref",
            json!({"anyOf": [{"$ref": "#/$defs/AgentOperation"}, {"type": "null"}],
                   "maxLength": 3, "default": null}),
            "maxLength",
        ),
    ] {
        let required = !name.starts_with("nullable");
        let error = render_model(name, &field, required).unwrap_err();
        assert!(
            error.contains(&format!("#/$defs/Model/properties/field/{keyword}")),
            "{error}"
        );
    }
}

#[test]
fn a_constraint_beside_a_nullable_any_of_binds_its_value() {
    // `RecipeStartPayload.start_deadline`: lexical text whose `format` sits
    // beside `anyOf`, not inside the string branch.
    let rendered = render_model(
        "deadline",
        &json!({"anyOf": [{"type": "string"}, {"type": "null"}],
               "format": "date-time", "default": null, "x-vonk-source-type": "string"}),
        false,
    )
    .unwrap();
    let model = rendered
        .split("pub struct Model {")
        .nth(1)
        .and_then(|rest| rest.split("\n}\n").next())
        .unwrap();
    let rule = model
        .split("wire::Text<")
        .nth(1)
        .and_then(|rest| rest.split(',').next())
        .expect("the field decodes through a text bound");
    let holds = rendered
        .split(&format!("impl wire::TextRule for {rule} "))
        .nth(1)
        .and_then(|rest| rest.split("\n}\n").next())
        .unwrap();
    assert!(holds.contains("is_rfc3339(value)"));
}
