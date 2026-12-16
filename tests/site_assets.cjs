// Resolve the deployed files from the HTML, including their actual script order.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const html = fs.readFileSync('static/index.html', 'utf8');
const scripts = new Map();
for (const [tag, name] of html.matchAll(/<script\b[^>]*src="\/static\/([\w.-]+\.js)(?:\?[^"]*)?"[^>]*>/g)) {
  assert.match(tag, /\bdefer\b/);
  assert.doesNotMatch(tag, /\basync\b/);
  assert.ok(!scripts.has(name), name);
  const code = fs.readFileSync('static/' + name, 'utf8').replaceAll('\r\n', '\n');
  new vm.Script(code, {filename: name});
  scripts.set(name, code);
}
const js = [...scripts.values()].join('\n');
const names = [...scripts.keys()];
assert.equal(names[0], 'websocket-client.js');
assert.equal(names.at(-1), 'app.js');
assert.ok(names.includes('workspace.js') && names.indexOf('workspace.js') < names.indexOf('core.js'));
assert.doesNotMatch(html, /ScrollTrigger|echarts/i);
assert.doesNotMatch(js, /window\.apiCall\s*=/);
assert.match(html, /<script async[^>]*gsap\.min\.js/);
assert.match(html, /<link[^>]*fonts\.googleapis\.com\/css[^>]*media="print"/);
assert.deepEqual([...html.matchAll(/href="\/static\/([\w.-]+\.css)\?/g)].map(m => m[1]),
  ['base.css', 'dashboard.css', 'market.css', 'workspace.css']);
function slice(start, end) {
  const a = js.indexOf(start), b = js.indexOf(end, a + start.length);
  assert.ok(a >= 0 && b > a, 'Missing source section ' + start);
  return js.slice(a, b);
}
module.exports = {html, js, scripts, slice};
