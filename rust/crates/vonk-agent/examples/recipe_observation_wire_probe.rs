//! Linux production wire probe. `persist-binding` exercises OCI start
//! persistence and retained inspection planning; `serialize` uses the exact
//! client envelope factory used by `AgentHttpClient`.

use std::fs;
use std::io::{self, BufRead};
use std::time::{Duration, Instant};
use vonk_agent_protocol::store_retention::{DataRoot, StoreRoot};

use chrono::{DateTime, Utc};
use serde::Deserialize;
use vonk_agent::client::{ExactRecipeRunObservation, build_exact_recipe_run_observations};
use vonk_agent::executor::recipe_start_result;
use vonk_agent::oci::{OciRuntime, RecipeRunStartIdentity};
use vonk_agent::process::{ProcessError, ProcessOutput, ProcessRunner, Program};
use vonk_agent::workloads::CompiledExecutionPlan;
use vonk_agent_protocol::{RecipeStartRequest, parse_strict};

struct NoProcess;

impl ProcessRunner for NoProcess {
    fn run(
        &self,
        _program: Program,
        _arguments: &[String],
        _timeout: Duration,
    ) -> Result<ProcessOutput, ProcessError> {
        Ok(ProcessOutput {
            exit_code: None,
            success: true,
            stdout: Vec::new(),
            stderr: Vec::new(),
        })
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PersistBindingInput {
    request: RecipeStartRequest,
    data_root: std::path::PathBuf,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SerializeInput {
    observed_at: DateTime<Utc>,
    runs: Vec<ExactRecipeRunObservation>,
}

#[expect(
    clippy::needless_pass_by_value,
    reason = "the call takes ownership at this boundary; the caller's value is consumed"
)]
fn persist_binding(
    input: PersistBindingInput,
) -> Result<serde_json::Value, Box<dyn std::error::Error>> {
    let spec: CompiledExecutionPlan = input.request.compiled_execution_plan.clone();
    let placement = spec.runtime.placement.clone();
    let run_generation = input.request.run_generation;
    fs::create_dir_all(&input.data_root)?;
    let installation = input
        .data_root
        .join("installations")
        .join(input.request.installation_id.to_string());
    fs::create_dir_all(&installation)?;
    fs::write(installation.join("spec.json"), serde_json::to_vec(&spec)?)?;
    fs::write(
        installation.join("recipe-content.sha256"),
        input.request.recipe_content_sha256(),
    )?;
    let identity = RecipeRunStartIdentity { run_generation };
    let runner = NoProcess;
    let runtime = OciRuntime {
        runner: &runner,
        data_root: &DataRoot::new(StoreRoot::Agent, input.data_root),
    };
    let start_plan = if matches!(
        input.request.phase,
        Some(vonk_agent_protocol::RecipeStartPhase::CollectiveReadiness)
    ) {
        runtime.prepare_retained_start_with_inspection_identity(
            &spec,
            &input.request.installation_id.to_string(),
            &input.request.run_id.to_string(),
            &placement,
            &identity,
        )?
    } else {
        runtime.prepare_start_with_inspection_identity(
            &spec,
            &input.request.installation_id.to_string(),
            &input.request.run_id.to_string(),
            &placement,
            &identity,
        )?
    };
    let _ = start_plan;
    let evidence = recipe_start_result(&input.request);
    let binding = runtime
        .recipe_run_inspection_plans(Instant::now() + Duration::from_secs(30))?
        .into_iter()
        .find(|plan| plan.run_id == input.request.run_id)
        .map(|plan| {
            serde_json::json!({
                "run_id": plan.run_id,
                "run_generation": plan.run_generation,
                "endpoint_owner": plan.endpoint_address.is_some(),
            })
        })
        .ok_or_else(|| "persisted run was not planned for observation".to_owned())?;
    Ok(serde_json::json!({"binding": binding, "evidence": evidence}))
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mode = std::env::args()
        .nth(1)
        .unwrap_or_else(|| "parse".to_owned());
    for line in io::stdin().lock().lines() {
        let line = line?;
        if line.trim().is_empty() {
            continue;
        }
        match mode.as_str() {
            "persist-binding" => println!(
                "{}",
                serde_json::to_string(&persist_binding(serde_json::from_str(&line)?)?)?
            ),
            "serialize" => {
                let input: SerializeInput = serde_json::from_str(&line)?;
                let envelope = build_exact_recipe_run_observations(input.observed_at, &input.runs)?;
                println!("{}", serde_json::to_string(&envelope)?);
            }
            "parse" => {
                let observation = parse_strict::<ExactRecipeRunObservation>(line.as_bytes())?;
                println!("{}", serde_json::to_string(&observation)?);
            }
            _ => return Err("unknown recipe observation probe mode".into()),
        }
    }
    Ok(())
}
