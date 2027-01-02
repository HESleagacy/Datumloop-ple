// Tests guide.ts without Pi: a loader hook replaces `typebox`, the only package
// it runs. Needs Node 22.18 or later: node --test tests/guide.test.mjs
import assert from 'node:assert/strict';
import {mkdtempSync, rmSync, writeFileSync} from 'node:fs';
import {registerHooks} from 'node:module';
import {tmpdir} from 'node:os';
import path from 'node:path';
import test, {after} from 'node:test';

const TYPEBOX = 'export const Type = new Proxy({}, {get: (_, kind) => (...args) => ({kind, args})});';
registerHooks({
	resolve: (name, context, next) => name === 'typebox'
		? {url: `data:text/javascript,${encodeURIComponent(TYPEBOX)}`, shortCircuit: true}
		: next(name, context),
});
const folder = mkdtempSync(path.join(tmpdir(), 'guide-'));
after(() => rmSync(folder, {recursive: true}));
const TASK = 'Keep drift under 1/400.';
process.env.HPLE_TASK_FILE = path.join(folder, 'task.md');
writeFileSync(process.env.HPLE_TASK_FILE, TASK);
process.env.HPLE_PYTHON = process.execPath;
process.env.HPLE_HOME = folder;
for (const part of ['VIEW', 'MODEL', 'UPLOAD']) process.env[`HPLE_${part}`] = '1';
const fake = (name, body) => writeFileSync(path.join(folder, name), body);
fake('model_check.py', `if (process.argv[2] === '/app/huge.ifc') process.kill(process.pid, 'SIGKILL');
if (process.argv[2] === '/app/odd.ifc') process.exit(3);
console.log('a line of the library');
console.log(JSON.stringify({note: process.argv[2]}));`);
fake('container.py', `console.log(JSON.stringify(process.argv[2] === '/app/no' ? {error: 'no such file'} : {data: Buffer.from(process.argv[2]).toString('base64')}));`);
fake('render.py', `const [, , file, page, region] = process.argv;
console.log(JSON.stringify(page === '9' ? {error: 'no page 9'} : {data: 'AA', mime: 'image/png', note: [file, page, region].join(' ')}));`);
process.env.TASK_WORKDIR = '/app';
process.env.HPLE_RECOVERY = '1';
process.env.HPLE_PATIENCE = '1';
process.env.HPLE_READER = '1';
process.env.HPLE_OUTPUTS = '1';
const {default: register, bothEnds, ownPrompt, registerOutputs, registerReader, changes, Failures, Pace, keepTask, limitImages, dropThoughts, passing, silence} = await import('../guide.ts');

const tools = {}, events = {};
register({registerTool: (tool) => { tools[tool.name] = tool; }, on: (name, handler) => { events[name] = handler; }});

test('limits that pass with time are worded so that pi waits', () => {
	const quota = '429: {"message":"Quota exceeded for aiplatform.googleapis.com/online_prediction_input_tokens_per_minute"}';
	assert.match(passing(quota), /^429: .*quota reached .*rate limit, please retry your request/);
	assert.doesNotMatch(passing('429 check your plan and billing details'), /billing/);
	assert.match(passing('{"error":{"code":429,"message":"Quota exceeded"}}'), /rate limit/);
	assert.match(passing('400 {"detail":"DEGRADED function cannot be invoked"}'), /an outage, please retry/);
	// A prompt that is too long has to be shortened, whatever the code, so nothing may say "rate limit".
	assert.doesNotMatch(passing('503: prompt is too long'), /rate limit/);
	for (const other of ['400: bad request', '401 no key', '429: {"code":"insufficient_quota"}', 'Connection error.', ''])
		assert.equal(passing(other), undefined);

	const failed = {role: 'assistant', stopReason: 'error', content: [], errorMessage: quota};
	const {message} = events.message_end({message: failed});
	assert.deepEqual({...message, errorMessage: ''}, {...failed, errorMessage: ''});
	assert.equal(message.errorMessage, passing(quota));
	assert.equal(events.message_end({message: {...failed, stopReason: 'stop'}}), undefined);
	assert.equal(events.message_end({message: {role: 'user', content: quota}}), undefined);
});

