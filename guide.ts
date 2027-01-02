// Copyright 2026 The Harness-PLE authors
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

/**
 * What Harness-PLE adds inside pi. harness.py turns each part on through the
 * environment:
 *
 * HPLE_RECOVERY=1    a hint after a failure that repeats
 * HPLE_PATIENCE=1    limits that pass with time are named so that pi waits for them
 * HPLE_TASK_FILE     the task's text, put back once compaction summarised it away
 * HPLE_PACE          "start,end" in epoch seconds: a reminder as time passes
 * HPLE_VIEW=1        the view_page tool, and a limit on the pictures a
 *                    conversation holds
 * HPLE_MODEL=1       the check_model tool for IFC models
 * HPLE_UPLOAD=1      files for the task's own tools, named instead of typed out
 *
 * HPLE_OWN_PROMPT=1  a system prompt for engineering in place of Pi's for coding
 * HPLE_OUTPUTS=1     long output with its start, edits with what they changed, and
 *                    pictures with their names
 * HPLE_READER=1      this session reads the work of another and changes nothing
 *
 * HPLE_THREAD_FILE   where it is kept what Claude was sent last; its thoughts are left
 *                    out of a conversation that was changed after them
 * HPLE_LEVEL         the thinking level for Gemini models that Pi does not know
 *
 * HPLE_PYTHON and HPLE_HOME say where the Python helpers of the last three are.
 */
import type {ExtensionAPI} from '@earendil-works/pi-coding-agent';
import {execFile} from 'node:child_process';
import {createHash} from 'node:crypto';
import {existsSync, readFileSync, writeFileSync} from 'node:fs';
import {Type} from 'typebox';

const RECOVERY = process.env.HPLE_RECOVERY === "1";
const PATIENCE = process.env.HPLE_PATIENCE === "1";
const TASK_FILE = process.env.HPLE_TASK_FILE ?? "";
const PACE = process.env.HPLE_PACE ?? "";
const PYTHON = process.env.HPLE_PYTHON ?? "";
const HOME = process.env.HPLE_HOME ?? "";
const VIEW = process.env.HPLE_VIEW === "1";
const MODEL = process.env.HPLE_MODEL === "1";
const UPLOAD = process.env.HPLE_UPLOAD === "1";
const OWN_PROMPT = process.env.HPLE_OWN_PROMPT === "1";
const OUTPUTS = process.env.HPLE_OUTPUTS === "1";
const READER = process.env.HPLE_READER === "1";
const THREAD_FILE = process.env.HPLE_THREAD_FILE ?? "";
const LEVEL = process.env.HPLE_LEVEL ?? "";
const REPEATS = 3;
const PACE_MARKS = [0.4, 0.75];
const MAX_IMAGES = 60;
const MAX_IMAGE_CHARS = 16_000_000; // of base64, in one request
const HEAD_CHARS = 12_000; // shown of a long output: its start
const TAIL_CHARS = 24_000; // and its end, where the last error stands
const MAX_DIFF_CHARS = 3_000;

// tslint:disable-next-line:no-any
type Message = any;

/**
 * Follows failed calls and returns a hint for the model when one repeats.
 */
export class Failures {
	private last = "";
	private count = 0;

	/** Takes one finished call. Returns a hint, or an empty string. */
	observe(tool: string, input: unknown, failed: boolean, output: string): string {
		if (!failed) {
			// Reading or listing between two tries does not make the second one new.
			if (tool !== "read") this.count = 0;
			return "";
		}
		const call = `${tool} ${JSON.stringify(input)}`;
		this.count = call === this.last ? this.count + 1 : 1;
		this.last = call;
		if (this.count >= REPEATS)
			return `This exact call has now failed ${this.count} times. Read the error again and try another way.`;
		if (tool === "edit" && /could not edit file|not found|no such file/i.test(output))
			return "If the file does not exist yet, create it with write. If it does, read it and copy the text to replace exactly.";
		return "";
	}
}

