// node --test tools/live-check/  (report.mjs)
import assert from "node:assert/strict";
import { mkdtempSync, readdirSync, readFileSync, symlinkSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { summaryMarkdown, writeArtifact } from "./report.mjs";

const run = { at: "2026-12-24T00:00:00Z", base: "https://baler.example.com", sha: "a".repeat(40), role: "viewer", phase: "cold" };
const summary = (checks, requests = {}) => summaryMarkdown({ run, checks, findings: [], actions: [], requests, blocked: [], ran: new Set() });
// A table row's cells: split on the pipes a Markdown renderer would take as separators (the unescaped ones).
const cells = (row) => {
  const out = [""];
  for (let i = 0; i < row.length; i++) {
    if (row[i] === "\\") out[out.length - 1] += row[i] + (row[++i] ?? "");
    else if (row[i] === "|") out.push("");
    else out[out.length - 1] += row[i];
  }
  return out.slice(1, -1).map((c) => c.trim());
};

test("summaryMarkdown: a pipe, a backslash or a newline in a value stays inside its cell", () => {
  const detail = "path C:\\ | a\\|b\r\nnext \\";
  const md = summary([{ module: "edges", name: "n|1", status: "fail", value: "v\\", budget: "b", detail }], { "GET /a|b\\": 2 });
  const row = md.split("\n").find((l) => l.startsWith("| edges"));
  assert.deepEqual(cells(row), ["edges", "n\\|1", "**FAIL**", "v\\\\", "b", "path C:\\\\ \\| a\\\\\\|b next \\\\"]);
  assert.deepEqual(cells(md.split("\n").find((l) => l.startsWith("| GET"))), ["GET /a\\|b\\\\", "2"]);
});

test("writeArtifact: phases collect in one document, an unreadable one starts over, nothing is left beside it", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "live-check-report-test-"));
  const file = path.join(dir, "live-verify.json");
  writeArtifact(file, "cold", { run, n: 1 });
  const doc = writeArtifact(file, "warm", { run, n: 2 });
  assert.deepEqual(Object.keys(doc.phases), ["cold", "warm"]);
  assert.deepEqual(JSON.parse(readFileSync(file, "utf8")), doc);
  writeFileSync(file, "{ not json");
  assert.deepEqual(Object.keys(writeArtifact(file, "warm", { run, n: 3 }).phases), ["warm"]);
  assert.deepEqual(readdirSync(dir), ["live-verify.json"]);
});

test("writeArtifact: a link at the artifact's path is replaced, not written through", () => {
  const dir = mkdtempSync(path.join(os.tmpdir(), "live-check-report-test-"));
  const file = path.join(dir, "live-verify.json");
  const elsewhere = path.join(dir, "elsewhere.txt");
  symlinkSync(elsewhere, file);  // dangling: the old exists-then-write created `elsewhere`
  writeArtifact(file, "cold", { run, n: 1 });
  assert.deepEqual(readdirSync(dir), ["live-verify.json"]);
  assert.equal(JSON.parse(readFileSync(file, "utf8")).phases.cold.n, 1);
});