test('the task comes back once compaction summarised it away', () => {
	const summary = {role: 'compactionSummary', summary: 'Did some work.'};
	const user = {role: 'user', content: [{type: 'text', text: 'Fix the points.'}]};
	const out = events.context({messages: [summary, user]}).messages;
	assert.match(out[0].summary, /^THE TASK[^]*drift under 1\/400[^]*Did some work\.$/);
	assert.equal(out[1], user);
	assert.equal(summary.summary, 'Did some work.');
	assert.equal(keepTask(out, TASK), undefined);
	assert.equal(events.context({messages: [user]}), undefined);
	assert.equal(keepTask([summary, {role: 'user', content: `${TASK}`}], TASK), undefined);
});

test('old pictures go in groups, the newest stay', () => {
	const shot = (n) => ({role: 'toolResult', content: [{type: 'text', text: `p${n}`}, {type: 'image', data: n}]});
	const kept = (n) => (limitImages(Array.from({length: n}, (_, i) => shot(i))) ?? []).flatMap((m) => m.content).filter((p) => p.type === 'image').map((p) => p.data);
	assert.equal(limitImages(Array.from({length: 60}, (_, i) => shot(i))), undefined);
	assert.deepEqual([kept(61)[0], kept(61).length, kept(91)[0], kept(92)[0]], [31, 30, 31, 62]);
	const big = Array.from({length: 5}, () => shot('x'.repeat(40)));
	const left = (n) => limitImages(big.slice(0, n), 60, 100)?.flatMap((m) => m.content).filter((p) => p.type === 'image').length;
	assert.deepEqual([left(2), left(3), left(4), left(5)], [undefined, 1, 2, 1]);
});

test('time left is said once per mark, and not again in a later turn', () => {
	const pace = new Pace(0, 6000, 0);
	assert.equal(pace.observe(2000), '');
	assert.match(pace.observe(2400), /About 60 minutes/);
	assert.equal(pace.observe(2500), '');
	assert.match(pace.observe(5000), /About 16 minutes/);
	assert.equal(pace.observe(5900), '');
	assert.equal(new Pace(0, 6000, 5000).observe(5900), '');
});

test('view_page returns a picture, or the reason why not', async () => {
	const out = await tools.view_page.execute('1', {path: 'a.pdf', page: 2, region: '0,0,1,0.5'});
	assert.deepEqual(out.content, [{type: 'text', text: 'a.pdf: /app/a.pdf 2 0,0,1,0.5'}, {type: 'image', data: 'AA', mimeType: 'image/png'}]);
	await assert.rejects(tools.view_page.execute('1', {path: '/b.pdf', page: 9}), /no page 9/);
});

test('files are filled in for the tools of the task, and only there', async () => {
	const b64 = Buffer.from('/app/a b.pdf').toString('base64');
	const input = {file: '@base64:a b.pdf', parts: [{body: '@text:/x.md'}], note: 'mail @base64:a', n: 3};
	assert.equal(await events.tool_call({toolName: 'files__put', input}), undefined);
	assert.deepEqual(input, {file: b64, parts: [{body: '/x.md'}], note: 'mail @base64:a', n: 3});
	const own = {content: '@text:/x.md'};
	await events.tool_call({toolName: 'write', input: own});
	assert.equal(own.content, '@text:/x.md');
	const refused = await events.tool_call({toolName: 'files__put', input: {file: '@base64:no'}});
	assert.equal(refused.block, true);
	assert.match(refused.reason, /no such file/);
});

