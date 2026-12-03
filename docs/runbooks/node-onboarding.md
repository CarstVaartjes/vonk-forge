# Add a Spark

1. Open Vonk Forge in the browser and choose **Enroll Spark** on the Overview
   page to create a one-use grant.
2. Copy the generated command from that grant and run it on the Spark. For a
   private NAS it includes the reserved LAN address, for example:

   ```sh
   curl -fsSL https://install.vonkforge.ai/spark | VONK_CONTROLLER_ADDRESS=<CONTROLLER_LAN_IP> VONK_ENROLLMENT_URL=https://enroll.example.test VONK_CONTROLLER_CA_SHA256=<fingerprint> sh -s -- --enroll
   ```

3. Enter the one-use pairing token. The generated command supplies the NAS
   address, enrollment endpoint and CA fingerprint, and the installer detects
   the Spark's management and fabric addresses and its peer's fabric address
   (it asks only when detection is ambiguous). Service ports and 200 Gbit/s
   fabric bandwidth are fixed. The firewall admits the Spark's whole fabric
   subnet, so that subnet must contain only Sparks
   ([topologies](fabric.md#fabric-subnet-and-topologies)). The token authorizes that enrollment and is
   exchanged directly for the Spark identity.

The command finishes only after the direct Rust agent is paired, running, and
verified. It preserves the TLS hostnames and creates the required NAS LAN
hostname mapping itself. Do not install Tailscale or edit DNS or `/etc/hosts`
manually on the Spark. The installer writes and starts the required firewall,
package-helper, and agent configuration itself. For a later package-only upgrade,
rerun the channel command without `--enroll`. Routine operation is outbound mTLS
and never uses SSH.

Repeat this flow independently for every Spark; the product has no fixed fleet
size or repository-owned node list.

## Re-enroll an installed Spark

Use **Re-enroll** on the Spark's page (Settings tab) when the controller
database was restored, when an installed Spark's certificate expired after it could not rotate,
or when a stale staged generation needs replacement. Run the
generated command; it uses the NAS installation's own publication channel and
the same generic `--enroll` command shape as a new Spark (step 2 above).

The re-enrollment flow preserves the locally generated node ID, replaces its
controller certificate atomically, retires stale local rotation pointers, clears
systemd's failed-start limit, and verifies sustained readiness. When the node row
still exists, start the flow from that node's details so the grant is bound to
its ID. After a complete controller database reset, use **Enroll Spark** on the
Overview page;
the grant is then bound to the node ID in the Spark's signed CSR. Do not rename
credential files, edit `setup-state`, or manually restart the service.
If readiness fails after certificate replacement, rerun the channel command
without `--enroll`: the setup marker remains in recovery state and the
installer repairs the service without asking for another pairing token.

## Forensic identity evidence

When rotation replaces a non-selected credential generation with different
material, the agent retains the replaced directory under the private
`credentials/retired-generations/` directory. These archives are never selected
as an active or staged identity, retain the credential directory/file permissions
(`0700`/`0600`), and are limited to the four most recent replacements. Older
archives are pruned automatically when a new replacement is recorded.

The archives contain sensitive key and certificate material. Collect them only
through the existing protected diagnostic and backup process; never copy an
archive back into the active credential namespace or treat it as a usable
identity.
