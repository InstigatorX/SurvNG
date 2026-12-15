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
// Phones: the scope panel (cameras, type, period, attributes, recent
// searches) is a side menu off the page flow, so the query sits right under
// a slim toolbar whether or not history or attributes exist.
const timelinePages = readFileSync(join(frontendRoot, "src/timeline/TimelinePages.jsx"), "utf8");
assert.match(timelinePages, /className="search-mobile-toolbar"/);
assert.match(timelinePages, /className=\{`search-scope-panel\$\{scopeMenuOpen \? " open" : ""\}`\}/);
assert.match(mobileCss, /\.search-page \{[^}]*grid-template-rows:\s*auto minmax\(0,\s*1fr\)\s*!important/);
assert.match(mobileCss, /\.search-scope-panel \{[^}]*position:\s*fixed\s*!important[^}]*transform:\s*translateX\(-102%\)/);
assert.match(mobileCss, /\.search-scope-panel\.open \{[^}]*transform:\s*translateX\(0\)/);
assert.match(mobileCss, /\.semantic-search-workspace \{\s*grid-row:\s*2\s*!important/);
assert.match(searchCss, /@media \(min-width: 761px\) \{\s*\.search-mobile-toolbar,/);

console.log("mobile smart search layout tests passed");
