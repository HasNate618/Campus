import assert from "node:assert/strict";
import { test } from "node:test";

import { assetHref } from "./format.ts";

test("assetHref escapes characters encodeURI leaves alone", () => {
	// "Lab #2 report.pdf" used to be truncated by the browser at the '#', so the
	// open and download controls both 404'd.
	const href = assetHref("2026F/ECE4436A/Assignments/Lab 2/Submissions/Me/Lab #2 report.pdf");
	assert.ok(!href.includes("#"), href);
	assert.ok(!href.includes(" "), href);
	assert.ok(href.includes("Lab%20%232%20report.pdf"), href);
	// the path stays a path: segments keep their separators
	assert.ok(href.startsWith("/api/assets/2026F/ECE4436A/Assignments/"), href);
});

test("assetHref escapes a question mark too", () => {
	const href = assetHref("a/b/is this?.pdf");
	assert.ok(!href.includes("?"), href);
	assert.ok(href.endsWith("is%20this%3F.pdf"), href);
});
