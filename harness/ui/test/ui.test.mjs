// node --test harness/ui/test   (no DOM: modules are pure JSON in -> JSON out, so they run as they are)
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { validate } from "../view.js";
import { merge, runBatch } from "../host.js";

const files = JSON.parse(readFileSync(new URL("../modules/modules.json", import.meta.url)));
const load = (f) => import("../modules/" + f + "?" + Math.random());   // fresh module state per test

test("every module has a spec, css and emits only valid, JSON-clean views", async () => {
  for (const f of files) {
    const m = await load(f);
    assert.ok(m.spec.id && m.spec.title && Array.isArray(m.spec.allow), f);
    assert.equal(typeof m.css, "string");
    const out = m.update({ type: "init" });
    assert.deepEqual(validate(out.view), [], f);
    assert.deepEqual(JSON.parse(JSON.stringify(out)), out, f + " output is not plain JSON");
  }
});

test("validate rejects unsafe nodes", () => {
  assert.ok(validate(["script", {}, "x"]).length);
  assert.ok(validate(["div", { onclick: "x" }]).length);
  assert.ok(validate(["input", { type: "file" }]).length);
  assert.ok(validate(["div", { on: { mouseover: "x" } }]).length);
  assert.deepEqual(validate(["div", { c: "a", on: "go", d: "1" }, "text", ["span", {}, 3]]), []);
});

test("merge: last view wins, lists concatenate, a throwing module reports instead of dying", () => {
  const o = merge([{ view: 1, calls: [{ id: "a" }] }, { view: 2, calls: [{ id: "b" }], focus: "x" }, null, {}]);
  assert.deepEqual(o, { view: 2, calls: [{ id: "a" }, { id: "b" }], focus: "x" });
  const bad = { spec: { id: "m" }, update() { throw new Error("boom"); } };
  assert.match(runBatch(bad, [{}]).toast, /boom/);
});

test("sessions: lists, creates, opens into chat, removes, and surfaces errors", async () => {
  const s = await load("sessions.js");
  assert.equal(s.update({ type: "init" }).calls[0].path, "/sessions");
  let out = s.update({ type: "result", id: "list", status: 200, body: [{ id: "a1", name: "n", cwd: "/w", alive: true }] });
  assert.deepEqual(validate(out.view), []);
  assert.match(JSON.stringify(out.view), /"d":"a1"/);
  assert.equal(s.update({ type: "ui", name: "create", values: { cwd: " " } }).calls, undefined);
  assert.deepEqual(s.update({ type: "ui", name: "create", values: { cwd: "/w", name: "n" } }).calls[0].body, { cwd: "/w", name: "n" });
  assert.deepEqual(s.update({ type: "ui", name: "create", values: { cwd: "/w", name: "" } }).calls[0].body, { cwd: "/w" });
  out = s.update({ type: "ui", name: "open", d: "a1" });
  assert.deepEqual(out.emit.map((e) => [e.to, e.msg.session]), [["chat", "a1"], ["tree", "a1"], ["inspect", "a1"]]);
  assert.equal(out.focus, "chat");
  assert.equal(s.update({ type: "ui", name: "remove", d: "a1" }).calls[0].method, "DELETE");
  assert.match(JSON.stringify(s.update({ type: "result", id: "create", status: 400, body: { error: "cwd must be a dir" } }).view), /cwd must be a dir/);
  assert.equal(s.update({ type: "result", id: "remove", status: 200, body: {} }).calls[0].id, "list");   // success refreshes the list
});

test("dirs: derives directories from sessions, starts one, hands the session to chat", async () => {
  const d = await load("dirs.js");
  assert.deepEqual(validate(d.update({ type: "init" }).view), []);
  assert.equal(d.update({ type: "init" }).calls[0].path, "/sessions");
  let out = d.update({ type: "result", id: "list", status: 200, body: [{ id: "a1", cwd: "/w", alive: false }, { id: "b2", cwd: "/w", alive: true }, { id: "c3", cwd: "/v", alive: false }] });
  assert.deepEqual(validate(out.view), []);
  assert.match(JSON.stringify(out.view), /"d":"b2"/);
  assert.doesNotMatch(JSON.stringify(out.view), /"d":"a1"/);
  assert.deepEqual(d.update({ type: "ui", name: "start", d: "/v" }).calls[0].body, { cwd: "/v" });
  out = d.update({ type: "result", id: "start", status: 201, body: { id: "e5", cwd: "/v", alive: true } });
  assert.deepEqual([out.emit[0].to, out.emit[0].msg.session, out.focus], ["chat", "e5", "chat"]);
  assert.match(JSON.stringify(d.update({ type: "result", id: "start", status: 503, body: { error: "firewall down" } }).view), /firewall down/);
  out = d.update({ type: "ui", name: "open", d: "b2" });
  assert.deepEqual([out.emit[0].msg.session, out.focus], ["b2", "chat"]);
});