test('who reads the work of another changes nothing in an application', () => {
	for (const name of ['send_mail', 'mail_server_send_mail', 'updateRecord', 'find_and_replace', 'record_result', 'register_evidence'])
		assert.equal(changes(`mcp__apps__${name}`, {}), true, name);
	for (const name of ['get_record', 'list_requests', 'read_draft', 'readDocument', 'whoami', 'download_report'])
		assert.equal(changes(`mcp__update_desk__${name}`, {}), false, name);
	assert.equal(changes('mcp__apps__sheet', {action: 'delete_rows'}), true);
	assert.equal(changes('mcp__apps__sheet', {action: 'read', text: 'delete'}), false);
	assert.equal(changes('mcp__apps__update_view', {}, true), false); // its author says that it only reads
	assert.equal(changes('mcp__apps__run', {}, false), true);
	const handlers = [];
	const hints = [{name: 'mcp__apps__close_view', annotations: {readOnlyHint: true}}];
	registerReader({on: (_, handler) => handlers.push(handler), getAllTools: () => hints});
	const call = (toolName) => handlers[0]({toolName, input: {}});
	assert.equal(call('mcp__apps__close_issue').block, true);
	for (const name of ['mcp__apps__close_view', 'mcp__apps__get_issue', 'bash', 'tool_search']) assert.equal(call(name), undefined, name);
});

test('check_model returns the report, past what a library printed', async () => {
	assert.equal((await tools.check_model.execute('1', {path: 'm.ifc'})).content[0].text, '/app/m.ifc');
});

test('a long output is shown with both ends, and where the rest is', () => {
	const lines = (from, to) => Array.from({length: to - from + 1}, (_, i) => `row ${from + i}`).join('\n');
	const shown = (n, status = '') => `${lines(n - 1999, n)}\n\n[Showing lines ${n - 1999}-${n} of ${n}. Full output: /tmp/pi-bash-1.log]${status}`;
	const long = bothEnds(shown(20000, '\n\nCommand exited with code 1'), () => lines(1, 20000));
	assert.match(long, /^row 1\nrow 2\n/);
	assert.match(long, /\nrow 20000\n\nCommand exited with code 1$/);
	const [, to, first] = /up to line (\d+) of 20000\. The read tool has all of it, from line (\d+) on: \/tmp\/pi-bash-1\.log\./.exec(long);
	assert.ok(long.includes(`\nrow ${first - 1}\n\n[`) && long.includes(`]\n\nrow ${to}\n`), long.slice(11900, 12300));
	assert.ok(long.length < 36500);
	assert.equal(bothEnds(shown(2500), () => lines(1, 2500)), lines(1, 2500)); // short enough to show it all
	const wide = bothEnds('b\n\n[Showing last 50.0KB of line 1 (line is 90KB). Full output: /tmp/x.log]', () => 'a'.repeat(45000) + 'b'.repeat(45000));
	assert.match(wide, /^a{12000}\n\n\[54000 characters are left out here[^\]]*\]\n\nb{24000}$/);
	assert.equal(bothEnds('short', () => assert.fail()), 'short');
	const gone = shown(3000);
	assert.equal(bothEnds(gone, () => { throw new Error('no file'); }), gone);
});

test('an edit says what it changed, and a picture which one it is', () => {
	let handler;
	registerOutputs({on: (_, h) => { handler = h; }});
	const result = (toolName, text, more = {}) => handler({toolName, input: {path: 'a.png'}, content: [{type: 'text', text}, {type: 'image'}], ...more})?.content;
	assert.deepEqual(result('read', 'Read image file [image/png]'), [{type: 'text', text: 'Image a.png [image/png]'}, {type: 'image'}]);
	assert.match(result('edit', 'Done.', {details: {diff: '-1 a\n+1 b'}})[0].text, /^Done\. Changed lines, - old and \+ new:\n-1 a\n\+1 b$/);
	assert.match(result('edit', 'Done.', {details: {diff: 'x'.repeat(9000)}})[0].text, /x{3000}\n\[the rest is not shown\]$/);
	assert.equal(result('edit', 'Could not edit file', {isError: true, details: {}}), undefined);
	assert.equal(result('bash', 'ok'), undefined);
	assert.equal(result('read', 'Read image file [image/png]', {parentToolCallId: '1'}), undefined);
});

