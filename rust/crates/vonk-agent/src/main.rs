//! The `vonk-agent` binary: the declarations of its modules and `main`.

use cli::agent_main;

mod certificate_rotation_loop;
mod claim_lane;
mod cli;
mod daemon;
mod inventory_lane;
mod monitor;
mod run_observation;
mod shutdown;

#[tokio::main(flavor = "multi_thread", worker_threads = 2)]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    agent_main()
        .await
        .inspect_err(|error| eprintln!("vonk-agent: {error}"))
}

#[cfg(test)]
#[path = "main_tests.rs"]
mod tests;
