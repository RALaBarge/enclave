// desk-extension.js against a desk that answers badly, and results at the edge of the inline budget.
// Run: node --test harness/bridge/tests/
//
// A test marked `todo` is a known bug: it runs, its failure is reported, and it does not fail the suite (the
// node:test counterpart of unittest.expectedFailure).
import assert from "node:assert/strict";
import { copyFileSync, mkdtempSync } from "node:fs";
import http from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
let handle = null; // (req, res, body) => void, set per test
const seen = [];
const desk = http.createServer((req, res) => {
	let body = "";
	req.on("data", (c) => (body += c));
	req.on("end", () => {
		seen.push(req.url);
		handle(req, res, body);
	});
});
const send = (res, code, doc) =>
	res.writeHead(code, { "Content-Type": "application/json" }).end(typeof doc === "string" ? doc : JSON.stringify(doc));

let ext;
before(async () => {
	await new Promise((r) => desk.listen(0, "127.0.0.1", r));
	process.env.PI_DESK_URL = `http://127.0.0.1:${desk.address().port}`;
	const copy = path.join(mkdtempSync(path.join(tmpdir(), "desk-ext-adv-")), "desk-extension.mjs");
	copyFileSync(path.join(here, "..", "desk-extension.js"), copy);
	ext = await import(copy);
});
after(() => desk.close());

const lone = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

async function registered(list, contract) {
	handle = (req, res) => {
		if (req.url === "/tools") return send(res, 200, list);
		return send(res, 200, contract(decodeURIComponent(req.url.slice("/tools/".length))));
	};
	const tools = [];
	const err = console.error;
	console.error = () => {};
	try {
		await ext.default({ registerTool: (t) => tools.push(t) });
	} finally {
		console.error = err;
	}
	return tools.map((t) => t.name);
}

test("a reply cut off mid-body is an error, not a partial result", async () => {
	handle = (req, res) => {
		res.writeHead(200, { "Content-Type": "application/json", "Content-Length": "500" });
		res.write('{"id": "j1", "status": "done", "result": {"a": ');
		setTimeout(() => res.destroy(), 20);
	};
	await assert.rejects(ext.deskCall("greet-sbx", {}));
});

test("a reply that is not JSON, or not a job, is an error", async () => {
	for (const [code, body, want] of [
		[200, "<html>proxy error</html>", /not JSON/],
		[502, "Bad Gateway", /HTTP 502, not JSON/],
		[200, { id: "j1" }, /unknown status/],
		[200, { id: "j1", status: "exploded" }, /unknown status/],
		[200, "null", /unknown status/],
	]) {
		handle = (req, res) => send(res, code, body);
		await assert.rejects(ext.deskCall("greet-sbx", {}), want, JSON.stringify(body));
	}
});

test("an abort stops the polling and nothing more reaches the desk", async () => {
	handle = (req, res) => setTimeout(() => send(res, 202, { id: "j9", status: "running" }), 50);
	const ac = new AbortController();
	seen.length = 0;
	setTimeout(() => ac.abort(), 200);
	await assert.rejects(ext.deskCall("greet-sbx", {}, ac.signal), /abort/i);
	const n = seen.length;
	assert.ok(n >= 2, `expected the call and at least one poll, saw ${n}`);
	await new Promise((r) => setTimeout(r, 300));
	assert.equal(seen.length, n);
	seen.length = 0;
	await assert.rejects(ext.deskCall("greet-sbx", {}, AbortSignal.abort()), /abort/i);
	assert.equal(seen.length, 0); // an already-aborted call never reaches the desk
});

