// T-0041: syntax-check the inline <script> of every page (a stray ")" once blanked the whole console — L-0197).
// Parses only (vm.Script compiles, never runs). Usage: node tools/check-js.mjs src/brain/*.html
import { readFileSync } from "node:fs";
import vm from "node:vm";
let bad = 0;
for (const f of process.argv.slice(2)) {
  const js = [...readFileSync(f, "utf8").matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1]).join("\n")
    .replaceAll("{{OWNER_JSON}}", '"owner"');
  try { new vm.Script(js, { filename: f }); console.log(`ok   ${f}`); }
  catch (e) { bad++; console.error(`FAIL ${f}: ${e.message}\n${(e.stack || "").split("\n").slice(0, 3).join("\n")}`); }
}
process.exit(bad ? 1 : 0);