test("chat: history, then the stream after the session's last event; text, thinking and tool cards per turn", async () => {
  const c = await load("chat.js");
  const out = c.update({ type: "open", session: "ab12" });
  assert.deepEqual(out.calls[0], { id: "seq@1", method: "GET", path: "/sessions" });
  const seq = c.update({ type: "result", id: "seq@1", status: 200, body: [{ id: "ab12", last_seq: 41 }] });
  assert.deepEqual(seq.calls[0].body, { type: "get_messages" });
  const hist = c.update({ type: "result", id: "history@1", status: 200, body: { success: true, data: { messages: [
    { role: "user", content: [{ type: "text", text: "hi" }] },
    { role: "assistant", content: [{ type: "thinking", thinking: "ponder" }, { type: "text", text: "calling" },
      { type: "toolCall", id: "c1", name: "greet-sbx", arguments: { name: "Ryan" } }] },
    { role: "toolResult", toolCallId: "c1", toolName: "greet-sbx", isError: false, content: [{ type: "text", text: "Hello, Ryan." }] }] } } });
  assert.deepEqual(hist.streams, [{ id: "events", path: "/sessions/ab12/events?since=41" }]);
  const h = JSON.stringify(hist.view);
  assert.deepEqual(validate(hist.view), []);
  for (const x of ["ponder", "\"think\"", "[1] greet-sbx", "tool ok", "Hello, Ryan."]) assert.ok(h.includes(x), x);
  assert.match(h, /"pre",\{\},"\{\\n  \\"name\\": \\"Ryan\\"/, "the request shows the call's arguments");

  const ev = (data) => c.update({ type: "event", stream: "events", data });
  const send = c.update({ type: "ui", name: "send", values: { prompt: " go " } });
  assert.deepEqual(send.calls[0].body, { type: "prompt", message: "go" });
  ev({ type: "agent_start" });
  ev({ type: "message_end", message: { role: "user", content: [{ type: "text", text: "go" }] } });   // echo of our prompt
  ev({ type: "message_start", message: { role: "assistant", content: [] } });
  ev({ type: "message_update", assistantMessageEvent: { type: "thinking_delta", contentIndex: 0, delta: "hm" } });
  ev({ type: "message_update", assistantMessageEvent: { type: "text_delta", contentIndex: 1, delta: "Hel" } });
  let v = JSON.stringify(ev({ type: "message_update", assistantMessageEvent: { type: "text_delta", contentIndex: 1, delta: "lo" } }).view);
  assert.ok(v.includes("Hello") && v.includes("hm"));
  assert.equal(v.split('"you"').length - 1, 2, "the prompt echo must not start another turn");
  ev({ type: "message_update", assistantMessageEvent: { type: "toolcall_end", contentIndex: 2, toolCall: { type: "toolCall", id: "c2", name: "glob-sbx", arguments: { pattern: "*" } } } });
  ev({ type: "tool_execution_start", toolCallId: "c2", toolName: "glob-sbx", args: { pattern: "*" } });
  assert.match(JSON.stringify(c.update({ type: "init" }).view), /tool running/);
  ev({ type: "message_end", message: { role: "assistant", content: [{ type: "thinking", thinking: "hm" }, { type: "text", text: "Hello" },
    { type: "toolCall", id: "c2", name: "glob-sbx", arguments: { pattern: "*" } }] } });
  ev({ type: "tool_execution_end", toolCallId: "c2", toolName: "glob-sbx", isError: true, durationMs: 2858, result: { content: [{ type: "text", text: "nope" }] } });
  v = JSON.stringify(ev({ type: "agent_settled" }).view);
  assert.equal(v.split("Hello").length - 1, 2, "message_end replaces the deltas, it does not add to them");   // history + this turn
  for (const x of ["tool error", "2.9s", "nope", "[1] glob-sbx"]) assert.ok(v.includes(x), x);
  assert.equal(c.update({ type: "ui", name: "send", values: { prompt: "" } }).calls, undefined);
  assert.equal(c.update({ type: "ui", name: "abort", values: {} }).calls[0].body.type, "abort");
  const reopen = c.update({ type: "open", session: "cd34" });
  assert.deepEqual(reopen.streams[0], { id: "events", close: true });
  assert.match(JSON.stringify(c.update({ type: "result", id: "seq@2", status: 200, body: [] }).view), /not found/);
});

test("tree: lists get_tree as branches, shows a picked node in full, forks there and hands the chat over", async () => {
  const t = await load("tree.js");
  assert.deepEqual(t.update({ type: "init" }).view, ["div", { c: "mut" }, "Open a session from the Sessions tab."]);
  const out = t.update({ type: "open", session: "ab12" });
  assert.deepEqual(out.calls[0], { id: "tree", method: "POST", path: "/sessions/ab12/command", body: { type: "get_tree" } });
  const entries = [
    { id: "e1", parentId: null, message: { role: "user", content: [{ type: "text", text: "hello" }] } },
    { id: "m1", parentId: "e1", message: { role: "assistant", content: "hi there" } },
    { id: "x1", parentId: "m1", type: "model_change" },          // no text: skipped, its children attach to m1
    { id: "u2", parentId: "m1", message: { role: "user", content: "branch A" } },
    { id: "u3", parentId: "m1", message: { role: "user", content: "branch B" } },
  ];
  const tree = JSON.stringify(t.update({ type: "result", id: "tree", status: 200, body: { success: true, data: entries } }).view);
  assert.match(tree, /branch B/);
  assert.match(tree, /2 branches/);
  assert.doesNotMatch(tree, /model_change/);
  assert.match(JSON.stringify(t.update({ type: "ui", name: "pick", d: "m1" }).view), /hi there/);
  assert.deepEqual(t.update({ type: "ui", name: "fork", d: "u2" }).calls[0].body, { type: "fork", entryId: "u2" });
  const done = t.update({ type: "result", id: "fork", status: 200, body: { success: true, data: {} } });
  assert.deepEqual(done.emit, [{ to: "chat", msg: { type: "open", session: "ab12" } }]);
  assert.deepEqual([done.focus, done.calls[0].body.type], ["chat", "get_tree"]);
  assert.match(JSON.stringify(t.update({ type: "result", id: "fork", status: 400, body: { error: "no such entry" } }).view), /no such entry/);
});

test("inspect: timeline of raw events, type filter, expand, replay through a fork", async () => {
  const s = await load("inspect.js");
  assert.deepEqual(validate(s.update({ type: "init" }).view), []);
  let out = s.update({ type: "open", session: "ab12" });
  assert.deepEqual(out.streams, [{ id: "events", path: "/sessions/ab12/events" }]);
  assert.deepEqual(out.calls[0], { id: "prompts", method: "POST", path: "/sessions/ab12/command", body: { type: "get_fork_messages" } });
  s.update({ type: "result", id: "prompts", status: 200, body: { success: true, data: { messages: [{ entryId: "e1", text: "first" }, { entryId: "e2", text: "second" }] } } });
  const ev = (seq, data) => s.update({ type: "event", stream: "events", seq, data });
  ev(1, { type: "agent_start" });
  out = ev(2, { type: "message_update", delta: "hi" });
  assert.match(JSON.stringify(out.view), / #2 /);
  assert.deepEqual(validate(out.view), []);
  out = s.update({ type: "ui", name: "filter", values: { type: "agent_start" } });
  assert.doesNotMatch(JSON.stringify(out.view), / #2 /);
  out = s.update({ type: "ui", name: "toggle", d: "1", values: {} });
  assert.match(JSON.stringify(out.view), /"c":"raw"/);
  assert.equal(s.update({ type: "ui", name: "replay", d: "e2", values: {} }).calls, undefined, "no replay while a turn runs");
  s.update({ type: "event", stream: "events", seq: 3, data: { type: "agent_settled" } });
  out = s.update({ type: "ui", name: "replay", d: "e2", values: {} });
  assert.deepEqual(out.calls[0].body, { type: "fork", entryId: "e2" });
  out = s.update({ type: "result", id: "fork", status: 200, body: { success: true, data: {} } });
  assert.deepEqual(out.calls[1].body, { type: "prompt", message: "second" });
  for (let i = 0; i < 600; i++) ev(10 + i, { type: "tool_execution_start" });
  assert.match(JSON.stringify(ev(999, { type: "agent_start" }).view), /"500 events"/);
});

test("chat keeps only the latest 200 turns", async () => {
  const c = await load("chat.js");
  c.update({ type: "open", session: "ab12" });
  for (let i = 0; i < 300; i++) c.update({ type: "event", stream: "events", data: { type: "message_end", message: { role: "user", content: "p" + i } } });
  const v = JSON.stringify(c.update({ type: "event", stream: "events", data: { type: "agent_start" } }).view);
  assert.equal(v.split('"you"').length - 1, 200);
  assert.ok(v.includes("p299") && !v.includes('"p99"'));
});

test("chat bar: model list, set model and level, token and cost line, compact, and stopping a retry", async () => {
  const c = await load("chat.js");
  const text = (v) => JSON.stringify(v);
  c.update({ type: "open", session: "s1" });
  let out = c.update({ type: "result", id: "seq@1", status: 200, body: [{ id: "s1", last_seq: 4 }] });
  assert.deepEqual(out.calls.map((x) => x.body.type), ["get_messages", "get_state", "get_session_stats", "get_available_models"]);
  const models = [{ provider: "openrouter", id: "a/one", name: "One", cost: { input: 3, output: 15 }, contextWindow: 200000 },
    { provider: "openrouter", id: "b/two", name: "Two", cost: { input: 0, output: 0 }, contextWindow: 8000 }];
  c.update({ type: "result", id: "models@1", status: 200, body: { success: true, data: { models } } });
  c.update({ type: "result", id: "state@1", status: 200, body: { success: true, data: { model: models[0], thinkingLevel: "low", isCompacting: false } } });
  out = c.update({ type: "result", id: "stats@1", status: 200, body: { success: true, data: {
    tokens: { input: 50000, output: 10000, cacheRead: 40000, cacheWrite: 5000 }, cost: 0.45, contextUsage: { tokens: 60000, contextWindow: 200000, percent: 30 } } } });
  assert.deepEqual(validate(out.view), []);
  const shown = text(out.view);
  assert.match(shown, /"placeholder":"openrouter\/a\/one · One · \$3 \/ \$15 · 200k context"/);   // the current model, as the box's placeholder
  assert.match(shown, /"value":"openrouter\/a\/one"\},"One · \$3 \/ \$15 · 200k context"/);        // each list entry: key, then name, price, window
  assert.match(shown, /"value":"openrouter\/b\/two"\},"Two · free · 8k context"/);                  // zero both ways reads as free
  assert.match(shown, /"list":"models"/);
  assert.match(shown, /"datalist"/);
  assert.doesNotMatch(shown, /per M|out per/);
  assert.match(shown, /context 30% of 200\.0k · \$3 \/ \$15/);   // the current model's price sits with the usage
  assert.match(shown, /in 50\.0k · out 10\.0k · cache 45\.0k · \$0\.4500 · context 30% of 200\.0k/);

  out = c.update({ type: "ui", name: "setmodel", values: { model: "openrouter/b/two" } });
  assert.deepEqual(out.calls[0].body, { type: "set_model", provider: "openrouter", modelId: "b/two" });
  for (const typed of ["openrouter/b/tw", "", "  ", "nonsense", "openrouter/a/one"])    // half-typed, empty, unknown, or already current
    assert.deepEqual(c.update({ type: "ui", name: "setmodel", values: { model: typed } }), {}, JSON.stringify(typed));
  out = c.update({ type: "ui", name: "setlevel", values: { level: "high" } });
  assert.deepEqual(out.calls[0].body, { type: "set_thinking_level", level: "high" });
  assert.deepEqual(c.update({ type: "ui", name: "setlevel", values: { level: "bogus" } }), {});   // only Pi's own levels go out

  out = c.update({ type: "ui", name: "compact", values: {} });
  assert.equal(out.calls[0].body.type, "compact");
  assert.match(out.calls[0].path, /timeout=300/);
  assert.match(text(out.view), /Compacting/);
  out = c.update({ type: "result", id: "compact@1", status: 200, body: { success: true, data: { tokensBefore: 150000, estimatedTokensAfter: 32000 } } });
  assert.deepEqual(out.calls.map((x) => x.body.type), ["get_state", "get_session_stats"]);
  assert.match(text(out.view), /compacted: 150\.0k → ~32\.0k tokens/);

  out = c.update({ type: "event", stream: "events", seq: 5, data: { type: "auto_retry_start", attempt: 1, maxAttempts: 3, delayMs: 2000, errorMessage: "529 overloaded" } });
  assert.match(text(out.view), /retrying 1\/3 in 2s: 529 overloaded/);
  assert.deepEqual(validate(out.view), []);
  out = c.update({ type: "ui", name: "abortretry", values: {} });
  assert.equal(out.calls[0].body.type, "abort_retry");
  assert.doesNotMatch(text(out.view), /retrying/);

  out = c.update({ type: "event", stream: "events", seq: 6, data: { type: "auto_retry_start", attempt: 3, maxAttempts: 3, delayMs: 0, errorMessage: "x" } });
  out = c.update({ type: "event", stream: "events", seq: 7, data: { type: "auto_retry_end", success: false, finalError: "529 overloaded" } });
  assert.match(text(out.view), /gave up retrying: 529 overloaded/);
  assert.doesNotMatch(text(out.view), /retry"/);

  out = c.update({ type: "event", stream: "events", seq: 8, data: { type: "agent_settled" } });
  assert.deepEqual(out.calls.map((x) => x.body.type), ["get_state", "get_session_stats"]);   // the numbers follow every turn
});

test("chat bar: opening another session forgets the last one's model and numbers", async () => {
  const c = await load("chat.js");
  c.update({ type: "open", session: "s1" });
  c.update({ type: "result", id: "stats@1", status: 200, body: { success: true, data: { tokens: { input: 1 }, cost: 9 } } });
  const out = c.update({ type: "open", session: "s2" });
  assert.doesNotMatch(JSON.stringify(out.view), /\$9/);
});