const PASSES = /^(?:[\w .-]{0,40}\()?(?:408|409|425|429|5\d\d)\b|"(?:code|status)"\s*:\s*"?(?:429|5\d\d)\b|degraded function/i;
const NO_CREDIT = /insufficient_quota|credit balance|budget has been exceeded/i;

/**
 * Rewords a failure that passes with time so that pi repeats the request. Pi takes
 * "quota exceeded" and "billing" for an empty account and gives up at once, but
 * Google uses these words for its limits per minute. NVIDIA reports a model that is
 * down for a while as a bad request. Returns undefined if the failure is of another
 * kind, or if the account really is empty.
 */
export function passing(message: string): string | undefined {
	if (!PASSES.test(message) || NO_CREDIT.test(message)) return undefined;
	const words = message.replace(/quota exceeded/gi, "quota reached").replace(/billing/gi, "account");
	// "rate limit" also tells pi that the prompt is not too long. Other failures may
	// be just that, whatever their code, and then pi has to shorten it.
	return `${words} [${/\b429\b/.test(message) ? "a rate limit" : "an outage"}, please retry your request]`;
}

const text = (content: unknown): string =>
	typeof content === "string"
		? content
		: Array.isArray(content)
			? content.map((part) => (part.type === "text" ? part.text : "")).join("\n")
			: "";

const TASK_HEAD = "THE TASK, word for word. It outranks the summary below if they differ.\n\n";

/**
 * Puts the task's own words in front of a compaction summary. The summary is a
 * model's retelling, and after several rounds a retelling of a retelling, so
 * limits and file names get lost. Returns undefined if there is nothing to do:
 * no summary, or the task is still in the conversation.
 */
export function keepTask(messages: Message[], task: string): Message[] | undefined {
	const at = messages.findIndex((m) => m.role === "compactionSummary");
	if (at < 0 || !task.trim()) return undefined;
	if (messages.some((m) => m.role === "user" && text(m.content).includes(task))) return undefined;
	const old = messages[at];
	if (typeof old.summary !== "string" || old.summary.startsWith(TASK_HEAD)) return undefined;
	const summary = `${TASK_HEAD}${task}\n\nTHE WORK SO FAR, summarised. Files already written are still there.\n\n${old.summary}`;
	return messages.map((m, i) => (i === at ? { ...m, summary } : m));
}

/**
 * Replaces the oldest pictures by a line of text once there are too many, or
 * they are too large together. Providers refuse such a request, and since the
 * conversation is sent again each time, it could never recover. Going over the
 * limit clears half of it at once: a picture removed at every step would change
 * the start of the prompt every time, and lose the prompt cache.
 */
export function limitImages(messages: Message[], most = MAX_IMAGES, chars = MAX_IMAGE_CHARS): Message[] | undefined {
	const isImage = (part: Message) => part.type === "image";
	const sizes: number[] = messages.flatMap((m) =>
		Array.isArray(m.content) ? m.content.filter(isImage).map((part: Message) => part.data?.length ?? 0) : [],
	);
	// Replays the conversation, so that the same start always gives the same cut.
	let drop = 0;
	let total = 0;
	sizes.forEach((size, i) => {
		total += size;
		if (i + 1 - drop <= most && total <= chars) return;
		while (drop < i && (i + 1 - drop > most / 2 || total > chars / 2)) total -= sizes[drop++];
	});
	if (!drop) return undefined;
	const gone = { type: "text", text: "[This picture was removed to save space. Open it again if you need it.]" };
	return messages.map((m) => {
		if (!drop || !Array.isArray(m.content) || !m.content.some(isImage)) return m;
		return { ...m, content: m.content.map((part: Message) => (isImage(part) && drop > 0 ? (drop--, gone) : part)) };
	});
}

/** Says once at each of PACE_MARKS how much time is left. */
export class Pace {
	private start: number;
	private end: number;
	private marks: number[];

	constructor(start: number, end: number, now: number) {
		this.start = start;
		this.end = end;
		// A later turn of the same task starts here too; what has passed was said.
		this.marks = PACE_MARKS.filter((mark) => start + mark * (end - start) > now);
	}

	/** Returns a reminder if a mark has passed since the last call, or "". */
	observe(now: number): string {
		const passed = this.marks.filter((mark) => this.start + mark * (this.end - this.start) <= now);
		if (!passed.length) return "";
		this.marks = this.marks.slice(passed.length);
		const minutes = Math.max(1, Math.floor((this.end - now) / 60));
		return (
			`About ${minutes} minutes of working time are left. If a deliverable does not exist yet, ` +
			"write a complete first version of it now, and improve it afterwards."
		);
	}
}

function registerPatience(pi: ExtensionAPI) {
	pi.on("message_end", (event) => {
		const message = event.message as Message;
		if (message.role !== "assistant" || message.stopReason !== "error") return undefined;
		const errorMessage = passing(String(message.errorMessage ?? ""));
		return errorMessage ? { message: { ...message, errorMessage } } : undefined;
	});
}

function registerNotes(pi: ExtensionAPI) {
	const failures = new Failures();
	const [start, end] = PACE.split(",").map(Number);
	const seconds = () => Date.now() / 1000;
	const pace = PACE && end > start ? new Pace(start, end, seconds()) : undefined;
	pi.on("tool_result", (event) => {
		const notes = [
			RECOVERY ? failures.observe(event.toolName, event.input, event.isError, text(event.content)) : "",
			pace?.observe(seconds()) ?? "",
		].filter(Boolean);
		if (!notes.length) return undefined;
		return { content: [...event.content, { type: "text" as const, text: `[harness] ${notes.join(" ")}` }] };
	});
}

const PREAMBLE =
	"You work alone, through tools. Nobody reads along or answers questions, so go on until everything " +
	"that is asked for is done and checked.";

/**
 * Takes Pi's own words out of the system prompt: that it is a coding assistant, and where the
 * manuals of Pi are, which the task's container does not have. What the tools ask for stays.
 */
export function ownPrompt(options: {
	customPrompt?: string;
	selectedTools: string[];
	toolGuidelines: Record<string, string[]>;
	promptGuidelines: string[];
	sections: Record<string, string>;
}): void {
	const rules = [...options.selectedTools.flatMap((name) => options.toolGuidelines[name] ?? []), ...options.promptGuidelines]
		.map((rule) => rule.trim())
		.filter((rule) => rule && !rule.includes("PI_*"));
	options.customPrompt = PREAMBLE;
	options.sections.rules = [...new Set(rules)].map((rule) => `- ${rule}`).join("\n");
}

const CUT = /\n\n\[Showing [^\]]*Full output: ([^\]]+)\]/;

