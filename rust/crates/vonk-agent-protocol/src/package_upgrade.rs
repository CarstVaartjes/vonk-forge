pub use crate::generated::{
    PackageActivationPhase, PackageActivationReceipt, PackageRollbackAuthority,
    PackageRollbackSource,
};

impl PackageRollbackAuthority {
    pub fn valid(&self) -> bool {
        let hex = |value: &str, length| {
            value.len() == length
                && value
                    .bytes()
                    .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
        };
        hex(&self.source.package_sha256, 64)
            && hex(&self.source.package_signature, 128)
            && hex(&self.source.binary_sha256, 64)
            && hex(&self.source.helper_sha256, 64)
            && hex(&self.attempt_nonce, 64)
            && self.activation_deadline > 0
            && self
                .source
                .package_version
                .as_bytes()
                .first()
                .is_some_and(u8::is_ascii_alphanumeric)
            && self.source.package_version.len() <= 128
            && self
                .source
                .package_version
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b".+~:-".contains(&c))
    }
}

impl PackageActivationReceipt {
    /// The receipt's own rule, its order. Field bounds are the generated
    /// contract's: decoding holds a read receipt to them, and the helper
    /// round-trips the receipt it builds.
    pub fn validate(&self) -> Result<(), String> {
        if self.updated_at < self.created_at {
            return Err("invalid package activation receipt".into());
        }
        Ok(())
    }
}
