import { useCallback, useRef, useState } from "react";
import type { ControlApi, EnrollmentGrantResponse, EnrollmentGrantStatus } from "../../api/types";
import { usePolling } from "../../hooks/use-polling";
import { safeErrorText } from "../../lib/formatting";
import { ConfirmDialog } from "./confirm-dialog";
import { CopyButton, Time } from "./primitives";
import { useToast } from "./toast";

function shellQuote(value: string): string {
  return `'${value.replaceAll("'", "'\\''")}'`;
}

export function enrollmentCommand(grant: EnrollmentGrantResponse): string {
  return `curl -fsSL ${grant.installer_url} | ${grant.controller_address ? `VONK_CONTROLLER_ADDRESS=${shellQuote(grant.controller_address)} ` : ""}VONK_ENROLLMENT_URL=${shellQuote(grant.enrollment_endpoint)} VONK_CONTROLLER_CA_SHA256=${shellQuote(grant.ca_fingerprint)} sh -s -- --enroll`;
}

/** One-use grant: install command, pairing token (shown once), live status, revoke. */
export function EnrollmentGrant({
  api,
  grant,
}: {
  api: ControlApi;
  grant: EnrollmentGrantResponse;
}) {
  const [status, setStatus] = useState<EnrollmentGrantStatus | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const toast = useToast();
  const command = enrollmentCommand(grant);
  const open = !status || status.state === "pending";

  // A revoke supersedes any status read already out, so an older "pending" never reopens the grant.
  const revokes = useRef(0);
  const poll = useCallback(
    (signal: AbortSignal) => {
      const seen = revokes.current;
      return api.enrollmentStatus(grant.id, signal).then(
        (next) => {
          if (revokes.current === seen) setStatus(next);
        },
        () => undefined,
      );
    },
    [api, grant.id],
  );
  usePolling(poll, 5000, { enabled: open });

  async function revoke() {
    setBusy(true);
    try {
      const revoked = await api.revokeEnrollment(grant.id);
      revokes.current++;
      setStatus(revoked);
      toast.success("Enrollment grant revoked.");
    } catch (failure) {
      toast.error(
        safeErrorText(failure instanceof Error ? failure.message : "Could not revoke the grant"),
      );
    } finally {
      setBusy(false);
      setConfirming(false);
    }
  }

  return (
    <div className="fleet-enrollment-result">
      <p>
        <strong>Grant expires:</strong> <Time value={grant.expires_at} />
      </p>
      <p>Run this command on the Spark. The installer will ask for the one-use pairing token.</p>
      <pre>
        <code>{command}</code>
      </pre>
      <CopyButton label="command" value={command} />
      <p>
        <label htmlFor={`grant-token-${grant.id}`}>One-use pairing token</label>
      </p>
      <input
        id={`grant-token-${grant.id}`}
        readOnly
        value={grant.token}
        aria-label="One-use pairing token"
      />
      <CopyButton label="pairing token" value={grant.token} />
      <p role="status" data-grant-state={status?.state ?? "unknown"}>
        <strong>Grant status:</strong> {status?.state ?? "checking…"}
        {status?.state === "consumed" && status.display_name ? ` by ${status.display_name}` : ""}
      </p>
      {open && !confirming && (
        <button type="button" className="button secondary" onClick={() => setConfirming(true)}>
          Revoke grant
        </button>
      )}
      {confirming && (
        <ConfirmDialog
          title="Revoke this grant?"
          consequence="The pairing token stops working. A Spark that has not enrolled yet cannot use it."
          confirmLabel="Revoke grant"
          command={`vonkctl fleet enrollment revoke ${grant.id} --yes`}
          busy={busy}
          onConfirm={() => void revoke()}
          onCancel={() => setConfirming(false)}
        />
      )}
    </div>
  );
}
