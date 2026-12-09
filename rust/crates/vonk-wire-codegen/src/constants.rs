//! Policy numbers the agent reads from the contract, never from a copy.
use serde_json::Value;

/// Policy models whose named fields are typed integer constants in the schema.
const POLICIES: &[(&str, &str, &[&str])] = &[
    (
        "GpuClockPolicy",
        "GPU_CLOCK_POLICY",
        &["default_min_mhz", "default_max_mhz", "hard_max_mhz"],
    ),
    (
        "SwapPolicy",
        "SWAP_POLICY",
        &[
            "minimum_gib",
            "default_gib",
            "maximum_gib",
            "tolerance_mib",
            "release_headroom_gib",
            "exhausted_free_floor_gib",
            "exhausted_free_percent",
            "filling_used_percent",
        ],
    ),
    ("StoragePolicy", "STORAGE_POLICY", &["low_free_percent"]),
    (
        "FailureLogPolicy",
        "FAILURE_LOG_POLICY",
        &["log_tail_bytes", "document_bytes"],
    ),
];

/// The Rust constants for the policy values and list bounds of `schema`.
pub(super) fn render(schema: &Value) -> Result<String, String> {
    let mut constants = String::new();
    for (model, constant, names) in POLICIES {
        let policy = &schema["$defs"][model]["properties"];
        let mut fields = Vec::new();
        for name in *names {
            let value = policy[name]["const"]
                .as_u64()
                .ok_or(format!("{model}.{name} needs a typed integer constant"))?;
            fields.push(format!("{name}: {value}"));
        }
        constants.push_str(&format!(
            "pub const {constant}: {model} = {model} {{ {} }};\n",
            fields.join(",")
        ));
    }
    // Every TelemetrySample byte field shares one Pydantic bound; read it from
    // one field so the agent's plausibility check cannot drift from the contract.
    let capacity = schema["$defs"]["TelemetrySample"]["properties"]["memory_total_bytes"]["anyOf"]
        [0]["maximum"]
        .as_u64()
        .ok_or("TelemetrySample.memory_total_bytes needs an integer maximum")?;
    constants.push_str(&format!(
        "pub const MAX_TELEMETRY_CAPACITY_BYTES: u64 = {};\n",
        digit_groups(capacity)
    ));
    // The lists of reported ids (installation directories, run scopes) are
    // bounded by the wire contract; the agent's own validation and its listing
    // caps read each bound from it, never a copy.
    let inventory = schema["$defs"]["InventoryRequest"]["properties"]
        .as_object()
        .ok_or("InventoryRequest needs properties")?;
    for (field, property) in inventory {
        let list = &property["anyOf"][0];
        if list.pointer("/items/pattern").is_none() {
            continue;
        }
        let maximum = list["maxItems"]
            .as_u64()
            .ok_or("every reported id list needs a maxItems")?;
        constants.push_str(&format!(
            "/// The most {field} one inventory names (the wire limit).\npub const MAX_REPORTED_{}: usize = {maximum};\n",
            field.to_uppercase()
        ));
    }
    Ok(constants)
}

/// The decimal digits of `value` in groups of three, as `clippy::unreadable_literal` wants.
fn digit_groups(value: u64) -> String {
    let digits = value.to_string();
    let mut grouped = String::new();
    for (index, digit) in digits.chars().enumerate() {
        if index > 0 && (digits.len() - index).is_multiple_of(3) {
            grouped.push('_');
        }
        grouped.push(digit);
    }
    grouped
}
