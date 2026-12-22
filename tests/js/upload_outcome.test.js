// Run with: node --test tests/js/*.test.js
const test = require("node:test");
const assert = require("node:assert/strict");
const { classifyUploadResponse } = require("../../static/app.js");

test("2xx is accepted", () => {
  assert.equal(classifyUploadResponse(200), "accepted");
});

test("409 means the quest was already judged", () => {
  assert.equal(classifyUploadResponse(409), "judged");
});

test("413 and 422 are permanent rejections, not retried forever", () => {
  assert.equal(classifyUploadResponse(413), "rejected");
  assert.equal(classifyUploadResponse(422), "rejected");
  assert.equal(classifyUploadResponse(404), "rejected");
});

test("server errors keep the photos for a later retry", () => {
  assert.equal(classifyUploadResponse(500), "retry");
  assert.equal(classifyUploadResponse(503), "retry");
});
