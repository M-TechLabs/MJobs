'use strict';

const fs = require('node:fs');
const path = require('node:path');

const root = path.resolve(__dirname);
const output = path.resolve(root, 'dist');
if (output === root || !output.startsWith(`${root}${path.sep}`)) {
  throw new Error('Build output must stay inside apps/browser-companion/dist.');
}
const manifest = JSON.parse(fs.readFileSync(path.join(root, 'manifest.json'), 'utf8'));
if (manifest.manifest_version !== 3 || manifest.background?.service_worker !== 'service-worker.js') {
  throw new Error('The browser companion manifest is not a supported MV3 package.');
}
fs.rmSync(output, { recursive: true, force: true });
fs.mkdirSync(output, { recursive: true });
for (const file of ['manifest.json', 'service-worker.js', 'sidepanel.html', 'sidepanel.css', 'sidepanel.js', 'core.js', 'draft-review.js']) {
  fs.copyFileSync(path.join(root, file), path.join(output, file));
}
// Embed the shared semantic field contract read-only at the top of the
// built core.js, so the runtime asset list is unchanged. The companion never
// edits the contract; a missing or invalid one leaves offline fill unavailable.
const taxonomyPath = path.resolve(root, '..', '..', 'contracts', 'semantic_field_taxonomy.v1.json');
const taxonomy = JSON.parse(fs.readFileSync(taxonomyPath, 'utf8'));
if (taxonomy.schema !== 'mjobs.semantic-field-taxonomy' || taxonomy.version !== 1) {
  throw new Error('The shared semantic field taxonomy is not the supported version 1 contract.');
}
fs.writeFileSync(path.join(output, 'core.js'),
  `globalThis.MJobsSemanticTaxonomy = Object.freeze(${JSON.stringify(taxonomy)});\n`
  + fs.readFileSync(path.join(root, 'core.js'), 'utf8'));
JSON.parse(fs.readFileSync(path.join(output, 'manifest.json'), 'utf8'));
console.log(`Built unpacked extension in ${path.relative(root, output)}.`);
