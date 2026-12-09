//! Typed, bounded runtime preflight evidence. The request contains no commands.
pub use crate::generated::{
    RuntimePreflightFinding, RuntimePreflightFindingCode,
    RuntimePreflightFindingStatus as RuntimePreflightStatus, RuntimePreflightRequest,
    RuntimePreflightResult,
};
use crate::{ProtocolError, validate_generated};

impl RuntimePreflightResult {
    pub fn validate(&self) -> Result<(), ProtocolError> {
        // Field bounds are the generated contract's; the code set is closed here.
        if validate_generated(self).is_err()
            || self.findings.iter().enumerate().any(|(index, value)| {
                value.code.parse::<RuntimePreflightFindingCode>().is_err()
                    || self.findings[..index]
                        .iter()
                        .any(|old| old.capability == value.capability)
            })
        {
            return Err(ProtocolError::Identity("runtime preflight result"));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests;
