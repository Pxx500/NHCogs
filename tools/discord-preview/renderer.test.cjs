const test = require("node:test");
const assert = require("node:assert/strict");
const preview = require("./renderer.js");
test("renders text-only and mixed multi-embed payloads in order", () => {
  assert.match(preview.message({ content: "hi" }), /hi/);
  const html = preview.message({
    content: "first",
    embeds: [{ title: "second" }, { description: "third" }],
  });
  assert.ok(html.includes("first"));
  assert.ok(
    html.indexOf("first") < html.indexOf("second") &&
      html.indexOf("second") < html.indexOf("third"),
  );
});
test("keeps inline rows, black color and the main embed slots", () => {
  const html = preview.message({
    title: "with fields",
    color: 0,
    fields: [
      { name: "one", value: "1", inline: true },
      { name: "two", value: "2", inline: true },
      { name: "three", value: "3" },
    ],
    footer: { text: "bottom" },
    thumbnail: { url: "https://example.test/thumbnail" },
  });
  for (const s of ["--n:2", "--n:1", "#000000", "bottom", "Thumbnail"])
    assert.ok(html.includes(s), s);
});
test("escapes untrusted prose and makes zero external image requests", () => {
  const html = preview.message({
    description: "<script>alert(1)</script> [label](https://example.test/)",
    image: { url: "https://example.test/a.gif" },
  });
  assert.ok(
    !html.includes("<script>") && !html.includes("https://example.test"),
  );
  assert.match(html, /&lt;script&gt;/);
});
test("rejects malformed payloads with actionable feedback", () => {
  for (const p of [null, [], {}, { embeds: {} }, { fields: [{ name: "one" }] }])
    assert.throws(() => preview.message(p));
});
