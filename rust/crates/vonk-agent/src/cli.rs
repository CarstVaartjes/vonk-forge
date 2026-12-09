//! The command line: the `vonk-agent` subcommands and their dispatch.

use std::{
    io::{self, Read},
    path::{Path, PathBuf},
    time::Duration,
};

use clap::{Parser, Subcommand};
use url::Url;
use vonk_agent::{
    config::{AgentConfig, DEFAULT_CONFIG_PATH, POLL_MAX_SECONDS, POLL_MIN_SECONDS},
    inventory::InventoryCollector,
    pair::{collect_evidence, pair},
    process::SystemProcessRunner,
    readiness::verify_current,
    self_test,
};

use crate::{
    daemon::run_agent,
    monitor,
    shutdown::{jittered_backoff, supervise_sessions},
};
#[derive(Parser)]
#[command(
    name = "vonk-agent",
    version = env!("VONK_AGENT_SEMANTIC_VERSION"),
    about = "Vonk Forge outbound agent"
)]
struct Cli {
    #[arg(long, default_value = DEFAULT_CONFIG_PATH)]
    config: PathBuf,
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    Run,
    /// The Spark monitor that `vonk-forge-monitor.service` runs.
    Monitor,
    SelfTest,
    #[command(hide = true)]
    CollectInventory {
        #[arg(long)]
        store_path: PathBuf,
        #[arg(long)]
        fabric_address: Option<std::net::IpAddr>,
        #[arg(long)]
        fabric_bandwidth_mbps: Option<u64>,
    },
    VerifyReadiness {
        #[arg(long, default_value = "/run/vonk-forge-agent/readiness.json")]
        receipt: PathBuf,
        #[arg(long)]
        pid: u32,
        #[arg(long, default_value_t = 90)]
        max_age_seconds: u64,
    },
    Pair {
        #[arg(long)]
        enrollment: Url,
        #[arg(long)]
        ca_sha256: String,
        #[arg(long, default_value_t = false)]
        token_stdin: bool,
    },
}

pub(super) async fn agent_main() -> Result<(), Box<dyn std::error::Error>> {
    let cli = Cli::parse();
    match cli.command {
        Command::Run => {
            supervise_sessions(
                || async {
                    let config = AgentConfig::load(&cli.config)?;
                    run_agent(&config).await
                },
                |failures| jittered_backoff(failures, POLL_MIN_SECONDS, POLL_MAX_SECONDS),
            )
            .await?;
        }
        Command::Monitor => monitor::run(&cli.config).await?,
        Command::CollectInventory {
            store_path,
            fabric_address,
            fabric_bandwidth_mbps,
        } => {
            use std::io::Write;
            let inventory = InventoryCollector {
                runner: &SystemProcessRunner,
                meminfo_path: Path::new("/proc/meminfo"),
                store_path: &vonk_agent_protocol::store_retention::DataRoot::new(
                    vonk_agent_protocol::store_retention::StoreRoot::Agent,
                    store_path,
                ),
                egress_binary_path: Path::new("/usr/lib/vonk-forge/vonk-build-egress"),
                fabric_address,
                fabric_bandwidth_mbps,
            }
            .collect()?;
            let request = inventory.to_request(chrono::Utc::now().into());
            let bytes = vonk_agent_protocol::canonical_json(&request)?;
            io::stdout().write_all(&bytes)?;
        }
        Command::SelfTest => {
            let config = AgentConfig::load(&cli.config)?;
            let identity = self_test::run(
                &config,
                &std::env::current_exe()?,
                Path::new("/run/vonk-forge-agent"),
            )?;
            println!("{}", serde_json::to_string(&identity)?);
        }
        Command::VerifyReadiness {
            receipt,
            pid,
            max_age_seconds,
        } => {
            let config = AgentConfig::load(&cli.config)?;
            let identity = self_test::run(
                &config,
                &std::env::current_exe()?,
                Path::new("/run/vonk-forge-agent"),
            )?;
            verify_current(
                &receipt,
                &identity,
                pid,
                Duration::from_secs(max_age_seconds),
            )?;
        }
        Command::Pair {
            enrollment,
            ca_sha256,
            token_stdin,
        } => {
            if !token_stdin {
                return Err("pairing token must be supplied through --token-stdin".into());
            }
            let mut token = String::new();
            io::stdin().take(4096).read_to_string(&mut token)?;
            pair_agent(
                &AgentConfig::load(&cli.config)?,
                &enrollment,
                token.trim(),
                &ca_sha256,
            )
            .await?;
        }
    }
    Ok(())
}

async fn pair_agent(
    config: &AgentConfig,
    enrollment: &Url,
    token: &str,
    ca_sha256: &str,
) -> Result<(), Box<dyn std::error::Error>> {
    let executable = std::env::current_exe()?;
    let evidence = collect_evidence(&executable)?;
    pair(config, enrollment, token, ca_sha256, evidence).await?;
    println!("paired {}", config.node_id);
    Ok(())
}
