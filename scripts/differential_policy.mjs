// Evaluate the same generated cases through the public JavaScript SDK.
import { readFileSync, writeFileSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { CelPolicyEngine, PolicyBundle, PolicyError, lintClause } from "../js/src/policy.js";

const quiet = { info() {}, warn() {}, error() {} };
const cases = JSON.parse(readFileSync(0, "utf8"));
const directory = mkdtempSync(join(tmpdir(), "warrant-policy-diff-"));
const file = join(directory, "policy.json");
try {
  const results = [];
  for (const c of cases) {
    writeFileSync(file, JSON.stringify({ policy_id: "DIFF", version: "1", classes: ["t.run"], fail_mode: "escalate", default: "deny", clauses: [{ id: "x", when: c.when, result: "allow" }] }));
    let result;
    try {
      const verdict = new CelPolicyEngine(await PolicyBundle.load(file, { logger: quiet }), { logger: quiet }).evaluate("t.run", c.inputs);
      result = verdict.flagged ? "error" : verdict.result === "allow";
    } catch (err) {
      if (!(err instanceof PolicyError)) throw err;
      result = "error";
    }
    results.push({ result, lint: lintClause(c.when).length > 0 });
  }
  console.log(JSON.stringify(results));
} finally {
  rmSync(directory, { recursive: true, force: true });
}
