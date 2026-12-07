// The same fixtures can be run without installing the Promptfoo dashboard.
const {spawnSync}=require('node:child_process');
const assert=require('node:assert/strict');
const config=require('./promptfooconfig.cjs');
for (const test of config.tests) {
  const p=spawnSync('python',['replay.py'],{cwd:__dirname,input:test.vars.request,encoding:'utf8'});
  assert.equal(p.status,0,p.stderr);
  for (const check of test.assert) assert.ok(p.stdout.includes(check.value),test.description+' '+p.stdout);
}
console.log(config.tests.length+' fixture checks passed');
