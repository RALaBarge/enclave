// Missing UI module tests from the once-over, tagged by category.
// Run: node --test harness/ui/test/ui-audit.test.mjs
import assert from "node:assert/strict";
import test from "node:test";
import { Worker } from "node:worker_threads";

const load = (f) => import("../modules/" + f + "?" + Math.random());

// Category: Context eviction and state rehydration
// A reply to a call made for an earlier session must not reach the session the user switched to.
test("chat: a late reply from an earlier session is dropped", async () => {
  const c = await load("chat.js");
  const a = c.update({ type: "open", session: "sessA" });
  const idA = a.calls[0].id;
  c.update({ type: "open", session: "sessB" });
  const out = c.update({ type: "result", id: idA, status: 200, body: [{ id: "sessA", last_seq: 10 }] });
  assert.deepEqual(out, {}, "a result for sessA's call changed sessB's state");
  const b = c.update({ type: "open", session: "sessB" });
  const hist = c.update({ type: "result", id: b.calls[0].id, status: 200, body: [{ id: "sessB", last_seq: 2 }] });
  assert.ok(hist.calls && hist.calls.some((x) => x.id.startsWith("history@")), "the current session's own reply is still handled");
  const stale = c.update({ type: "result", id: hist.calls.find((x) => x.id.startsWith("history@")).id.replace(/@\d+$/, "@1"),
    status: 200, body: { success: true, data: { messages: [{ role: "user", content: "SECRET FROM A" }] } } });
  assert.deepEqual(stale, {});
});

// Category: Non-termination and resource bounds
// EXPOSES BUG: harness/ui/modules/tree.js build() has an unbounded while-loop in up() that hangs
// forever if get_tree returns a parentId cycle among non-text entries.
test("tree: a parentId cycle among non-text entries terminates instead of hanging", async () => {
  const treeUrl = new URL("../modules/tree.js", import.meta.url).href;
  await new Promise((resolve, reject) => {
    const w = new Worker(
      `
      import { parentPort, workerData } from "node:worker_threads";
      const t = await import(workerData.url);
      t.update({ type: "open", session: "s1" });
      const entries = [
        { id: "x1", parentId: "x2", type: "model_change" },
        { id: "x2", parentId: "x1", type: "model_change" },
        { id: "u1", parentId: "x1", message: { role: "user", content: "hello" } },
      ];
      t.update({ type: "result", id: "tree", status: 200, body: { success: true, data: entries } });
      parentPort.postMessage("done");
      `,
      { eval: true, workerData: { url: treeUrl } },
    );
    const timer = setTimeout(() => {
      w.terminate();
      reject(new Error("tree.js build() hung on a parentId cycle"));
    }, 1000);
    w.once("message", () => {
      clearTimeout(timer);
      w.terminate();
      resolve();
    });
    w.once("error", (err) => {
      clearTimeout(timer);
      reject(err);
    });
  });
});
