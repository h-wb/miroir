// Run by tests/test_timeline_js.py with Node's own test runner; no dependency.
import assert from "node:assert/strict";
import { beforeEach, test } from "node:test";

import { timelineFetch } from "../../src/viewer/static/auth-fetch.js";

let calls;
let answers;
let assigned;

function answer(status, body) {
  return new Response(body === undefined ? null : JSON.stringify(body), { status });
}

beforeEach(() => {
  calls = [];
  assigned = [];
  globalThis.location = { assign: (to) => assigned.push(to) };
  globalThis.fetch = async (url, init = {}) => {
    calls.push([url, init.method || "GET"]);
    return answers.shift();
  };
});

test("an answer other than 401 is returned as it is", async () => {
  answers = [answer(200, { days: [] })];
  const response = await timelineFetch("/api/timeline/days");
  assert.equal(response.status, 200);
  assert.deepEqual(calls, [["/api/timeline/days", "GET"]]);
});

test("an expired token is renewed once and the request retried", async () => {
  answers = [answer(401, { error: "expired" }), answer(204), answer(200, { ok: true })];
  const response = await timelineFetch("/api/timeline/days");
  assert.equal(response.status, 200);
  assert.deepEqual(calls, [
    ["/api/timeline/days", "GET"],
    ["/auth/refresh", "POST"],
    ["/api/timeline/days", "GET"],
  ]);
  assert.deepEqual(assigned, []);
});

test("a refused renewal goes to the login page", async () => {
  answers = [answer(401, { error: "expired" }), answer(401, { error: "unauthorized" })];
  const response = await timelineFetch("/api/timeline/days");
  assert.equal(response.status, 401);
  assert.deepEqual(assigned, ["/login"]);
  assert.equal(calls.length, 2);
});

test("an unauthorized answer is not renewed", async () => {
  answers = [answer(401, { error: "unauthorized" })];
  const response = await timelineFetch("/api/timeline/days");
  assert.equal(response.status, 401);
  assert.equal(calls.length, 1);
});

test("requests that expire together share one renewal", async () => {
  answers = [
    answer(401, { error: "expired" }),
    answer(401, { error: "expired" }),
    answer(204),
    answer(200, {}),
    answer(200, {}),
  ];
  const both = await Promise.all([timelineFetch("/a"), timelineFetch("/b")]);
  assert.deepEqual(both.map((r) => r.status), [200, 200]);
  assert.equal(calls.filter(([url]) => url === "/auth/refresh").length, 1);
});
