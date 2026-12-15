import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const frontendRoot = join(dirname(fileURLToPath(import.meta.url)), "..");
const searchCss = readFileSync(join(frontendRoot, "src/search/search.css"), "utf8");
const shellCss = readFileSync(join(frontendRoot, "src/shell/shell.css"), "utf8");
const mobileCss = readFileSync(join(frontendRoot, "src/shell/mobile.css"), "utf8");

// The scope panel is "empty" only without recent searches and without
// person attribute filters (or their calibration notice).
const emptyScope = String.raw`\.search-page:not\(:has\(\.search-history-panel, \.search-attribute-panel, \.search-attribute-notice\)\)`;
assert.match(searchCss, new RegExp(emptyScope));
assert.match(searchCss, /grid-template-rows:\s*auto minmax\(0,\s*1fr\)/);
assert.match(searchCss, /align-content:\s*start/);
assert.match(shellCss, new RegExp(`${emptyScope}\\s+\\.semantic-search-workspace`));
assert.match(mobileCss, /\.search-scope-panel:not\(:has\(\.search-history-panel, \.search-attribute-panel, \.search-attribute-notice\)\)/);
assert.match(mobileCss, /grid-row:\s*2\s*!important/);

console.log("mobile smart search layout tests passed");
