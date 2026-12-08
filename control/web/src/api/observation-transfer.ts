import type { components } from "./generated";
import { ContractViolation } from "./errors";

type Record = components["schemas"]["ObservationTransferRecord"];
type ErrorReason =
  Extract<Record, { reason_code: unknown }> extends { reason_code: infer Reason } ? Reason : never;
export class ObservationUnavailable extends Error {
  readonly reason_code: ErrorReason;
  readonly detail: string;
  constructor(reason_code: ErrorReason, detail: string) {
    super(`${reason_code}: ${detail}`);
    this.reason_code = reason_code;
    this.detail = detail;
    this.name = "ObservationUnavailable";
  }
}
const MEDIA = "application/x-vonk-observation+ndjson";

/** Reassemble one transfer: start, ordered base64 chunks, then a complete record with the digest. */
export async function readObservationTransfer(response: Response, path: string): Promise<unknown> {
  const invalid = () => new ContractViolation("GET", path, response.status);
  const parse = (text: string): unknown => {
    try {
      return JSON.parse(text);
    } catch {
      throw invalid();
    }
  };
  if (
    response.status !== 200 ||
    response.headers.get("content-type")?.split(";")[0]?.trim() !== MEDIA ||
    !response.body
  )
    throw invalid();
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });
  let pending: Uint8Array[] = [];
  let pendingBytes = 0;
  let transferId: string | undefined;
  let ordinal = 0n;
  let bytes = 0n;
  let complete: Extract<Record, { type: "complete" }> | undefined;
  const fragments: ArrayBuffer[] = [];
  function record(parts: Uint8Array[], size: number): void {
    if (complete) throw invalid();
    const line = new Uint8Array(size);
    let offset = 0;
    for (const part of parts) {
      line.set(part, offset);
      offset += part.byteLength;
    }
    const value = parse(decoder.decode(line)) as Record;
    if (!transferId) {
      if (
        value.type !== "start" ||
        value.resource !== (path === "/api/fleet" ? "fleet" : "platform")
      )
        throw invalid();
      transferId = value.transfer_id;
      return;
    }
    if (value.transfer_id !== transferId) throw invalid();
    if (value.type === "chunk") {
      if (BigInt(value.ordinal) !== ordinal) throw invalid();
      const binary = atob(value.data);
      // The schema owns canonical base64; this check also fences host decoders.
      if (btoa(binary) !== value.data || binary.length === 0) throw invalid();
      const fragment = Uint8Array.from(binary, (character) => character.charCodeAt(0));
      fragments.push(fragment.buffer);
      ordinal += 1n;
      bytes += BigInt(fragment.byteLength);
    } else if (value.type === "complete") {
      if (BigInt(value.chunks) !== ordinal || BigInt(value.bytes) !== bytes) throw invalid();
      complete = value;
    } else if (value.type === "error")
      throw new ObservationUnavailable(value.reason_code, value.detail);
    else throw invalid();
  }
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      let start = 0;
      for (let index = 0; index < value.byteLength; index += 1) {
        if (value[index] !== 10) continue;
        const part = value.subarray(start, index);
        pending.push(part);
        record(pending, pendingBytes + part.byteLength);
        pending = [];
        pendingBytes = 0;
        start = index + 1;
      }
      const tail = value.subarray(start);
      if (tail.byteLength) {
        pending.push(tail.slice());
        pendingBytes += tail.byteLength;
      }
    }
    if (pendingBytes || !complete) throw invalid();
    const blob = new Blob(fragments);
    const buffer = await blob.arrayBuffer();
    const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", buffer));
    const hex = Array.from(digest, (byte) => byte.toString(16).padStart(2, "0")).join("");
    if (hex !== complete.sha256) throw invalid();
    return parse(decoder.decode(buffer));
  } catch (cause) {
    try {
      await reader.cancel();
    } catch {
      /* Preserve the owning failure. */
    }
    throw cause;
  } finally {
    reader.releaseLock();
  }
}