test('the system prompt keeps what the tools ask for', () => {
	const options = {selectedTools: ['bash', 'edit'], toolGuidelines: {bash: ['You can inspect PI_* variables.'], edit: ['Match exactly.'], write: ['Not here.']}, promptGuidelines: ['Match exactly.', 'Search first.'], sections: {}};
	ownPrompt(options);
	assert.match(options.customPrompt, /^You work alone/);
	assert.equal(options.sections.rules, '- Match exactly.\n- Search first.');
});

test('a helper that gives no answer says why', async () => {
	// The system ends a helper this way when the memory runs out.
	await assert.rejects(tools.check_model.execute('1', {path: 'huge.ifc'}), /^Error: model_check\.py gave no answer \(the file needs more memory than there is here\. Look at it in parts/);
	await assert.rejects(tools.check_model.execute('1', {path: 'odd.ifc'}), /gave no answer \(Command failed: /);
	assert.equal(silence('render.py', {message: 'x', killed: true, signal: 'SIGTERM'}), 'render.py gave no answer (it took too long)');
	assert.equal(silence('render.py', null), 'render.py gave no answer (empty output)');
});

test('a hint is added after a failure, and never replaces the error', () => {
	const failed = {toolName: 'edit', input: {path: 'a'}, isError: true, content: [{type: 'text', text: 'Could not edit file: a.'}]};
	const result = events.tool_result(failed);
	assert.equal(result.content[0].text, 'Could not edit file: a.');
	assert.match(result.content[1].text, /create it with write/);
	assert.equal(events.tool_result({...failed, isError: false}), undefined);
});

test('repeats are counted for the same call only', () => {
	const f = new Failures();
	const fail = (tool, input) => f.observe(tool, input, true, 'exit 1');
	assert.deepEqual([fail('bash', 'a'), fail('bash', 'b'), fail('bash', 'a'), fail('bash', 'a')], ['', '', '', '']);
	assert.match(fail('bash', 'a'), /failed 3 times/);
	f.observe('read', 'x', false, '');
	assert.match(fail('bash', 'a'), /failed 4 times/);
	f.observe('write', 'x', false, '');
	assert.equal(fail('bash', 'a'), '');
});

test('thoughts go when something before them was changed, and only then', () => {
	const thought = (signature) => ({type: 'thinking', thinking: '', signature});
	const user = (text, extra = {}) => ({role: 'user', content: [{type: 'text', text, ...extra}]});
	const said = (text, signature) => ({role: 'assistant', content: [thought(signature), {type: 'text', text}]});
	const signs = ({messages}) => messages.flatMap((m) => m.content).filter((b) => b.type === 'thinking').map((b) => b.signature).join('');
	const tools = [{name: 'b'}, {name: 'a'}];
	const talk = [user('1'), said('x', 'A'), user('2'), said('y', 'B'), user('3')];
	const first = dropThoughts({system: 's', tools, messages: talk.slice(0, 3)}, undefined);
	assert.equal(signs(first), 'A');
	// Only more of it, other cache marks and another order of the tools: all stays.
	const more = [user('1', {cache_control: {}}), ...talk.slice(1)];
	assert.equal(signs(dropThoughts({system: 's', tools: [...tools].reverse(), messages: more}, first.thread)), 'AB');
	// A new tool: what came before it goes, and what follows is kept from then on.
	const grown = {system: 's', tools: [...tools, {name: 'c'}]};
	const second = dropThoughts({...grown, messages: talk}, first.thread);
	assert.equal(signs(second), '');
	assert.equal(signs(dropThoughts({...grown, messages: [...talk, said('z', 'C'), user('4')]}, second.thread)), 'C');
	// An old picture that was taken out, and a shorter conversation after a summary
	assert.equal(signs(dropThoughts({system: 's', tools, messages: [user('gone'), ...talk.slice(1)]}, first.thread)), '');
	assert.equal(signs(dropThoughts({system: 's', tools, messages: [user('summary'), said('y', 'B')]}, first.thread)), '');
	// A message that was nothing but a thought does not become empty.
	const bare = dropThoughts({system: 't', tools, messages: [user('1'), {role: 'assistant', content: [thought('A')]}, user('2')]}, first.thread);
	assert.deepEqual(bare.messages[1].content, [{type: 'text', text: '(no text)'}]);
});
