//! Typed, bounded runtime preflight evidence. The request contains no commands.
use crate::ProtocolError;
pub use crate::generated::{
    RuntimePreflightFinding, RuntimePreflightFindingCode,
    RuntimePreflightFindingStatus as RuntimePreflightStatus, RuntimePreflightRequest,
    RuntimePreflightResult,
};

impl RuntimePreflightResult {
    pub fn validate(&self) -> Result<(), ProtocolError> {
        // The result's own rules: a closed code set and one finding per
        // capability. Field bounds are the generated contract's: decoding holds
        // a read result to them, and the agent round-trips the result it builds.
        if self.findings.iter().enumerate().any(|(index, value)| {
            value.code.parse::<RuntimePreflightFindingCode>().is_err()
                || self.findings[..index]
                    .iter()
                    .any(|old| old.capability == value.capability)
        }) {
            return Err(ProtocolError::Identity("runtime preflight result"));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests;
