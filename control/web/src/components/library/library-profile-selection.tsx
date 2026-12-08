import { ContractViolation } from "../../api/errors";
import { ProfileDocumentState } from "../../api/vocabulary.generated";
import { readableProfile } from "../../api/types";
import type { FleetProfileNumber, FleetProfileRead } from "../../api/types";

/** A profile number the Controller accepts (`/api/profile/{number}`: 1 to 2^31-1), else a ContractViolation. */
export function profileNumber(value: number, method: "GET" | "PUT"): FleetProfileNumber {
  if (!Number.isSafeInteger(value) || value < 1 || value > 2147483647)
    throw new ContractViolation(method, `/api/profile/${value}`, 0);
  return value;
}

const requestedProfile = (): FleetProfileNumber | undefined => {
  const token = new URLSearchParams(location.search).get("profile");
  if (!token || !/^[1-9][0-9]*$/.test(token)) return undefined;
  return profileNumber(Number(token), "GET");
};
export const sameNumber = (left: number, right: number | undefined) =>
  right !== undefined && left === right;

/** The profile the page opens on: the requested one, else the loaded one, else the first. */
export function openingProfile(profiles: FleetProfileRead[]) {
  const requested = requestedProfile();
  const readable = profiles.filter(readableProfile);
  return (
    readable.find((profile) => sameNumber(profile.number, requested)) ??
    readable.find((profile) => profile.status === ProfileDocumentState.LOADED) ??
    readable[0]
  );
}

/** The list pins the loaded profile on top, then orders by number. */
export const loadedFirst = (left: FleetProfileRead, right: FleetProfileRead) =>
  Number(right.status === ProfileDocumentState.LOADED) -
    Number(left.status === ProfileDocumentState.LOADED) || left.number - right.number;

/** The profile state shown to people: the Controller's word, spaces for hyphens. */
export const profileStateLabel = (status: string | undefined) =>
  status?.replaceAll("-", " ") ?? "Status unavailable";
