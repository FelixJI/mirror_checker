// 运行工作台实际脚本，只替换网络和页面元素。核对恢复后真正提交的 ZIP 与参数。
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { runInNewContext } = require('node:vm');
const html = readFileSync(join(__dirname, '../python/mirror_cli/workbench.html'), 'utf8');
const script = html.split('<script>')[1].split('</script>')[0];
const tick = () => new Promise(resolve => setImmediate(resolve));
const a = 'a'.repeat(32), b = 'b'.repeat(32);
const jobs = [a, b].map((job_id, i) => ({
  job_id, source_label: 'cylinder_y', status: 'succeeded', result_kind: 'simulation',
  parameters: {eye_distance_m: i ? 1 : 1.5, target_distance_m: 1}
}));

function element() {
  return {
    value: '1', textContent: '', children: [], files: [],
    append(child) { this.children.push(child); },
    replaceChildren() { this.children = []; },
    setAttribute() {}, remove() {}, reportValidity() { return true; }
  };
}

async function open(hash, initial) {
  const controls = {};
  const requests = [], location = {hash};
  let list = initial;
  const document = {getElementById: id => controls[id] ??= element(), createElement: element};
  const history = {replaceState(_state, _title, value) { location.hash = value; }};
  const report = i => ({
    ...jobs[i], status: 'synthetic', source: {station_id: 'cylinder_y'}, input: {},
    quality: {active_pixels: 1}, observation: {metrics: {Mx: 1, My: 1, ratio: 1, ratio_change: 0}}
  });
  async function fetch(url, options) {
    requests.push([url, options?.body]);
    let data;
    if (url === '/cases') data = {plane: '平面镜'};
    else if (url === '/jobs') data = list;
    else if (url === '/compare/' + b + '/' + a) data = {
      baseline: report(1), current: report(0), changes: ['eye_distance_m'],
      delta: {Mx: 0, My: 0, ratio_change_pp: 0}, reason: '模拟'
    };
    else if (url.endsWith('/report.json')) data = report(url.includes(a) ? 0 : 1);
    else if (options?.method === 'POST') data = {job_id: a};
    return {ok: true, json: async () => data, blob: async () => url};
  }
  runInNewContext(script, {document, history, location, fetch, clearTimeout}, {filename: 'workbench.html'});
  await tick();
  return {
    controls, location, requests,
    async switchTo(rows) { list = rows; controls.refresh.onclick(); await tick(); },
    async submit() { controls.form.onsubmit({preventDefault() {}}); await tick(); }
  };
}

async function verify() {
  // 异版本的中断任务保留原状态，不把它当作正在本机运行的任务。
  for (const status of ['queued', 'running']) {
    const input = {code_commit: '4'.repeat(40), dependency_lock_sha256: '5'.repeat(64)};
    const held = {...jobs[0], status, input, result_kind: null, needs_original_runtime: true};
    const page = await open('#' + a, [held]);
    const content = element => [element.textContent, ...element.children.map(content)].join(' ');
    assert.match(content(page.controls.rows), /需原版本/);
    const message = content(page.controls.summary);
    assert.ok(message.includes(input.code_commit) && message.includes(input.dependency_lock_sha256));
    assert.match(message, /同一任务目录/);
    assert.match(page.controls.sourceHint.textContent, /当前版本/);
    assert.doesNotMatch(page.controls.sourceHint.textContent, /复用/);
    assert.match(page.controls.run.textContent, /另算/);
    await page.submit();
    assert.deepEqual(page.requests.find(([url]) => url.startsWith('/jobs?')),
      ['/jobs?eye=1.5&target=1', '/' + a + '/source.zip']);
  }
  // 先遇到空库、只有当前任务、只有基准或完整库。后续操作不应静默切到示例。
  for (const initial of [[], [jobs[0]], [jobs[1]], jobs]) {
    for (const hash of ['#' + a, '#' + a + '/' + b]) {
      const page = await open(hash, initial);
      assert.equal(page.location.hash, hash);
      if (!initial.includes(jobs[0])) assert.equal(page.controls.run.disabled, true);
      await page.switchTo(jobs);
      assert.equal(page.location.hash, hash);
      assert.equal(Number(page.controls.eye.value), 1.5);
      assert.equal(page.controls.run.disabled, false);
      const detail = hash.includes('/') ? '/compare/' + b + '/' + a : '/' + a + '/report.json';
      assert.equal(page.requests.at(-1)[0], detail);
      await page.submit();
      assert.deepEqual(page.requests.find(([url]) => url.startsWith('/jobs?')),
        ['/jobs?eye=1.5&target=1', '/' + a + '/source.zip']);
    }
  }
  // 任务库消失再恢复，已经编辑的新输入不能被历史条件覆盖。
  for (const [source, initial] of [['upload', jobs], ['sample', jobs], ['upload', []], ['sample', []]]) {
    const page = await open('#' + a, initial);
    if (initial.length) await page.switchTo([]);
    assert.equal(page.controls.run.disabled, true);
    assert.ok(!page.controls.sourceHint.textContent.includes('复用'));
    await page.submit();
    assert.ok(!page.requests.some(([url]) => url.startsWith('/jobs?')));
    const file = {name: 'next.zip'};
    page.controls[source].onclick();
    page.controls.file.files = [file];
    page.controls.eye.value = '2.8';
    page.controls.eye.oninput();
    await page.switchTo(jobs);
    await page.submit();
    assert.deepEqual(page.requests.find(([url]) => url.startsWith('/jobs?')),
      ['/jobs?eye=2.8&target=1', source === 'upload' ? file : page.controls.download.href]);
  }
}
verify().catch(error => { console.error(error); process.exitCode = 1; });