/**
 * Shows a long output with its start and its end. Pi leaves out the start, where the first
 * error stands, and names a file with all of it that commands in the task container cannot open.
 */
export function bothEnds(shown: string, load: (path: string) => string): string {
	const cut = CUT.exec(shown);
	if (!cut) return shown;
	let all: string;
	try {
		all = load(cut[1]);
	} catch {
		return shown;
	}
	const rest = shown.slice(cut.index + cut[0].length); // such as the exit code
	if (all.length <= HEAD_CHARS + TAIL_CHARS) return all.trimEnd() + rest;
	// At the end of a line, unless a line is very long
	const lineEnd = all.lastIndexOf("\n", HEAD_CHARS) + 1;
	const from = lineEnd > HEAD_CHARS / 2 ? lineEnd : HEAD_CHARS;
	const at = all.length - TAIL_CHARS;
	const lineStart = all.indexOf("\n", at) + 1;
	const to = lineStart && lineStart - at < TAIL_CHARS / 2 ? lineStart : at;
	const line = (index: number) => all.slice(0, index).split("\n").length;
	return (
		`${all.slice(0, from).trimEnd()}\n\n[${to - from} characters are left out here, up to line ${line(to)} of ${line(all.length)}. ` +
		`The read tool has all of it, from line ${line(from)} on: ${cut[1]}. Commands cannot open that file.]\n\n` +
		`${all.slice(to).trimEnd()}${rest}`
	);
}

