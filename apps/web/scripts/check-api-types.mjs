import { spawnSync } from "node:child_process";
import { resolve } from "node:path";

const result = spawnSync(
  process.execPath,
  [
    "--require",
    resolve("../../scripts/deny_node_network.cjs"),
    resolve("node_modules/openapi-typescript/bin/cli.js"),
    "../../schemas/http/openapi.v1.json",
    "--output",
    "lib/api/openapi.generated.ts",
    "--alphabetize",
    "--check",
  ],
  { stdio: "inherit" },
);
process.exitCode = result.status ?? 1;
