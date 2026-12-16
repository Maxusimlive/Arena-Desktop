// ESM shim over the vendored CommonJS zod (v3) build that the official Arena
// desktop bundle uses. Modules extracted from the bundle reference the zod
// namespace as `zod_1` / `external_exports`; here it is one import.
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const zod = require("./zod/index.cjs");

export const z = zod.z;
export const ZodIssueCode = zod.ZodIssueCode;
export default zod;
