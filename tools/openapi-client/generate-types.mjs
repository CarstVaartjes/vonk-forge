/** Canonical OpenAPI -> the browser's compile-time DTO types (generated.d.ts). */
import fs from "node:fs";
import crypto from "node:crypto";
import {fileURLToPath} from "node:url";
import path from "node:path";
import openapiTS, {astToString} from "openapi-typescript";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../..");
const input = process.argv[2] ?? path.join(root, "control/openapi.json");
const output = process.argv[3] ?? path.join(root, "control/web/src/api/generated.d.ts");
const raw = fs.readFileSync(input, "utf8");
const provenance = `// Generated from canonical OpenAPI SHA256 ${crypto.createHash("sha256").update(raw).digest("hex")}. Do not edit.\n`;
const ast = await openapiTS(JSON.parse(raw), {defaultNonNullable: false});
fs.writeFileSync(output, provenance + astToString(ast));