test("a desk that lists a hostile or inconsistent tool registers nothing", async () => {
	const ok = (name) => ({ name, input: { type: "object", properties: {} } });
	for (const [label, list, contract] of [
		["a path as a name", [{ name: "../admin" }], ok],
		["a name too long", [{ name: "a".repeat(65) }], ok],
		["the same name twice", [{ name: "greet" }, { name: "greet" }], ok],
		["a contract for another tool", [{ name: "greet" }], () => ok("bash")],
		["an input that is not an object", [{ name: "greet" }], (n) => ({ name: n, input: { type: "string" } })],
		["a summary that is not text", [{ name: "greet" }], (n) => ({ name: n, summary: { text: "x" } })],
		["a list that is not a list", { tools: ["greet"] }, ok],
	]) {
		assert.deepEqual(await registered(list, contract), [], label);
	}
	assert.deepEqual(await registered([{ name: "greet" }], ok), ["greet"]); // and a sane desk still works
});

test("what the model sees of any result stays within the budget", async () => {
	const tools = [];
	handle = (req, res) => {
		if (req.url === "/tools") return send(res, 200, [{ name: "big" }]);
		if (req.url === "/tools/big") return send(res, 200, { name: "big" });
		return send(res, 200, {
			id: "j1",
			status: "done",
			result: { content: "x".repeat(1_000_000), lines: Array.from({ length: 5000 }, (_, i) => "l" + i) },
		});
	};
	await ext.default({ registerTool: (t) => tools.push(t) });
	const out = await tools[0].execute("c1", {}, undefined);
	assert.ok(out.content[0].text.length <= 16000, `inline text is ${out.content[0].text.length} chars`);
	assert.ok(out.details.inline.elided_chars > 0);
});

test("a failed job's error is bounded like a result", async () => {
	// deskCall puts job.error, and on an HTTP error the desk's whole `violations` list, into the thrown message,
	// which Pi hands the model as the tool result. Neither goes through inlineText, so a long error bypasses the
	// budget that every successful result is held to.
	handle = (req, res) => send(res, 200, { id: "j1", status: "failed", error: "E".repeat(200_000) });
	const failed = await ext.deskCall("greet-sbx", {}).catch((e) => e);
	assert.ok(failed.message.length <= 16000, `error message is ${failed.message.length} chars`);
	handle = (req, res) => send(res, 400, { error: "contract violation", violations: Array(5000).fill("$.x: " + "v".repeat(100)) });
	const refused = await ext.deskCall("greet-sbx", {}).catch((e) => e);
	assert.ok(refused.message.length <= 16000, `violation message is ${refused.message.length} chars`);
});

test("a cut never splits a character in two", () => {
	// cut() slices by UTF-16 code unit. On a string result of 4-byte characters (emoji, some CJK) it can leave half
	// of a surrogate pair at either end of the marker, which is not valid Unicode in what goes to the model provider.
	// inline.py, the reference, slices by code point, so the two copies differ here.
	for (const max of [512, 1000, 2000]) {
		for (let off = 0; off < 4; off++) {
			const { text } = ext.inlineText("b".repeat(off) + "\u{1F600}".repeat(3000), max);
			assert.ok(text.length <= max, `${text.length} > ${max}`);
			assert.doesNotMatch(text, lone, `budget ${max}, offset ${off}`);
		}
	}
});

test("a job failing during polling is bounded, falsy results survive, and escaped strings stay under budget", async () => {
	let n = 0;
	handle = (req, res) => {
		n += 1;
		if (n === 1) return send(res, 202, { id: "j7", status: "queued" });
		return send(res, 200, { id: "j7", status: "failed", error: "E".repeat(50_000) });
	};
	const err = await ext.deskCall("greet-sbx", {}).catch((e) => e);
	assert.match(err.message, /failed/);
	assert.ok(err.message.length <= 16000, `polled error is ${err.message.length} chars`);

	for (const val of [false, 0, ""]) {
		handle = (req, res) => send(res, 200, { id: "j8", status: "done", result: val });
		assert.strictEqual(await ext.deskCall("greet-sbx", {}), val);
	}

	const escaped = ext.inlineText({ content: '"'.repeat(20_000), ok: true }, 1000);
	assert.ok(escaped.text.length <= 1000, `escaped result is ${escaped.text.length} chars`);
	const tiny = ext.inlineText("a".repeat(2000), 100);
	assert.ok(tiny.text.length <= 100, `tiny budget result is ${tiny.text.length} chars`);
});