/** Says more in the results of Pi's own tools. */
export function registerOutputs(pi: ExtensionAPI) {
	pi.on("tool_result", (event) => {
		const [first, ...others] = event.content;
		// A script that called the tool gets its result in another form.
		if (event.parentToolCallId || first?.type !== "text") return undefined;
		let words = first.text;
		if (event.toolName === "bash") words = bothEnds(words, (path) => readFileSync(path, "utf8"));
		if (event.toolName === "read") words = words.replace(/^Read image file \[/, `Image ${event.input.path} [`);
		if (event.toolName === "edit" && !event.isError) {
			const diff = String((event.details as { diff?: string } | undefined)?.diff ?? "");
			const more = diff.length > MAX_DIFF_CHARS ? "\n[the rest is not shown]" : "";
			if (diff) words += ` Changed lines, - old and + new:\n${diff.slice(0, MAX_DIFF_CHARS)}${more}`;
		}
		return words === first.text ? undefined : { content: [{ ...first, text: words }, ...others] };
	});
}

interface Answer {
	data?: string;
	mime?: string;
	note?: string;
	error?: string;
}

/** Says why a helper gave no answer, in a way that the model can act on. */
export function silence(script: string, failure: { message: string; killed?: boolean; signal?: string | null } | null): string {
	let why = failure?.message.slice(0, 200) ?? "empty output";
	if (failure?.killed) why = "it took too long";
	else if (failure?.signal === "SIGKILL")
		why = "the file needs more memory than there is here. Look at it in parts, with a script in the task container";
	return `${script} gave no answer (${why})`;
}

/** Runs one of the Python helpers and returns the JSON it prints. */
function helper(script: string, args: string[], signal?: AbortSignal): Promise<Answer> {
	return new Promise((resolve, reject) => {
		const limits = { maxBuffer: 300 * 1024 * 1024, timeout: 300_000, signal };
		execFile(PYTHON, [`${HOME}/${script}`, ...args], limits, (failure, stdout) => {
			let out: Answer;
			try {
				// A library may print a line of its own first.
				out = JSON.parse(stdout.trimEnd().split("\n").pop() ?? "") as Answer;
			} catch {
				reject(new Error(silence(script, failure)));
				return;
			}
			if (out.error) reject(new Error(out.error));
			else resolve(out);
		});
	});
}

const inTask = (path: string) => (path.startsWith("/") ? path : `${process.env.TASK_WORKDIR ?? ""}/${path}`);

const MARK = /^@(base64|text):(\S.*)$/;

/**
 * Replaces each argument that is only `@base64:PATH` or `@text:PATH` by the
 * file's content, at any depth. Typing a file out costs a model thousands of
 * tokens, takes minutes, and is easy to get wrong.
 */
export async function fillFiles(value: unknown, read: (path: string) => Promise<string>): Promise<unknown> {
	if (typeof value === "string") {
		const mark = MARK.exec(value);
		if (!mark) return value;
		const data = await read(mark[2]);
		return mark[1] === "base64" ? data : Buffer.from(data, "base64").toString("utf8");
	}
	if (Array.isArray(value)) return Promise.all(value.map((item) => fillFiles(item, read)));
	if (value && typeof value === "object") {
		for (const [key, item] of Object.entries(value)) (value as Record<string, unknown>)[key] = await fillFiles(item, read);
	}
	return value;
}

const OWN_TOOLS = ["bash", "read", "write", "edit", "view_page", "check_model"];

function registerUpload(pi: ExtensionAPI) {
	const read = async (path: string) => (await helper("container.py", [inTask(path)])).data ?? "";
	pi.on("tool_call", async (event) => {
		if (OWN_TOOLS.includes(event.toolName)) return undefined;
		try {
			// Pi passes a copy, so the content does not enter the conversation.
			await fillFiles(event.input, read);
		} catch (err) {
			return { block: true, reason: `The file could not be read: ${err instanceof Error ? err.message : err}` };
		}
		return undefined;
	});
}

const CHANGES =
	/^(?:create|add|update|edit|write|delete|remove|send|insert|replace|append|upload|rename|modify|submit|approve|reject|assign|close|reopen|save|move|apply|import|patch|publish|cancel|clear|reset|register|upsert|merge|archive|restore|execute)$/;
const READS = /^(?:get|list|read|search|find|query|fetch|show|view|describe|count|lookup|check|download|export|open|load|browse)$/;
// Each of these is a thing as often as an act: `get_record` and `record_result`
const MAY_CHANGE = /^(?:record|request|schedule|draft|mark|set|put|post|copy|comment|reply|forward|share|complete|resolve|sign|log|transition)$/;

/**
 * Whether a call to one of the task's applications would change something there. Its
 * author may say so; otherwise its name does, or the action it is given.
 */
export function changes(tool: string, input: unknown, readOnly?: boolean): boolean {
	if (readOnly) return false;
	const given = (input ?? {}) as Record<string, unknown>;
	const action = ["action", "operation", "method", "command"].map((key) => given[key]).filter((v) => typeof v === "string");
	const words = [tool.replace(/^mcp__.+?__/, ""), ...action]
		.join(" ")
		.replace(/([a-z])([A-Z])/g, "$1 $2")
		.toLowerCase()
		.split(/[^a-z]+/);
	if (words.some((word) => CHANGES.test(word))) return true;
	if (words.some((word) => READS.test(word))) return false;
	return readOnly === false || words.some((word) => MAY_CHANGE.test(word));
}

/** Keeps a session from changing anything in the task's applications. */
export function registerReader(pi: ExtensionAPI) {
	pi.on("tool_call", (event) => {
		if (!event.toolName.startsWith("mcp__")) return undefined;
		const hints = pi.getAllTools().find((tool) => tool.name === event.toolName)?.annotations;
		if (!changes(event.toolName, event.input, hints?.readOnlyHint)) return undefined;
		return { block: true, reason: "You only read here. Say in your reply what has to change, and the engineer will do it." };
	});
}

function registerModel(pi: ExtensionAPI) {
	pi.registerTool({
		name: "check_model",
		label: "Check model",
		description:
			"Measure an IFC model in the task container: schema errors, elements without a shape, pairs of elements that " +
			"overlap (with the depth in mm) and pairs that touch. Uses the real solids, which bounding boxes or a look at " +
			"the numbers cannot replace. Run it after every change to the model.",
		parameters: Type.Object({ path: Type.String({ description: "The .ifc file" }) }),
		async execute(_id: string, params: { path: string }, signal?: AbortSignal) {
			const { note } = await helper("model_check.py", [inTask(params.path)], signal);
			return { content: [{ type: "text" as const, text: note ?? "" }], details: undefined };
		},
	});
}

function registerView(pi: ExtensionAPI) {
	pi.registerTool({
		name: "view_page",
		label: "View page",
		description:
			"Look at a page of a PDF, or at a picture or scan (PNG, JPG, TIFF, BMP, GIF, WebP) in the task container. " +
			"Works even if the container has no PDF program. Large sheets are shrunk to 2000 pixels, " +
			"so give a region to read small text or dimensions.",
		parameters: Type.Object({
			path: Type.String({ description: "The file" }),
			page: Type.Optional(Type.Number({ description: "Page number, from 1" })),
			region: Type.Optional(
				Type.String({
					description: "Part to enlarge, as fractions x0,y0,x1,y1 from the top left corner, e.g. 0.5,0,1,0.5",
				}),
			),
		}),
		async execute(_id: string, params: { path: string; page?: number; region?: string }, signal?: AbortSignal) {
			const args = [inTask(params.path), String(params.page ?? 1), params.region ?? ""];
			const picture = await helper("render.py", args, signal);
			return {
				content: [
					{ type: "text" as const, text: `${params.path}: ${picture.note ?? ""}` },
					{ type: "image" as const, data: picture.data ?? "", mimeType: picture.mime ?? "" },
				],
				details: undefined,
			};
		},
	});
}

type Block = { type?: string; [key: string]: unknown };
type Turn = { role: string; content: string | Block[] };
/** What was sent last: the tools and the system prompt, each message, and up to where thoughts are left out. */
export type Thread = { head: string; messages: string[]; cut: number };

const isThought = (block: Block) => block.type === "thinking" || block.type === "redacted_thinking";

/** A short mark of a value. Cache marks move from request to request and do not count. */
const mark = (value: unknown) =>
	createHash("sha1")
		.update(JSON.stringify(value, (key, v) => (key === "cache_control" ? undefined : v)) ?? "")
		.digest("hex");

/**
 * Leaves out the thoughts that Claude would refuse. Each is signed for the conversation
 * it came from, and newer models answer 400 if the tools, the system prompt or an earlier
 * message have changed since: when `tool_search` loads a tool, when old pictures go, or
 * after a summary. What came before such a change loses its thoughts, and keeps the rest.
 */
export function dropThoughts(
	payload: { system?: unknown; tools?: { name?: string }[]; messages: Turn[] },
	last: Thread | undefined,
): { messages: Turn[]; thread: Thread } {
	const tools = [...(payload.tools ?? [])].sort((a, b) => ((a.name ?? "") < (b.name ?? "") ? -1 : 1));
	const head = mark([payload.system, tools]);
	const messages = payload.messages.map((m) =>
		mark([m.role, typeof m.content === "string" ? [{ type: "text", text: m.content }] : m.content.filter((b) => !isThought(b))]),
	);
	let cut = Math.min(last?.cut ?? 0, messages.length);
	// The reply to the last request stands right behind what was sent then.
	if (last && (last.head !== head || last.messages.some((m, i) => messages[i] !== m)))
		cut = Math.min(last.messages.length + 1, messages.length);
	const kept = payload.messages.map((m, i) => {
		if (i >= cut || m.role !== "assistant" || typeof m.content === "string" || !m.content.some(isThought)) return m;
		const rest = m.content.filter((b) => !isThought(b));
		return { ...m, content: rest.length ? rest : [{ type: "text", text: "(no text)" }] };
	});
	return { messages: kept, thread: { head, messages, cut } };
}

function registerRequests(pi: ExtensionAPI) {
	pi.on("before_provider_request", (event) => {
		// biome-ignore lint/suspicious/noExplicitAny: the body differs between providers
		const payload = event.payload as any;
		if (LEVEL && Array.isArray(payload?.contents))
			return { ...payload, config: { ...payload.config, thinkingConfig: { thinkingLevel: LEVEL } } };
		if (!THREAD_FILE || !Array.isArray(payload?.messages)) return undefined;
		const last = existsSync(THREAD_FILE) ? (JSON.parse(readFileSync(THREAD_FILE, "utf8")) as Thread) : undefined;
		const { messages, thread } = dropThoughts(payload, last);
		writeFileSync(THREAD_FILE, JSON.stringify(thread));
		return { ...payload, messages };
	});
}

// tslint:disable-next-line:no-default-export
export default function registerGuide(pi: ExtensionAPI) {
	if (OWN_PROMPT) pi.on("before_agent_start", (event) => ownPrompt(event.systemPromptOptions));
	if (OUTPUTS) registerOutputs(pi); // before the notes, which stand below a result
	if (PATIENCE) registerPatience(pi);
	if (RECOVERY || PACE) registerNotes(pi);
	if (VIEW) registerView(pi);
	if (MODEL) registerModel(pi);
	if (READER) registerReader(pi);
	if (UPLOAD) registerUpload(pi);
	if (THREAD_FILE || LEVEL) registerRequests(pi);
	if (!TASK_FILE && !VIEW) return;
	const task = TASK_FILE ? readFileSync(TASK_FILE, "utf8") : "";
	pi.on("context", (event) => {
		const kept = keepTask(event.messages, task);
		const messages = VIEW ? limitImages(kept ?? event.messages) ?? kept : kept;
		return messages ? { messages } : undefined;
	});
}
