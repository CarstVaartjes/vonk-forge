use super::Host;
use super::units::SYSTEMCTL;

pub(super) const USER: &str = "vonk-agent";
const PASSWD: &str = "/etc/passwd";
const GROUP: &str = "/etc/group";
const LINGER: &str = "/var/lib/systemd/linger/vonk-agent";

/// The account's numeric identity.
pub(super) struct Ids {
    pub uid: u32,
    pub gid: u32,
}

/// The id in field three of the first `/etc/passwd` or `/etc/group` line for
/// `name`.
fn lookup(table: &str, name: &str) -> Option<u32> {
    table.lines().find_map(|line| {
        let mut fields = line.split(':');
        (fields.next() == Some(name))
            .then(|| fields.nth(1)?.parse().ok())
            .flatten()
    })
}

pub(super) fn ids(host: &impl Host) -> Option<Ids> {
    Some(Ids {
        uid: lookup(&host.read(PASSWD).ok()?, USER)?,
        gid: lookup(&host.read(GROUP).ok()?, USER)?,
    })
}

/// A killed agent user manager takes `/run/user/<uid>` with it, and recipe
/// builds (`systemd-run --user`, the session bus) stay down until it returns.
/// The stock `user@` unit never restarts. `OOMScoreAdjust` is left alone: it
/// applies only on restart, which would kill builds in flight.
const USER_MANAGER_DROPIN: &str = "[Service]\nRestart=on-failure\nRestartSec=5s\n";

pub(super) fn user_manager_dropin_dir(uid: u32) -> String {
    format!("/etc/systemd/system/user@{uid}.service.d")
}

pub(super) fn user_manager_dropin(uid: u32) -> String {
    format!("{}/vonk-forge.conf", user_manager_dropin_dir(uid))
}

/// Converge the drop-in; reload systemd only when it changed.
fn ensure_user_manager_restart(host: &mut impl Host, uid: u32) -> Result<(), String> {
    let path = user_manager_dropin(uid);
    if host
        .read(&path)
        .is_ok_and(|text| text == USER_MANAGER_DROPIN)
    {
        return Ok(());
    }
    let directory = user_manager_dropin_dir(uid);
    if host.lstat(&directory).is_none() {
        host.make_dir(&directory, 0, 0, 0o755)?;
    }
    host.write_file(&path, USER_MANAGER_DROPIN, 0, 0, 0o644)?;
    if host.systemd_live() {
        host.run(SYSTEMCTL, &["--system", "daemon-reload"])?;
    }
    Ok(())
}

/// Remove the drop-in and its directory; best effort, never fails removal.
pub(super) fn remove_user_manager_restart(host: &mut impl Host, uid: u32) {
    for path in [user_manager_dropin(uid), user_manager_dropin_dir(uid)] {
        if host.lstat(&path).is_some()
            && let Err(error) = host.remove(&path)
        {
            eprintln!("vonk-forge-agent: {error}");
        }
    }
}

/// The system group and user, the linger the rootless Podman manager needs and
/// the restart policy of that manager.
pub(super) fn ensure(host: &mut impl Host) -> Result<Ids, String> {
    if lookup(&host.read(GROUP)?, USER).is_none() {
        host.run("/usr/sbin/addgroup", &["--system", USER])?;
    }
    if lookup(&host.read(PASSWD)?, USER).is_none() {
        host.run(
            "/usr/sbin/adduser",
            &[
                "--system",
                "--ingroup",
                USER,
                "--home",
                "/var/lib/vonk-forge-agent",
                "--no-create-home",
                "--shell",
                "/usr/sbin/nologin",
                USER,
            ],
        )?;
    }
    if host.lstat(LINGER).is_none() {
        host.run("/usr/bin/loginctl", &["enable-linger", USER])?;
    }
    let ids = ids(host).ok_or_else(|| format!("account {USER} is missing after creation"))?;
    ensure_user_manager_restart(host, ids.uid)?;
    Ok(ids)
}
