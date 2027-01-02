# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Changed by the Harness-PLE authors: the supervisor around Pi (`Supervisor`),
# the switches, MCP tool exposure, model limits, and what guide.ts needs.

"""Harness-PLE: a supervised Pi agent (`@earendil-works/pi-coding-agent`).

Pi does the engineering in one session per task. Around it,
`Supervisor` watches for the ways such a session fails to deliver: it ends too
early, it runs out of time in the middle of the work, it reports files that are
missing or damaged, or it breaks a limit that the task states. Each time Pi gets
another turn in the same session, with what was observed. If the model itself does
not answer, the supervisor waits for it, and keeps the time that is meant for the
later passes.
Every addition has a switch (`HPLE_*`); with all of them off, this runs Pi as
the official starter does.

Pi runs in the serve container while the
task's files live in the task container. `task-tools.ts` replaces Pi's built-in
`read`, `write`, `edit`, and `bash` tools with versions that operate on the task
container through `taskbridge.Relay`, and the task's MCP servers are proxied
through the same relay. Pi's agent loop handles model calls, tool execution,
retries, and conversation compaction, returning its last response as the final
message.

The model is configured from the environment variables set by the evaluator in
`models.json` for each task. Claude and Gemini models use their native APIs
under Pi's built-in provider names (`anthropic` and `google`) so Pi's catalog
supplies their limits, thinking support, and image input capabilities. Any other
model uses the OpenAI-compatible `MODEL_BASE_URL` and `MODEL_API_KEY` under a
custom `model` provider with `UNKNOWN_MODEL` limits.
"""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import functools
import json
import os
import pathlib
import posixpath
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Collection

import taskbridge

HERE = pathlib.Path(__file__).resolve().parent
PARTS, PROGRAMS = HERE / "parts", HERE / "tools"  # ours, and those for the model
sys.path.insert(1, str(PARTS))

# pylint: disable=wrong-import-position
import cover  # noqa: E402
import extract  # noqa: E402
import gate  # noqa: E402
import proofread  # noqa: E402
# pylint: enable=wrong-import-position

# npm ci, from package-lock.json
PI = shutil.which("pi") or str(HERE / "node_modules" / ".bin" / "pi")
# pi's --thinking level: off, minimal, low, medium, high, xhigh or max
THINKING = os.environ.get("HPLE_THINKING") or "max"  # the starter's is "max"
# The level after a second reply in a row that hit the output limit
THINKING_LESS = "medium"
# stop pi this long before the deadline (less on short tasks) so its answer
# arrives
STOP_BEFORE_SEC = 90
# The contest allows 100 million tokens per task, and those read from the cache count.
# The work ends at the first number and the last call at the second. What lies above
# is for the request under way and for those that Pi does not report.
TOKENS_WORK, TOKENS_ALL = 90_000_000, 96_000_000
CATALOG_TIMEOUT_SEC = 30
# Pi settings: retry failed requests up to 8 times with exponential backoff
# from 2 s to 60 s (~4 minutes total, versus Pi's 14 s default), set a 1-hour
# HTTP idle timeout so long max-effort thinking is not cut off at 5 minutes,
# and keep `streaming` cache warming so Pi refreshes Claude's prompt cache
# during long commands.
SETTINGS = {
    "defaultProjectTrust": "never",
    "quietStartup": True,
    "cacheWarming": "streaming",
    "retry": {"maxRetries": 8, "baseDelayMs": 2000, "maxAgentDelayMs": 60000},
    "httpIdleTimeoutMs": 3_600_000,
}
# Request features the Google Cloud route for Claude refuses. pi leaves them
# out, and the Anthropic API works without them too.
COMPAT = {
    "supportsStrictTools": False,
    "supportsMidConvoEffort": False,
    "supportsMidConvoSystemMessages": False,
    "supportsMidConvoToolChanges": False,
}
# A model pi's catalog does not know gets these limits; tune them for yours.
UNKNOWN_MODEL = {"input": ["text"], "contextWindow": 128000, "maxTokens": 16384}
# Pi 1.1.0's catalog has no Gemini 4 model and no Helium, so each would run as
# UNKNOWN_MODEL: blind to drawings, and with an eighth of its context. The token limits
# are in docs/models.md of the kit. That they take pictures on this route is assumed.
# `reasoning` stays unset: Pi would send a token budget, which they refuse. guide.ts
# sends the level instead (`GEMINI_LEVELS`).
GEMINI_4 = {
    "input": ["text", "image"], "contextWindow": 1048576, "maxTokens": 65536,
}
# Pi's levels in the words of these models. Without one the gateway takes the highest.
GEMINI_LEVELS = {
    "off": "LOW", "minimal": "LOW", "low": "LOW", "medium": "MEDIUM", "high": "HIGH",
}
# Newer than Pi 1.1.0. Anthropic gives them the limits and the rules of Opus 5.5, which
# the catalog has: they always think, as much as the level says, and take no budget.
CLAUDE_5_6 = {
    "input": ["text", "image"], "contextWindow": 1000000, "maxTokens": 128000,
    "reasoning": True,
    "compat": {"forceAdaptiveThinking": True, "supportsTemperature": False},
    "thinkingLevelMap": {
        "off": None, "minimal": None, "low": "low", "medium": "medium",
        "high": "high", "xhigh": "xhigh", "max": "max",
    },
}
# Pi sends a thinking level only for a model marked `reasoning`. Without the mark
# the model always thinks at its highest level, and "think less" after a cut reply
# changes nothing. Pi lowers a level that is not in the map to the next one it
# knows, so `max` goes out as `high` where `max` is not listed.
THINKS = {
    "reasoning": True,
    "compat": {
        "supportsReasoningEffort": True, "supportsDeveloperRole": False,
    },
}
MODEL_LIMITS = {
    **{
        f"gemini-4-{name}": GEMINI_4
        for name in ("argon", "carbon", "neon", "hydrogen")
    },
    "gemini-helium": GEMINI_4,
    "claude-opus-5-6": CLAUDE_5_6,
    "claude-sonnet-5-6": CLAUDE_5_6,
    # The window is documented by Google and Groq. Output shares it with the
    # prompt, so a reply gets a quarter of it and not the documented maximum.
    "gpt-oss-120b": {
        "input": ["text"], "contextWindow": 131072, "maxTokens": 32768, **THINKS,
        "thinkingLevelMap": {"off": "low"},  # it cannot do without
    },
    # Limits from model catalogs, not from Google. The gateway's own default is
    # `max`; `high` is the lower level.
    "glm-5.2": {
        "input": ["text"], "contextWindow": 1000000, "maxTokens": 64000, **THINKS,
        "thinkingLevelMap": {"max": "max", "medium": "high", "off": "high"},
    },
    # Development only. At `medium` the model thinks until its reply is full, so that
    # goes out as `low`. Its endpoint refuses pictures.
    "nemotron-3.5-super-vl-120b-a12b": {
        "input": ["text"], "contextWindow": 262144, "maxTokens": 32768, **THINKS,
        "thinkingLevelMap": {"medium": "low", "off": "none"},
        "samplingParamsByThinkingLevel": {
            "off": {"chat_template_kwargs": {"enable_thinking": False}},
        },
    },
    # Development only, text only. Its card asks agents to send the second field, and
    # knows a shorter way to think, `medium_effort`.
    "nemotron-3-ultra-550b-a55b": {
        "input": ["text"], "contextWindow": 262144, "maxTokens": 65536, **THINKS,
        "thinkingLevelMap": {"off": "none"},
        "samplingParamsByThinkingLevel": {
            "high": {"chat_template_kwargs": {
                "enable_thinking": True, "force_nonempty_content": True,
            }},
            "medium": {"chat_template_kwargs": {
                "enable_thinking": True, "force_nonempty_content": True,
                "medium_effort": True,
            }},
            "off": {"chat_template_kwargs": {"enable_thinking": False}},
        },
    },
}
# Pi summarises old conversation when the window is nearly full. This many tokens
# beyond the longest reply stay free, or late replies are cut shorter than the
# model allows.
REPLY_MARGIN = 8192
# Time kept for a last call after the work is stopped: at most this many
# seconds, and at most this share of the task's time.
LAST_CALL_SEC, LAST_CALL_SHARE = 900, 0.15
# On a short task that share is too little for a call, so it keeps this long, or
# a quarter of the time. The call is made if it has LAST_CALL_MIN_SEC to work.
LAST_CALL_SHORT_SEC, LAST_CALL_MIN_SEC = 240, 45
EXTRACT_SEC = 240  # for taking the text out of the documents, and a share of the time
EXTRACT_MORE_SEC = 200  # for the file it is at when that is over
# Time kept for the self-check, so that long work cannot use it up. A task too
# short to keep SELF_CHECK_SEC this way keeps nothing.
CHECK_SEC, CHECK_SHARE = 1800, 0.15
MIN_PASS_SEC = 120  # a further pass starts only with this long to work
SELF_CHECK_SEC = 600  # and the self-check only with this long
# The search for a better solution: it starts only with this long before the time of the
# self-check begins, and ends after this long.
BEST_MIN_SEC, BEST_MOST_SEC = 600, 2400
FIX_MARGIN = 60  # for stopping a pass, so that this long is really left
MAX_FIXES = 2  # passes for findings of the gate, each time it looks
MEANT = ("unfinished", "names", "layout", "bare", "clauses")  # findings that the agent may call intended
MAX_CLASH_FIXES = 4  # or this many, as long as each leaves fewer overlaps
MAX_ASKED = 2  # how often the agent is shown the same finding
Point = tuple[str, str, str]  # what a finding is: kind, path, file in the package
# Passes for a session that broke off. A few in a row without progress mean that
# more will not help; a long task may still need several, spread over hours.
MAX_RESUMES, MAX_RESUMES_IN_A_ROW = 8, 3
# New sessions for work whose replies keep being cut off. The old conversation
# leads the model back into the same long thought, an empty one does not.
MAX_RESTARTS, RESTART_MIN_SEC = 2, 600
RESUME_WAITS_SEC = (20, 120, 600)  # when the model could not be reached
# With PATIENCE these take the place of the line above. Pi repeats a failed request
# by itself for about 4 minutes. After that the supervisor waits, and asks the model
# for one word before it sends the long conversation again.
OUTAGE_WAITS_SEC = (30, 60, 120, 300)
PROBE_SEC = 180  # the longest to wait for that word
PROBES_IN_A_ROW = 3  # then the session is tried, in case only the small request fails
MAX_OUTAGE_SEC = 7200  # the longest outage to wait out if the task has no time limit
# How long a request may stay silent before Pi drops and repeats it, as a share of
# the task's time: never less than Pi's own default, never more than SETTINGS has.
SILENCE_SHARE, SILENCE_MIN_SEC = 0.1, 300
UNSTEADY = 0.1  # with more of the time lost than this, the score says little
# If none of the files a task names exists after this share of the working time,
# the agent is stopped and told to write a first version.
DRAFT_SHARE = 0.35
# Failed requests by words in Pi's message: these first, whatever the status code.
# NVIDIA reports a model that is down as 400, and OpenAI an empty account as 429.
ERROR_SIGNS = {
    "no_credit": ("insufficient_quota", "credit balance", "budget has been exceeded"),
    "degraded": ("degraded function",),
}
# And these if there is no status code.
ERROR_WORDS = {
    "timeout": ("timed out", "timeout"),
    "rate_limit": ("rate limit", "too many requests"),
    "overload": ("overloaded", "exhausted", "unavailable", "capacity"),
    "broken_stream": ("without finish_reason", "terminated", "premature"),
    "connection": ("connection", "network", "fetch failed", "socket"),
}
REFUSED = ("400", "413", "422")  # the request is at fault: waiting changes nothing
DENIED = ("401", "402", "403", "404", "no_credit")  # the account or the model's name
# The model was there and wrote, but its provider ended the reply: a filter took it for
# a copy of a protected text or for harmful, or a tool call in it was not valid.
STOPPED = "blocked"
PROGRESS = 5  # replies that make a pass count as progress
NOTE = (
    "You are working on an engineering task. Your tools act on the task's Linux"
    " container, whose working directory is {workdir}; it has no internet"
    " access. Read the whole instruction and the files it points to, put every"
    " deliverable exactly where and in the format the instruction asks, and"
    " check what you wrote. When you are done, reply with a short summary of"
    " what you delivered and where."
)
# Takes the place of the last sentence of NOTE.
SHORT_ANSWER = " When you are done, reply with a short summary"
FULL_ANSWER = (
    " Your last reply is judged together with the files, so it has to stand on its"
    " own. Begin with the conclusion the task asks for. Then give the main results"
    " with units and the documents they rest on, what is unresolved or could not"
    " be verified, and every file or record you delivered and where. Leave out how"
    " you worked."
)
TIME_NOTE = (
    " You have about {minutes} minutes in all; leave time to finish the"
    " deliverables."
)
APPLIES_NOTE = (
    " Before a result or a decision rests on a report, a test, a calculation or an"
    " approval, check that it belongs to what is really there: the same material,"
    " product, place, revision and date, and every condition it was given under met. If"
    " it does not, or nothing shows it, say so where the result stands, do not present"
    " the result as settled, and name what is needed and from whom."
)
REQUIREMENTS = "/tmp/requirements.csv"
REQUIREMENTS_NOTE = (
    " Before you design or calculate, find out which documents govern. The files"
    " can hold superseded revisions, drafts and documents that do not apply:"
    " compare revision, date and status. Then write {path} with one line per"
    " requirement that can be tested: requirement, limit with unit, the case it"
    " holds for, source file with revision and clause or page, and whether it is"
    " hard. Take each limit from its source, never from memory. Where two sources"
    " differ, note both, which one governs and why. Work against this list, add"
    " what you find later, and let your check scripts read it."
)
READ_DIR = "/tmp/documents"  # the texts of the documents, and the list made of them
DRAWINGS_NOTE = (
    " You can see pictures. Look at drawings, scans and photos with view_page"
    " instead of relying on extracted text, which loses lines, symbols and"
    " positions, and enlarge a region before you read a dimension from it. Look"
    " at the drawings and pages you produce in the same way."
)
LIMITS_NOTE = (
    " First make the design meet every hard limit the task and its codes set, in"
    " every case they name: one broken limit can make the whole result"
    " worthless. Only then improve cost or efficiency, and check all limits"
    " again after each change. Let scripts do the arithmetic, the geometry and the"
    " search for a better design. Keep only the margin that rounding and tolerances"
    " need, since a larger one costs money."
)
DRAFT_NOTE = (
    " Before you search for the best solution, write a simple one that is complete"
    " and valid in every deliverable. Then improve it in steps, and replace a"
    " deliverable only by one that passes your checks. Unfinished work counts"
    " for nothing, however good its plan."
)
SYMBOLS_NOTE = (
    " Symbols on a drawing can be turned or mirrored, and a short label beside"
    " one can change its meaning. Tell symbols apart by the shape and the label"
    " that the legend gives, never by direction. If you read shapes from a vector"
    " file with a script, run it on the legend first, then check its result for"
    " one area by itself. If your counts differ from a schedule almost"
    " everywhere, suspect your reading of the symbols before the schedule."
)
MODEL_NOTE = (
    " Building models (IFC) have to be right in three dimensions: run check_model"
    " on a model you deliver after every change to it."
)
SEARCH_NOTE = (
    " If the result is a layout, a set of routes or another choice among very many"
    " possibilities, do not place it by hand and do not try only a few shapes. Write a"
    " program that searches: take as possible positions the starts, the ends and the"
    " faces of every obstacle moved by the distance it needs, find the cheapest valid"
    " way for one item at a time, with the rules inside the search, then take items out"
    " and lay them again in other orders until nothing gets cheaper. Write a second"
    " script that shares no code with the first, reads only the delivered files and"
    " tests every rule. Hand in the first result that breaks no rule, then improve it."
    " If a rule is still broken at the end, say which."
)
UPLOAD_NOTE = (
    " When a tool of the task takes a file's content, give @base64:/path/to/file"
    " or @text:/path/to/file as the whole argument and the content is filled in."
    " Never type a file out."
)
FILE_MAP = "{task}\n\n## Files at the start (listed by the harness)\n{files}"
TOOLS = (
    "{task}\n\n## Installed in the container (listed by the harness)\n{tools}\nUse"
    " these to read and write Office, PDF, DXF and IFC files. Parsing or writing"
    " such a format by hand is slow and often ends in a damaged file."
)
TOOLS_DIR = "/tmp/tools"
# The descriptions of the tools go out with every request. An office server can have
# hundreds, which alone fill most of a window. So the servers whose tools the model sees
# at once may take this many characters together, and it searches in the larger ones.
MAX_SHOWN = 60_000
MAX_NAMES = 16_000  # characters of tool names in the first prompt
ASK_SERVER_SEC = 30  # for one answer of a server about its tools
ASK_AGAIN_SEC = (0, 10, 30)  # the pauses before each try; one may still be starting
ON_DEMAND = (
    "{task}\n\n## Applications with more tools than are shown (listed by the harness)\n"
    "These tools are there, but not loaded. Call tool_search with the names of those you"
    " need: from your next call on they are normal tools.\n{names}"
)
WRITER = (
    "{task}\n\n## A program for writing building models (put there by the harness)\n"
    "{path} is a Python module without dependencies that writes sound IFC4 files, with"
    " units, storeys, bodies, openings, systems and properties. Use it for a model that"
    " you make from the beginning. To change a model that exists, open it with a"
    " library instead. How to use it:\n\n{help}"
)
SYMBOLS = (
    "{task}\n\n## A program for reading symbols (put there by the harness)\n"
    "`python3 {path} DRAWING.pdf` lists the symbols that a vector PDF draws: groups of"
    " short lines, sorted by shape however they are turned, mirrored or scaled, with"
    " their number on each page. `python3 {path} DRAWING.pdf PAGE [X0 Y0 X1 Y1]` adds the"
    " place of each one and the words beside it. `python3 {path} DRAWING.pdf --rooms"
    " PATTERN TABLE.csv` counts them per room and writes one row per symbol; PATTERN is a"
    " regular expression for the room numbers on the plan. Run it on the legend first, to"
    " learn which name stands for what; a label beside a symbol and a dashed or paler"
    " line can change the meaning. Check one room against the picture or the lines"
    " themselves. Python can also import it: `find(path, rooms=PATTERN)` returns the"
    " symbols of each page as dicts. It does not know scope, notes, match lines or"
    " enlarged plans: those rules come from the notes of the drawings."
)
ROUTER = (
    "{task}\n\n## A program for routes (put there by the harness)\n"
    "{path} is a Python module that finds the cheapest axis-parallel routes for pipes,"
    " ducts and trays around the objects of a building model, and measures clearances,"
    " also of routes made otherwise. Use it if it fits the task; the rules, and which"
    " objects they concern, come from the task's own files. How to use it:\n\n{help}"
)
RESTORED = (
    "Note: {names} was missing or damaged at the end, so the harness put back the"
    " last sound version."
)
OVERDUE = "a first version is due and no deliverable exists"
CUT_OFF = "the reply was longer than the model's output limit"
AWAY = "the model could not be reached"
BLOCKED = (
    "the service did not let your last reply through, because a tool call in it was not"
    " valid or because it quoted too much of a source; use short quotes and your own"
    " words"
)
EMPTY = "the last reply was empty"
RESUME = (
    "Your last turn broke off before you finished ({reason}). Files you wrote"
    " are still there. Look at what exists, continue from there, and finish the"
    " task."
)
# Saying only "continue" makes a model start the same long thought again.
RESUME_CUT = (
    "Your last reply broke off at the output limit before it was finished, and what"
    " you had worked out in it is lost. Thinking it through again will end the same"
    " way. Your next reply must be a tool call: a script that does the arithmetic"
    " or the search for one part of the work and prints the result. Go on from what"
    " it prints, one such step at a time. Files you wrote are still there."
)
RESUME_CUT_AGAIN = (
    "It happened again: the reply was cut off and its content is lost. Stop"
    " looking for the best answer. Right now, without further thought, call a tool"
    " that writes every deliverable from a simple solution, even one that is not"
    " the best. Then test it against each limit with a script, correct what fails,"
    " and only after that improve it in small steps."
)
DRAFT = (
    "You were stopped because much of the working time is gone and none of these"
    " files exists:\n\n{points}\n\nWrite a complete first version of all of them"
    " now, in the required format, from the simplest solution that can meet the"
    " rules. Use what your scripts have already found and do not start a new"
    " search. Then test the files against each limit with a script, correct what"
    " fails, and use the time that is left to improve them in small steps."
)
RESTART = (
    "This is a fresh start. {why} Its files"
    " are still there, and its scripts may be in /tmp.\n\n{files}\n\n{how}First look at"
    " what exists, and"
    " keep what is sound. Then make sure that every deliverable exists in a simple,"
    " complete and valid version, written by scripts. Only then test it against the"
    " limits and improve it, one part at a time.\n\n## Task\n{task}"
)
RESTART_CUT = (
    "An earlier attempt at the task below kept writing"
    " replies longer than the model's output limit, and those were lost."
)
RESTART_REFUSED = (
    "The conversation of an earlier attempt at the task below cannot be continued."
)
SMALL_STEPS = "Work in small steps, each a short thought and one tool call. "
PROBE = "Reply with the single word READY."
PROBE_NOTE = "You answer in one word."
LEFT_FILES = "Files the earlier attempt wrote or changed:\n{files}"
LEFT_NOTHING = "It left no deliverable."
# For a model that can write only a little in one reply, thinking included
SHORT_REPLIES = 32_768
SHORT_REPLY_NOTE = (
    " One reply of yours, thinking included, can hold about {words} words. A longer"
    " one is cut off and lost. So never work out a layout, a search or a long"
    " calculation in your head: after a short thought, write a script for it."
    " Write a long file in parts, over several calls."
)
LAST_CALL = (
    "Time is nearly up: about {minutes} minutes are left. Stop exploring."
    " Make sure every deliverable exists in its required place and format with"
    " the best results you have, and say plainly in it what is incomplete. Then"
    " reply with a summary of what you delivered and where."
)
LAST_CALL_MISSING = (
    "\n\nThese files do not exist yet:\n\n{points}\n\nYour next tool call must write"
    " them, with a script that runs in seconds, from the simplest solution you"
    " have. Do not write another search or solver."
)
FIX = (
    "An automatic check of your files found the points below. It only compares"
    " your files with the wording of the task, its documents and its building models,"
    " so a point can be"
    " wrong: a path may be optional, an example, a working file, or a place in an"
    " application, and a blank may be there for others to fill in."
    "\n\n{points}\n\nFix each real problem. For each of the others, reply with a"
    " line `NOT NEEDED: <path>` and the reason. End with the complete summary of"
    " what you delivered and where, because this reply replaces your earlier"
    " one."
)
FIX_AGAIN = (
    "These points are still there:\n\n{points}\n\nDo not analyse further. Write"
    " the simplest complete version of each file now, from the results you have,"
    " and list the files afterwards. If one is really not asked for, reply with"
    " a line `NOT NEEDED: <path>` and the reason. End with the complete summary"
    " of what you delivered and where."
)
SELF_CHECK = (
    "Before the work is handed in, test it against the task.\n\n1. Read the task"
    " statement again, and the source files that set limits. {listing}\n2."
    " {testing}\n3. Copy the"
    " deliverables to a folder in /tmp. Fix every failure, hard limits first,"
    " and run the whole script again, because a fix can break something else. If"
    " a change leaves more failures than before, restore the copy.\n\nChange"
    " nothing that passes. Then reply with the complete summary of what you"
    " delivered and where, with the main results and assumptions. Its first"
    " sentence is the engineering conclusion. Do not mention this check, its"
    " script or the copies, not even to say that all is well. State plainly"
    " any requirement that still fails. This reply replaces your earlier one."
)
TEST = (
    "Write a script in /tmp that opens the delivered files themselves, not your"
    " working data, recomputes each value and prints for each requirement the"
    " value, the limit and PASS or FAIL, for every case the task names. Check"
    " what a script cannot test by opening the file and looking."
)
SECOND_WAY = (
    " A test that repeats the formula of your solution repeats its mistake. So work"
    " out every result that decides something by another way than before: put all"
    " values into m, N and s first, use another formula or a table, or go back from"
    " the result to what was given. Then ask whether its size makes sense for a real"
    " thing of this kind. If a result uses less than a tenth of what its limit allows,"
    " or is more than ten times better than demanded, suspect the units or a wrong"
    " value, and find the reason before you write PASS. If no limit at all comes"
    " close, something in the calculation is probably wrong."
)
BEST = (
    "The task asks for the best solution, such as the cheapest. Before the work is"
    " handed in, try to beat yours. Assume that a better one exists and that your"
    " search could not see it.\n\n1. Write to {path} what your search took for"
    " granted: every option that it left out, with the rule that excludes it, and"
    " everything it kept fixed or equal, such as one size for all items.\n2. For each"
    " line open the source again and copy the words that demand it, with the items,"
    " the range or the case they hold for. Compare ranges and positions with numbers,"
    " in a script: a rule for one item says nothing about the one beside it. What no"
    " source demands is an assumption of your own.\n3. Search again by script without"
    " those assumptions. Give each item every option that the sources allow for it,"
    " and compare the combinations, all of them if their number permits, otherwise"
    " with a method that cannot miss the best one or with many different starts.\n4."
    " Test a better solution against every limit. Replace yours only if it meets them"
    " all, and then update every deliverable that depends on it. A solution that"
    " breaks a limit is worth nothing, however cheap it is. If there is no better one,"
    " change nothing.{check}\n\nThen reply with the complete summary of what you"
    " delivered and where, with the main results and assumptions, because this"
    " reply replaces your earlier one. Its first sentence is the engineering conclusion. Call the"
    " solution the best only if the search compared all that the sources allow;"
    " otherwise say what it compared. Do not mention this step or its file."
)
# What the self-check adds to BEST if both are one turn
BEST_CHECK = (
    "\n5. Then test what you deliver against the task, whether it changed or not. Read"
    " the task statement again. {listing} {testing} Fix every failure, hard limits"
    " first, and run the whole script again, because a fix can break something else."
    " State plainly any requirement that still fails."
)
OPEN = (
    "An automatic check still finds things that go through each other. Solve that"
    " first, for all of them at once, unless one is meant so: choose a new layout if"
    " small corrections have only moved the problem.\n\n{points}\n\n"
)
COVER_MIN_SEC = 420  # for going through the documents that no list names
MAX_COVERS = 2  # how often the agent hears which documents are left
UNNAMED = (
    "These documents of the task are named nowhere in it:\n\n{documents}\n\nOpen each"
    " of them, one after the other, and read it to the end, also notes, tables and"
    " footnotes. If a document demands nothing or does not govern, add one line that"
    " names it and says why.\n\n"
)
LEFT_OUT_PATH = "/tmp/left_out.txt"
LEFT_OUT = (
    "These sentences demand something with a number, and no line of your list has"
    " them, or the line with that clause has another value:\n\n{sentences}\n\n{more}A script picked them by their words, so judge each one"
    " in its place: does it govern, and does it concern what you hand in? The wording"
    " around it can hold demands without a number too.\n\n"
)
COVER = (
    "Your list of requirements is not complete yet. {lists}{gaps}Add to {path} every"
    " requirement you find there that can be tested and that concerns what you hand in:"
    " limits, sizes, clearances, quantities, sequences, tests, formats. One line each,"
    " with value, unit, case, source file and place; never two demands in one line."
    " Then do the same for"
    " the statement of the task itself.\n\nAfter that, compare each new line with"
    " your design. Where the design does not meet it, change the design and every"
    " deliverable that depends on it. If the task asks for a list of requirements,"
    " bring the delivered one up to date by script: every line that counts has to be"
    " in it, in the columns that the task prescribes.\n\nThen reply with the complete"
    " summary of what you delivered and where, with the main results and assumptions,"
    " because this reply replaces your earlier one. Its first sentence is the"
    " engineering conclusion. Do not mention this check."
)
# The same for a memo, which answers questions and does not have to meet every rule
COVER_MEMO = (
    "Before the draft goes out, make sure that nothing in the files was overlooked."
    " {lists}{gaps}Add to {path} every fact you find there that supports, changes or"
    " contradicts an answer, and every requirement on what you hand in. One line each,"
    " with value, unit, source file and place; never two in one line. Then add one line"
    " for each question and demand in the statement of the task itself.\n\nAfter that,"
    " compare each new line with what you wrote. Correct what it contradicts, answer"
    " what is still open, and add what the reader needs in order to act, with its"
    " source. Leave out what changes nothing for the reader. If the task asks for a list"
    " of requirements, bring the delivered one up to date as well, in the columns that"
    " the task prescribes.\n\nThen reply with the complete summary of what you delivered"
    " and where, with the main results and assumptions, because this reply replaces your"
    " earlier one. Its first sentence is the engineering conclusion. Do not mention this"
    " check."
)
CRITIC_MIN_SEC = 420  # for reading a memo and for correcting it
CRITIC_SHARE = 0.5  # of that time, for the reading
CRITIC_NOTE = (
    "You are the senior engineer who signs what others have written. You read a draft"
    " against the request and its sources before it goes out. Your tools act on the"
    " task's Linux container, whose working directory is {workdir}; it has no internet"
    " access. You change nothing, neither files nor records in an application."
)
CRITIC = (
    "An engineer has finished the task below. Read the result as the person who has to"
    " act on it, and find what is missing or wrong.\n\nThe engineer wrote or changed"
    " these files:\n\n{files}\n\n1. Write down every question and demand in the task,"
    " also those in a half sentence.\n2. Open the sources yourself, all that the task"
    " came with, before you open the draft. Note each fact that changes the answer: a"
    " limit, a condition, a contradiction between two sources, a superseded document, a"
    " value that cannot be right, a date, a person who decides.\n3. Now open the draft."
    " Check for each question whether it is answered, and for each fact of step 2"
    " whether the draft states it with its value and source and draws the consequence."
    " Work out again the numbers that the decision rests on.\n4. Check that the draft"
    " decides clearly, says under which conditions, what is not known, and who has to do"
    " what by when. If the task asks for something to be done in an application, look"
    " whether it is done.{time}\n\nReply with a numbered list, the most important point"
    " first, 15 at most. Each point says what is missing or wrong, where the source says"
    " it, with the words or values of the source, and what the draft should say. Leave"
    " out style and praise. If nothing is missing, reply with the single word PASS."
    "\n\n## The engineer's summary\n{summary}\n\n## Task\n{task}"
)
CRITIC_FOUND = (
    "A senior engineer has read your result against the task and its sources before it"
    " goes out. These points are open:\n\n{points}\n\nThe reader can be wrong, so look"
    " at the source for each point. Where it is right, correct or complete the"
    " deliverable itself, not only your reply, and keep what was good: the facts that"
    " count with value and source, a clear decision and its conditions. If something has"
    " to be done in an application, do it. Then open the finished file once and read it"
    " from start to end: numbers, names and conclusions must agree throughout.\n\nThen"
    " reply with the complete summary of what you delivered and where, with the main"
    " results and assumptions, because this reply replaces your earlier one. Its first"
    " sentence is the engineering conclusion. Do not mention the reader."
)
RUN_ALONE = (
    " A program among the deliverables will be started by others, on a fresh copy of"
    " the task's files. So copy them to a new folder in /tmp, without anything you made"
    " except the program, start it there as the task says, and test what it writes."
)
BEST_PATH = "/tmp/assumptions.md"  # what the search for the best took for granted
# What a task calls the best. Words such as "minimum" are not among them, since they
# mostly stand for a limit.
_BEST = re.compile(
    r"\b(?:cheapest|lightest|most economical"
    r"|(?:lowest|least|smallest|minimum|minimal|low)[- ]"
    r"(?:(?:total|overall|capital|installed|life[- ]cycle|annual|possible) )*"
    r"(?:costs?|price|weight|mass|tonnage|expense)"
    r"|minimi[sz](?:e|es|ed|ing)|optimi[sz](?:e|es|ed|ing|ation)|optimal|optimum"
    r"|shortest (?:\w+ )?(?:routes?|paths?|lengths?|runs?|way)"
    r"|fewest|(?:costs?|weighs?) (?:the least|as little as)"
    r"|as (?:cheap|light|low|short|few|small) as possible)\b",
    re.I,
)
LIST_ALL = (
    "List every requirement that can be tested: limits, quantities, clearances,"
    " units, formats, names, and agreement between files. Mark the hard limits."
)
LIST_AGAIN = (
    "Compare them with {path}: correct a limit that was misread or taken from a"
    " superseded document, and add what is missing, also quantities, formats, names"
    " and agreement between files. Write the list now if it does not exist."
)
LATE = (
    "The time for the main work is over. If a deliverable is missing or unfinished,"
    " complete it first, in the simplest way that is valid.\n\n"
)
PACKED = (
    "Note: {names} was missing at the end, so the harness packed it from the"
    " files written for the task."
)
CRITIC_TIME = " You have about {minutes} minutes."
GO_ON = "Your last turn broke off before you finished ({reason}). Go on from there."


@dataclasses.dataclass(frozen=True)
class Switches:
  """What this harness adds to the starter. Each part can be turned off."""

  mcp_direct: bool = False  # show MCP tools to the model as normal tools
  mcp_search: bool = False  # but of servers with very many only their names
  model_limits: bool = False  # real limits for models Pi does not know
  drawings: bool = False  # the view_page tool, for a model that can see
  keep_task: bool = False  # the task's own words outlive compaction
  file_map: bool = False  # the first prompt lists the files, unasked
  model_check: bool = False  # the check_model tool, if the task has IFC models
  model_writer: bool = False  # a module that writes IFC files, for such tasks
  router: bool = False  # a module that finds routes through a model, for such tasks
  symbols: bool = False  # a program that lists the symbols of a PDF drawing
  search: bool = False  # the prompt on searching for a layout by program
  uploads: bool = False  # file arguments of MCP tools by name, not typed out
  limits_first: bool = False  # the prompt on hard limits before cost
  requirements: bool = False  # a list of limits with their sources comes first
  draft: bool = False  # a first version early; stopped if there is none
  tools: bool = False  # the first prompt lists libraries and programs
  full_answer: bool = False  # ask for a final reply that stands on its own
  own_prompt: bool = False  # a system prompt for engineering, not Pi's for coding
  outputs: bool = False  # both ends of a long output, and what an edit changed
  recovery: bool = False  # hints on repeated failures; resume a broken session
  restart: bool = False  # an empty session when replies keep being cut off
  patience: bool = False  # wait out a model that is away or limits its rate
  pace: bool = False  # reminders of the time left
  gate: bool = False  # check the files at the end; a last call before time is up
  proofread: bool = False  # the gate looks for blanks, wrong names and broken files
  clashes: bool = False  # the gate finds pipes and ducts that go through something
  bare: bool = False  # the gate finds building models with hardly anything in them
  layout: bool = False  # the gate compares tables and data with their older versions
  keep_files: bool = False  # restore a deliverable that a later pass broke
  best: bool = False  # one turn to beat the result, if the task wants the best
  applies: bool = False  # the prompt on reports that belong to something else
  clauses: bool = False  # the gate looks up the clauses that a list cites
  token_limit: bool = False  # stop before the contest's limit of tokens per task
  cover: bool = False  # a turn for documents that no list of requirements names
  sweep: bool = False  # and for the demands in them that no list has
  critic: bool = False  # a fresh session reads a memo before it is handed in
  run_alone: bool = False  # the test starts a delivered program on a fresh copy
  self_check: bool = False  # one turn to test the result against the task
  one_turn: bool = False  # that turn is part of `best`, if there is one
  second_way: bool = False  # that test calculates by another way than the work

  @classmethod
  def from_environment(cls) -> Switches:
    """Reads `HPLE_<NAME>`; a switch is on when its value is "1"."""
    return cls(**{
        f.name: os.environ.get(f"HPLE_{f.name.upper()}") == "1"
        for f in dataclasses.fields(cls)
    })

  @property
  def supervised(self) -> bool:
    """Whether a session can get another turn, so that Pi must save it."""
    return (
        self.recovery
        or self.patience
        or self.gate
        or self.best
        or self.cover
        or self.critic
        or self.self_check
        or self.draft
    )

  @property
  def looks(self) -> bool:
    """Whether the supervisor needs to know which files the task starts with."""
    return (
        self.gate or self.file_map or self.keep_files or self.draft
        or self.cover or self.critic
    )


def reserve(total: float | None, seconds: float, share: float) -> float:
  """Returns how long to keep free: `seconds`, or less on a short task."""
  return seconds if total is None else min(seconds, total * share)


def check_time(total: float | None, on: Switches) -> float:
  """Returns how long to keep free for the self-check; 0 on a short task."""
  if total is None or not on.self_check:
    return 0
  kept = reserve(total, CHECK_SEC, CHECK_SHARE)
  return kept if kept >= SELF_CHECK_SEC else 0


def plan(session: taskbridge.Session, on: Switches) -> tuple[float, float]:
  """Divides the task's time.

  Returns:
    How many seconds before the deadline the work ends so that a last call is
    possible, and how many before it the first part of the work ends, which is
    earlier if there is a self-check.
  """
  total = session.time_left()
  last_call = reserve(total, STOP_BEFORE_SEC, 0.25)
  if on.gate:
    last_call = max(
        reserve(total, LAST_CALL_SEC, LAST_CALL_SHARE),
        reserve(total, LAST_CALL_SHORT_SEC, 0.25),
    )
  return last_call, last_call + check_time(total, on)


def reading_notes(
    session: taskbridge.Session, switches: Switches, sees: bool, reply_tokens: int
) -> str:
  """Returns the notes on long replies and on drawings, which both engineers get."""
  text = ""
  if switches.recovery and 0 < reply_tokens <= SHORT_REPLIES:
    # A token is about two thirds of a word.
    text += SHORT_REPLY_NOTE.format(words=reply_tokens * 2 // 3 // 1000 * 1000)
  if switches.drawings and sees:
    text += DRAWINGS_NOTE
  if switches.drawings and has_drawings(session):
    text += SYMBOLS_NOTE
  return text


def note(
    session: taskbridge.Session,
    switches: Switches = Switches(),
    sees: bool = False,
    reply_tokens: int = 0,
) -> str:
  """Returns the text appended to Pi's system prompt for a task.

  Args:
    session: Active task session.
    switches: The parts of the harness in use.
    sees: Whether the model takes pictures.
    reply_tokens: The most it can write in one reply; 0 if that is not known.

  Returns:
    `NOTE` for the task's workdir and the notes of the switches that are on,
    plus `TIME_NOTE` when the task has a limit. The minutes are those the agent
    really has: time that `plan` keeps back is not promised to it.
  """
  left = session.time_left()
  text = NOTE.format(workdir=session.workdir)
  if switches.full_answer:
    text = text[: text.index(SHORT_ANSWER)] + FULL_ANSWER
  if switches.limits_first:
    text += LIMITS_NOTE
  if switches.requirements:
    text += REQUIREMENTS_NOTE.format(path=REQUIREMENTS)
  if switches.applies:
    text += APPLIES_NOTE
  if switches.draft:
    text += DRAFT_NOTE
  text += reading_notes(session, switches, sees, reply_tokens)
  if switches.model_check and has_models(session):
    text += MODEL_NOTE
  routed = switches.router and has_models(session) and wants_routes(session)
  if switches.search and has_layout(session) and not routed:  # ROUTER says it too
    text += SEARCH_NOTE
  if switches.uploads and session.mcp_servers:
    text += UPLOAD_NOTE
  if left is None:
    return text
  if switches.gate or switches.self_check:
    left -= plan(session, switches)[1]
  return text + TIME_NOTE.format(minutes=int(left // 60))


def has_models(session: taskbridge.Session) -> bool:
  """Whether the task speaks of IFC models; the tool is no use to others."""
  return bool(re.search(r"\bIFC(?:\d\w*)?\b", session.instruction, re.I))


def has_layout(session: taskbridge.Session) -> bool:
  """Whether the task may ask to place or route things."""
  words = r"\b(?:re)?rout(?:es?|ed|ing)\b|\blay(?:outs?|(?:ing)? out)\b|\bclash(?:es)?\b"
  return bool(re.search(words, session.instruction, re.I))


def wants_routes(session: taskbridge.Session) -> bool:
  """Whether the task asks for ways of pipes, ducts, trays or the like."""
  return bool(re.search(r"\b(?:re)?rout(?:es?|ed|ing)\b", session.instruction, re.I))


def wants_best(session: taskbridge.Session) -> bool:
  """Whether the task asks for the best of many solutions, such as the cheapest."""
  return bool(_BEST.search(" ".join(session.instruction.split())))


def has_drawings(session: taskbridge.Session) -> bool:
  """Whether the task speaks of drawings, so that symbols may matter."""
  return bool(
      re.search(r"\bdrawings?\b|\bsymbols?\b|\.(?:dxf|dwg)\b", session.instruction, re.I)
  )


def provider() -> tuple[str, dict[str, Any]]:
  """Returns the Pi provider name and its `models.json` entry.

  Returns:
    A tuple of `(provider_name, provider_config)`.
  """
  if os.environ.get("ANTHROPIC_BASE_URL"):
    return "anthropic", {
        "baseUrl": os.environ["ANTHROPIC_BASE_URL"],
        "api": "anthropic-messages",
        "apiKey": "$ANTHROPIC_API_KEY",
        "compat": COMPAT,
    }
  if os.environ.get("GOOGLE_GEMINI_BASE_URL"):
    return "google", {
        "baseUrl": os.environ["GOOGLE_GEMINI_BASE_URL"] + "/v1beta",
        "api": "google-generative-ai",
        "apiKey": "$GEMINI_API_KEY",
    }
  return "model", {
      "baseUrl": os.environ["MODEL_BASE_URL"],
      "api": "openai-completions",
      "apiKey": "$MODEL_API_KEY",
  }


def in_catalog(name: str, model: str, env: dict[str, str]) -> bool:
  """Checks whether Pi's built-in model catalog recognizes `model`.

  If the probe hangs beyond `CATALOG_TIMEOUT_SEC` or fails, returns `False` so
  the model is configured explicitly with `UNKNOWN_MODEL` limits.

  Args:
    name: Provider name (`anthropic`, `google`, or `model`).
    model: Model identifier string.
    env: Subprocess environment variables for the Pi CLI probe.

  Returns:
    `True` if `(name, model)` appears in `pi --list-models`, else `False`.
  """
  try:
    out = subprocess.run(
        [PI, "--offline", "--list-models", model],
        env=env,
        capture_output=True,
        text=True,
        timeout=CATALOG_TIMEOUT_SEC,
        check=False,
    ).stdout
  except (subprocess.TimeoutExpired, OSError):
    return False
  return any(line.split()[:2] == [name, model] for line in out.splitlines())


async def crowded(session: taskbridge.Session) -> dict[str, list[str]]:
  """Returns the servers with too many tools to show, and the names of these.

  The smallest servers are shown as long as there is room. One that does not say what
  it has counts as large: a search costs little, and too many tools the whole window.
  """
  few = asyncio.Semaphore(4)  # the evaluator answers eight requests at a time

  async def ask(server: dict[str, Any]) -> tuple[int, str, list[str]]:
    name, kind = server["name"], ""
    for pause in ASK_AGAIN_SEC:
      await asyncio.sleep(pause)
      client = taskbridge.MCPClient(
          session, server["url"], timeout_sec=ASK_SERVER_SEC
      )
      try:
        async with few:
          await client.initialize()
          tools = await client.list_tools()
        return len(json.dumps(tools)), name, [t["name"] for t in tools]
      except taskbridge.Cancelled:
        raise
      except Exception as exc:  # pylint: disable=broad-except
        kind = type(exc).__name__
    await session.log(f"harness: a server did not list its tools: {kind}")
    return MAX_SHOWN + 1, name, []

  room, large = MAX_SHOWN, {}
  for size, name, tools in sorted(
      await asyncio.gather(*map(ask, session.mcp_servers))
  ):
    room -= size
    if room < 0:
      large[name] = tools
  return large


def names_on_demand(large: dict[str, list[str]]) -> str:
  """Lists the tools that are not shown, a line for each server."""
  lines, share = [], MAX_NAMES // max(len(large), 1)
  for server, tools in large.items():
    text = ", ".join(tools)
    if len(text) > share:
      text = text[:share].rpartition(", ")[0]
      text += f" and {len(tools) - text.count(', ') - 1} more"
    lines.append(f"- {server}: {text or 'its tools could not be listed'}")
  return "\n".join(lines)


def configure(
    agent_dir: pathlib.Path,
    relay: taskbridge.Relay,
    session: taskbridge.Session,
    env: dict[str, str],
    switches: Switches = Switches(),
    large: Collection[str] = (),
) -> tuple[str, str, bool, int]:
  """Writes Pi's model, settings, and MCP configuration files for a task.

  Args:
    agent_dir: Directory where Pi reads its configuration files.
    relay: Local HTTP relay for the task container and its MCP servers.
    session: Active task session.
    env: Environment dictionary passed to Pi subprocesses.
    switches: The parts of the harness in use.
    large: MCP servers whose tools are found with `tool_search`.

  Returns:
    The provider's name, the model's name, whether it takes pictures, and the
    most tokens it can write in one reply, or 0 if Pi's catalog has that.
  """
  model = os.environ["MODEL_NAME"]
  name, config = provider()
  models, reply_tokens = agent_dir / "models.json", 0
  # `pi --list-models` reads the provider here
  models.write_text(json.dumps({"providers": {name: config}}))
  if in_catalog(name, model, env):
    # Every Claude and Gemini model in Pi's catalog takes pictures.
    sees = name in ("anthropic", "google")
  else:
    limits = UNKNOWN_MODEL
    if switches.model_limits:
      # An endpoint may put the maker's name in front: `openai/gpt-oss-120b`.
      limits = MODEL_LIMITS.get(model.rsplit("/", 1)[-1], limits)
    config["models"] = [{"id": model, "name": model, **limits}]
    models.write_text(json.dumps({"providers": {name: config}}))
    sees = "image" in limits["input"]
    reply_tokens = limits["maxTokens"]
  settings = dict(SETTINGS)
  if switches.patience:
    # Tasks that run side by side meet a rate limit together. Each gets its own
    # rhythm, or they would all come back at the same moment and meet it again.
    settings["retry"] = {
        k: int(v * random.uniform(0.75, 1.25)) if k.endswith("Ms") else v
        for k, v in SETTINGS["retry"].items()
    }
    left = session.time_left()
    if left is not None:
      silence = 1000 * max(int(left * SILENCE_SHARE), SILENCE_MIN_SEC)
      settings["httpIdleTimeoutMs"] = min(silence, SETTINGS["httpIdleTimeoutMs"])
  # Pi compacts once fewer than `reserveTokens` of the window are free.
  free = reply_tokens + REPLY_MARGIN if switches.model_limits and reply_tokens else 0
  if free:
    settings["compaction"] = {
        "modelOverrides": {f"{name}/{model}": {"reserveTokens": free}}
    }
  (agent_dir / "settings.json").write_text(json.dumps(settings))
  # By default Pi 1.1.0 shows MCP tools only to `codemode` scripts, so the model
  # never sees them listed. "direct" offers each one as a normal tool.
  exposure = {"exposure": "direct"} if switches.mcp_direct else {}
  servers = {
      s["name"]: {"url": relay.mcp_url(s["name"]), "timeout": 300, **exposure}
      for s in session.mcp_servers
  }
  if switches.mcp_direct:
    for name_ in servers.keys() & set(large):
      servers[name_]["exposure"] = "deferred"
  (agent_dir / "mcp.json").write_text(json.dumps({"mcpServers": servers}))
  return name, model, sees, reply_tokens


def error_kind(message: Any) -> str:
  """Names a failed request by its status code or a fixed word, never its text."""
  text = str(message or "").strip().lower()
  for kind, words in ERROR_SIGNS.items():
    if any(word in text for word in words):
      return kind
  code = re.match(r"(?:[\w .-]{0,40}\()?([1-5]\d\d)\b", text)
  # Gemini's own API puts the code into the JSON of the message.
  code = code or re.search(r'"(?:code|status)"\s*:\s*"?([1-5]\d\d)\b', text)
  if code:
    return code[1]
  for kind, words in ERROR_WORDS.items():
    if any(word in text for word in words):
      return kind
  return "other"


def cause(kind: str) -> str:
  """Says what a failed request of this kind is about.

  Returns:
    `refused` if the request is at fault, `blocked` if the reply is, `denied` if the
    account is, and `busy` for everything that time can heal, which includes what
    nobody knows.
  """
  if kind == STOPPED:
    return "blocked"
  if kind in REFUSED:
    return "refused"
  return "denied" if kind in DENIED else "busy"


class Run:
  """Tracks JSON stream events from a single Pi subprocess run.

  Attributes:
    final: Whether each reply becomes the task's final message as it comes.
    replies: Assistant messages seen.
    useful: Those that are not a report of a failed request.
    last: The text of the latest reply; empty if it had none.
    stop: Why the latest reply ended: `stop`, `toolUse`, `length`, `error`...
    error: The kind of the latest failed request, or empty after a good one.
    lost: Seconds spent on failed requests and on the pauses after them.
    tally: Counts for the log. Numbers only, so that they are safe to share.
  """

  def __init__(
      self, session: taskbridge.Session, model: str, final: bool = True
  ):
    self.session, self.model, self.final = session, model, final
    self.replies, self.useful, self.stop = 0, 0, ""
    self.last = ""
    self.halted = False  # whether `overdue` ended it
    self.most, self.end = None, None  # tokens it may use, and how to stop it then
    self.full = False  # whether they ended it
    self.size = 0  # tokens in the latest request
    self.error, self.lost = "", 0.0
    self._pause = 0.0  # announced by Pi before it repeats a request
    self._since = time.monotonic()  # when the last useful thing ended
    self.tally: collections.Counter[str] = collections.Counter()

  def clock(self, failed: bool) -> None:
    """Counts the time since the last call as lost, or as well spent."""
    now = time.monotonic()
    self.lost += now - self._since if failed else self._pause
    self._since, self._pause = now, 0.0

  async def on_event(self, event: dict[str, Any]) -> None:
    """Processes a parsed JSON event from Pi, updating final message and usage.

    Args:
      event: Decoded JSON event dictionary from Pi's stdout stream.
    """
    kind, message = event.get("type"), event.get("message") or {}
    if kind == "message_end" and message.get("role") == "assistant":
      self.replies += 1
      self.last = "\n".join(
          b.get("text") or ""
          for b in message.get("content") or []
          if b.get("type") == "text"
      ).strip()
      if self.last and self.final:
        self.session.final_message = self.last
      self.stop = str(message.get("stopReason") or "")
      self.useful += self.stop != "error"
      self.tally["replies"] += 1
      self.error = ""
      if self.stop == "error":
        self.error = error_kind(message.get("errorMessage"))
        if message.get("rawStopReason") not in (None, "", "network_error"):
          self.error = STOPPED
        self.tally[f"error_{self.error}"] += 1
      self.clock(failed=self.error not in ("", STOPPED))
      if self.stop == "error":
        await self.session.log(
            f"pi: model error: {message.get('errorMessage')}"
        )
      # input_tokens counts cached prompt tokens too
      u = message.get("usage") or {}
      await self.session.usage(
          self.model,
          input_tokens=u.get("input", 0)
          + u.get("cacheRead", 0)
          + u.get("cacheWrite", 0),
          output_tokens=u.get("output", 0),
          cache_read_tokens=u.get("cacheRead", 0),
      )
      self.tally["tokens_in"] += u.get("input", 0) + u.get("cacheWrite", 0)
      self.tally["tokens_cached"] += u.get("cacheRead", 0)
      self.tally["tokens_out"] += u.get("output", 0)
      self.size = u.get("input", 0) + u.get("cacheRead", 0) + u.get("cacheWrite", 0)
    elif kind == "tool_execution_end":
      self._since = time.monotonic()
      self.tally["tools"] += 1
      self.tally["tool_errors"] += bool(event.get("isError"))
    elif kind == "tool_execution_start":
      await self.session.log(
          f"pi: {event.get('toolName')} {json.dumps(event.get('args'))[:300]}"
      )
    elif kind == "compaction_end":
      # Pi goes on without a summary and tries again after the next reply.
      if event.get("errorMessage"):
        self.tally["compactions_failed"] += 1
    elif kind in ("auto_retry_start", "compaction_start"):
      self.tally[kind] += 1
      if kind == "auto_retry_start":
        self._pause = event.get("delayMs", 0) / 1000
      else:  # Pi does not say what a summary took; it reads the conversation once
        self.tally["tokens_summary"] += self.size
      await self.session.log(f"pi: {kind} {json.dumps(event)[:300]}")
    if self.most is not None and not self.full and spent(self.tally) >= self.most:
      self.full = self.end()

  async def on_line(self, line: bytes) -> None:
    """Parses a raw stdout line from Pi as JSON and forwards it to `on_event`.

    Args:
      line: Raw line bytes emitted by Pi.
    """
    try:
      event = json.loads(line)
    except ValueError:
      return
    if isinstance(event, dict):
      await self.on_event(event)


def spent(tally: collections.Counter[str]) -> int:
  """Returns how many tokens a tally holds, with those from the cache."""
  return sum(tally[f"tokens_{kind}"] for kind in ("in", "cached", "out", "summary"))


class Agent:
  """Starts Pi for one task, as often as the supervisor asks."""

  def __init__(
      self,
      session: taskbridge.Session,
      switches: Switches,
      scratch: pathlib.Path,
      env: dict[str, str],
      provider_name: str,
      model: str,
      sees: bool = False,
      reply_tokens: int = 0,
      setup: Any = None,
  ):
    self.session, self.switches, self.scratch = session, switches, scratch
    self.setup = setup  # `configure`, which only needs the switches
    self.env, self.provider_name, self.model = env, provider_name, model
    self.sees = sees and switches.drawings
    self.models = switches.model_check and has_models(session)
    self.uploads = switches.uploads and bool(session.mcp_servers)
    self.known = sees, reply_tokens  # what is known of the model
    self.on_demand: dict[str, list[str]] = {}  # the tools that are not shown
    self.second_note = ""  # what the reader of a memo is told
    self.thinking = THINKING
    self.task = ""  # the task as the first session got it
    self.useful = 0  # replies in all that were not a failed request
    self.plain = False  # whether Pi's configuration is the starter's by now
    self.answered = False  # whether a pass has ended with a proper answer
    self.tally: collections.Counter[str] = collections.Counter()
    self.begin()

  def begin(self) -> None:
    """Writes the system prompt and the timetable, for the time that is left now.

    Never after the work has begun: a system prompt that changed between passes
    would end the prompt cache.
    """
    self.note = note(self.session, self.switches, *self.known)
    left = self.session.time_left()
    self.pace = ""
    if self.switches.pace and left is not None:
      now = time.time()
      end = now + left - plan(self.session, self.switches)[1]
      self.pace = f"{now:.0f},{end:.0f}"

  def argv(self, name: str, reviewer: bool = False) -> list[str]:
    """Returns Pi's command line for the session `name`."""
    saved = (
        ["--session-dir", str(self.scratch / "sessions"), "--session-id", name]
        if self.switches.supervised
        else ["--no-session"]
    )
    on = self.switches
    guide = (
        on.recovery
        or on.patience
        or on.keep_task
        or self.pace
        or self.sees
        or self.models
        or self.uploads
        or self.level()
        or on.own_prompt
        or on.outputs
        or reviewer
    )
    extra = ["-e", str(HERE / "guide.ts")] if guide else []
    if reviewer:
      extra += ["--exclude-tools", "edit,write"]
    return [
        PI,
        "--print",
        "--mode",
        "json",
        *saved,
        "-nc",
        "-ns",
        "-np",
        "-na",
        "-e",
        str(HERE / "task-tools.ts"),
        *extra,
        "--provider",
        self.provider_name,
        "--model",
        self.model,
        "--thinking",
        self.thinking,
        "--append-system-prompt",
        self.second_note if reviewer else self.note,
    ]

  def level(self) -> str:
    """Returns the thinking level that guide.ts has to send, for some Gemini models."""
    known = MODEL_LIMITS.get(self.model) is GEMINI_4 and self.provider_name == "google"
    if not known or not self.switches.model_limits or self.plain:
      return ""
    return GEMINI_LEVELS.get(self.thinking, "")

  def environment(self, name: str, prompt: str) -> dict[str, str]:
    """Returns Pi's environment, with what guide.ts reads from it."""
    env = dict(self.env)
    second = name == "critic"
    env.update(HPLE_PYTHON=sys.executable, HPLE_HOME=str(PARTS))
    # Set each time: the switches in `submission.yaml` have similar names.
    env.update(
        HPLE_VIEW="1" if self.sees else "0",
        HPLE_MODEL="1" if self.models else "0",
        HPLE_UPLOAD="1" if self.uploads else "0",
        HPLE_READER="1" if second else "0",
        HPLE_PACE="" if second else self.pace,  # it speaks of missing deliverables
        HPLE_LEVEL=self.level(),
    )
    if self.switches.recovery and self.provider_name == "anthropic":
      env["HPLE_THREAD_FILE"] = str(self.scratch / f"{name}.thread.json")
    if self.switches.keep_task:
      # The first prompt of a session is its task. Later ones are remarks.
      file = self.scratch / f"{name}.task.md"
      if not file.exists():
        # A session that starts afresh gets remarks around the task.
        text = self.task if self.task and not second else prompt
        file.write_text(text, encoding="utf-8")
      env["HPLE_TASK_FILE"] = str(file)
    return env

  async def run(
      self,
      prompt: str,
      name: str = "work",
      stop_before_sec: float = STOP_BEFORE_SEC,
      reviewer: bool = False,
      overdue: Any = None,
      tokens: int = TOKENS_WORK,
  ) -> tuple[Run, taskbridge.Finished]:
    """Gives Pi one prompt, in a new session or in the one called `name`.

    Args:
      prompt: What to tell Pi.
      name: The session. Pi continues it if it exists.
      stop_before_sec: Seconds to leave before the task's deadline.
      reviewer: Whether this is the reader of a memo, whose reply is not the
        task's final message.
      overdue: A coroutine that returns whether to stop Pi, once it knows.
      tokens: Where to stop it, counted from the start of the task.

    Returns:
      What Pi said and did, and how its process ended.
    """
    # Until there is a proper answer, any words are better than none. After that,
    # a remark made in the middle of a later pass must not replace it.
    run = Run(
        self.session, self.model, final=not reviewer and not self.answered
    )
    process = asyncio.ensure_future(taskbridge.run_process(
        self.argv(name, reviewer),
        self.session,
        env=self.environment(name, prompt),
        cwd=str(self.scratch / "work"),
        on_line=run.on_line,
        stdin=prompt.encode(),
        stop_before_sec=stop_before_sec,
        log_prefix="pi: ",
    ))
    if self.switches.token_limit:
      run.most, run.end = tokens - spent(self.tally), process.cancel
    watch = asyncio.ensure_future(overdue) if overdue else None

    def halt(watch: Any) -> None:
      if not watch.cancelled() and not watch.exception() and watch.result():
        run.halted = process.cancel()  # False if Pi has just finished

    if watch:
      watch.add_done_callback(halt)
    # run_process keeps at most a quarter of the time left free. A pass late in
    # the task has to keep all of `stop_before_sec`, or it would use up the time
    # for the last call.
    left, limit = self.session.time_left(), None
    if left is not None and stop_before_sec > left * 0.25:
      limit = max(left - stop_before_sec, 1)
    try:
      done = await asyncio.wait_for(process, limit)
    except asyncio.TimeoutError:
      done = taskbridge.Finished(-1, "", True)
    except asyncio.CancelledError:
      if not run.halted and not run.full:
        raise  # the evaluator cancelled the task
      done = taskbridge.Finished(-1, "", run.full)  # no tokens left is like no time
    finally:
      if watch:
        watch.cancel()
    self.tally["passes"] += 1
    if run.full:
      self.tally["token_stops"] += 1
    self.tally.update(run.tally)
    self.useful += run.useful
    if self.switches.patience:
      if run.error:
        run.clock(failed=True)  # stopped while Pi was waiting
      self.tally["lost_sec"] += run.lost
    if not reviewer and not done.stopped and not broke_off(run, done):
      earlier = self.session.final_message if self.answered else ""
      self.session.final_message = merged(earlier, run.last)
      self.answered = True
    return run, done

  async def ask(
      self,
      prompt: str,
      seconds: float,
      system: str,
  ) -> Run:
    """Sends the model one prompt, without tools, conversation or a second try.

    Args:
      prompt: What to tell it.
      seconds: The longest to wait for the answer.
      system: The whole system prompt.

    Returns:
      What it said. If the time ran out, its error is "timeout".
    """
    home = self.scratch / "probe"
    home.mkdir(exist_ok=True)
    shutil.copy(self.scratch / "agent" / "models.json", home)
    settings = {**SETTINGS, "retry": {"enabled": False}}
    (home / "settings.json").write_text(json.dumps(settings))
    run = Run(self.session, self.model, final=False)
    try:
      await asyncio.wait_for(
          taskbridge.run_process(
              [
                  PI, "--print", "--mode", "json", "--no-session", "-nc", "-ns",
                  "-np", "-na", "--no-tools", "--provider", self.provider_name,
                  "--model", self.model, "--thinking", self.thinking,
                  "--system-prompt", system,
              ],
              self.session,
              env={**self.env, "PI_CODING_AGENT_DIR": str(home)},
              cwd=str(self.scratch / "work"),
              on_line=run.on_line,
              stdin=prompt.encode(),
              log_prefix="pi: ",
          ),
          seconds,
      )
    except asyncio.TimeoutError:
      run.error = run.error or "timeout"
    self.tally.update(run.tally)
    return run

  async def probe(self, seconds: float = PROBE_SEC) -> str:
    """Asks the model for one word, without tools or conversation.

    Model, limits and thinking level are those of the work. So if this is answered,
    a failure of the work was about what the conversation holds, or it has passed.

    Args:
      seconds: The longest to wait for the answer.

    Returns:
      An empty string if the model answered, else the kind of the failure.
    """
    self.tally["probes"] += 1
    run = await self.ask(PROBE, seconds, PROBE_NOTE)
    return "" if run.useful else run.error or "other"

  async def simplify(self) -> None:
    """Goes back to the starter's configuration of the model and of MCP tools.

    Some limits in `MODEL_LIMITS` come from catalogs. If the server refuses one of
    them, or the description of a tool, it would refuse every request of the task.
    """
    self.plain = True
    self.tally["plain"] += 1
    await self.session.log("harness: refused, going back to the starter's settings")
    basic = dataclasses.replace(
        self.switches, model_limits=False, mcp_direct=False
    )
    _, _, sees, _ = await asyncio.to_thread(self.setup, basic)
    self.sees = self.sees and sees


def merged(earlier: str, reply: str) -> str:
  """Returns the final message after a later pass replied.

  The agent is asked for a complete summary each time. A reply much shorter than
  the one before is a remark, so the earlier summary stays below it.
  """
  if len(reply) >= 0.4 * len(earlier):
    return reply
  return f"{reply}\n\nSummary from before this last check:\n\n{earlier}"


def broke_off(run: Run, done: taskbridge.Finished) -> str:
  """Says why a pass ended before the agent was finished, or returns nothing."""
  if done.stopped:
    return ""  # the clock did it, and the last call handles that
  if run.halted:
    return OVERDUE
  if run.stop == "error":
    return BLOCKED if run.error == STOPPED else AWAY
  if run.stop == "length":
    return CUT_OFF
  if done.code != 0:
    return "the agent stopped unexpectedly"
  return "" if run.last else EMPTY


def differences(reply: str) -> int:
  """Counts the points of a comparison; 0 if it says that the two agree."""
  points = len(re.findall(r"^\W*\d+[.)](?!\d)", reply, re.M))
  points = points or len(re.findall(r"^[-*] ", reply, re.M))
  if not points and re.search(r"^\W*PASS\b", reply, re.M):
    return 0
  return max(points, 1)


def _refused(reply: str) -> list[str]:
  """Returns what follows each NOT NEEDED in a reply: a path, often with a slash."""
  return re.findall(r"^\W*NOT NEEDED\b[^\w/.]*(.+)$", reply, re.M | re.I)


def not_needed(reply: str, paths: list[str]) -> set[str]:
  """Returns those of `paths` that the agent says the task does not ask for."""
  return {
      p
      for p in paths
      if any(
          re.search(rf"(?<![\w./-]){re.escape(p)}(?![\w/-])", line)
          for line in _refused(reply)
      )
  }


def meant(reply: str, points: list[Point]) -> set[Point]:
  """Returns those points of the proofreader that the agent says are meant so."""

  def names(line: str, path: str) -> bool:
    name = re.escape(posixpath.basename(path))  # few files, so this is clear enough
    return bool(name and re.search(rf"(?<![\w.-]){name}(?![\w/-])", line))

  found: set[Point] = set()
  for line in _refused(reply):
    # Who names a file in a package has not judged the others in it.
    inside = {p for p in points if names(line, p[2])}
    found |= inside or {p for p in points if names(line, p[1])}
  return found


class Supervisor:
  """Runs the work on one task, then the passes that it needs.

  Attributes:
    stopped: Whether the clock ended the latest pass.
    dead: Whether the agent keeps breaking off, so that more passes are no use.
    stuck: Whether that is because its replies are too long. The model can be
      reached then, so a last call may still save something.
  """

  def __init__(self, agent: Agent):
    self.agent, self.session = agent, agent.session
    self.on, self.tally = agent.switches, agent.tally
    self.schedule()
    self.stopped = self.dead = self.stuck = False
    self.given = agent.session.instruction  # the task without the harness's notes
    self.records: list[dict[str, Any]] | None = None  # the text of the documents
    self.written: proofread.Sources | None = None  # the names and blanks in it
    self.since = time.monotonic()  # when the latest part of the work began
    self.name = "work"  # the session of the engineer
    self.resumes = self.restarts = 0
    # Since the last pass with a useful reply: when that was (or the task began),
    # the passes that failed, and the pauses
    self.heard, self.stale, self.waits = time.monotonic(), 0, 0
    self.drafted = not self.on.draft  # whether a first version was demanded
    self.named: list[str] = []
    self.watched: list[str] = []
    self.before: gate.Listing | None = None  # None: the gate cannot be used
    self.kept: dict[str, gate.Copy] = {}  # deliverable: its last sound copy
    self.waived: set[str] = set()  # paths the agent says are not needed
    self.asked: collections.Counter[str | Point] = collections.Counter()
    self.unsolved: list[gate.Finding] = []  # clashes when the gate last looked

  def schedule(self) -> None:
    """Divides the time that is left among the work and what follows it."""
    left = self.session.time_left()
    self.last_call, self.work_until = plan(self.session, self.on)
    # When the earlier turns end, so that the self-check keeps its time
    self.check_from = self.last_call + check_time(left, self.on)
    # The time left when a first version is due
    self.draft_due = (
        None
        if left is None
        else left - (left - self.work_until) * DRAFT_SHARE
    )

  def time_for(
      self, until: float, seconds: float | None = None, tokens: int = TOKENS_WORK
  ) -> bool:
    """Whether a pass that ends `until` seconds before the deadline fits.

    Without tokens for it there is no time for it either.
    """
    if self.on.token_limit and spent(self.tally) >= tokens:
      return False
    left = self.session.time_left()
    return left is None or left - until >= (seconds or MIN_PASS_SEC)

  async def run(self) -> tuple[Run, taskbridge.Finished]:
    """Returns the first pass in which the model answered, or the last tried."""
    if self.on.looks:
      await self.look()
    task = self.session.instruction
    if self.on.file_map and self.before:
      files = gate.describe(self.before, self.session.workdir)
      task = FILE_MAP.format(task=task, files=files)
    if self.on.tools:
      try:
        tools = await gate.installed(self.session)
      except taskbridge.TaskError as exc:
        tools = ""
        await self.session.log(f"harness: could not list the tools: {exc}")
      if tools:
        task = TOOLS.format(task=task, tools=tools)
    if self.on.model_writer and has_models(self.session):
      task = await self.writer(task)
    if self.on.router and has_models(self.session) and wants_routes(self.session):
      task = await self.router(task)
    if self.on.symbols and has_drawings(self.session):
      task = await self.symbols(task)
    if self.agent.on_demand:
      names = names_on_demand(self.agent.on_demand)
      task = ON_DEMAND.format(task=task, names=names)
    self.given = task
    self.agent.task = task
    first = await self.work(task, self.work_until)
    self.drafted = True  # from here on the gate asks for what is missing
    if not first[0].replies:
      return first
    # The clock ended the work, and there is time kept for what follows.
    late = self.stopped and self.last_call < self.work_until
    checked = False
    if late:
      self.stopped = False
    fix_until = self.last_call
    if self.last_call < self.check_from:
      # Repairs may not use up the time kept for the check.
      fix_until += SELF_CHECK_SEC + FIX_MARGIN
    await self.fix(fix_until)
    if self.stopped and self.last_call < fix_until:
      late, self.stopped = True, False
    self.lap("work")
    letter = self.on.critic and await self.is_letter()
    if self.on.cover and not late:
      late = await self.cover(letter)
      self.lap("cover")
    if letter and self.ready(self.last_call, CRITIC_MIN_SEC):
      checked = await self.critic(late)
      late = late and not checked
      self.lap("critic")
    if (
        self.on.best
        and not checked
        and not late  # then the time is needed for what is unfinished
        and wants_best(self.session)
        and self.ready(self.check_from, BEST_MIN_SEC)
        and not await self.missing()
    ):
      if self.unsolved:  # the cheapest of layouts that cannot be built is no use
        self.tally["best_held"] += 1
      else:
        late, checked = await self.best()
        self.lap("best")
    if checked:
      pass
    elif self.on.self_check and self.ready(self.last_call, SELF_CHECK_SEC):
      self.tally["self_checks"] += 1
      prompt = (LATE if late else "") + self.self_check()
      if self.unsolved:
        points = "\n".join(f"- {f}" for f in self.unsolved)
        prompt = OPEN.format(points=points) + prompt
      await self.work(prompt, self.last_call)
      await self.fix(self.last_call)
      self.lap("check")
    elif late:
      self.stopped = True  # unfinished, so it needs the last call
    if (
        self.on.gate
        and (self.stopped or self.stuck)
        and self.time_for(STOP_BEFORE_SEC, LAST_CALL_MIN_SEC, TOKENS_ALL)
    ):
      left = self.session.time_left() or 0
      self.tally["last_calls"] += 1
      minutes = max(int((left - STOP_BEFORE_SEC) // 60), 1)
      await self.keep()
      prompt, missing = LAST_CALL.format(minutes=minutes), await self.missing()
      if missing:
        prompt += LAST_CALL_MISSING.format(points=_points(missing))
      await self.agent.run(prompt, self.name, tokens=TOKENS_ALL)
    await self.restore()
    await self.pack()
    return first

  def lap(self, part: str) -> None:
    """Counts the time since the last lap for this part of the work."""
    now = time.monotonic()
    self.tally[f"{part}_sec"] += now - self.since
    self.since = now

  async def changed(self) -> list[str]:
    """Returns the files that are not as they were when the task began."""
    before, now = self.before or {}, await self.files() or {}
    return [path for path, stamp in now.items() if before.get(path) != stamp]

  async def is_letter(self) -> bool:
    """Whether what is handed in is a memo, a letter or work in an application."""
    return bool(self.session.mcp_servers) or cover.is_letter(await self.changed())

  async def list_files(self) -> list[tuple[str, str, bytes]]:
    """Returns each list of requirements: its path, its name in a package, its data."""
    found = []
    for path in [REQUIREMENTS, *await self.changed()]:
      kind = gate.extension(path)
      if path != REQUIREMENTS and kind != "zip" and not cover.is_list(path):
        continue
      try:
        data = await self.session.read_file(path)
      except taskbridge.TaskError:
        continue
      parts = gate.archived(path, data, cover.TABLES) if kind == "zip" else [(path, data)]
      found += [
          (path, name, part)
          for name, part in parts
          if path == REQUIREMENTS or cover.is_list(name)
      ]
    return found

  async def lists(self) -> dict[str, str]:
    """Returns the text of each list of requirements that exists, by its name."""
    found = {}
    for _, name, data in await self.list_files():
      try:
        found[name] = (await asyncio.to_thread(extract.text_of, name, data))[0]
      except (extract.Unreadable, ValueError):
        continue
    return found

  def readable(self) -> list[str]:
    """Returns the documents whose whole text could be taken out."""
    names = cover.choose(self.before or {}, self.session.workdir)
    return [
        r["path"] for r in self.records or []
        if r["text"] and not r["note"] and r["path"] in names
        and gate.extension(r["path"]) != "csv"  # data, not sentences
    ]

  async def whole(self, documents: Collection[str]) -> dict[str, str]:
    """Returns the whole text of these documents, as `texts` left it."""
    names = cover.choose(self.before or {}, self.session.workdir)
    found = {}
    for path in documents:
      try:
        text = await self.session.read_file(f"{READ_DIR}/{names[path]}.txt")
      except taskbridge.TaskError:
        continue
      found[path] = text.decode("utf-8", "replace")
    return found

  async def clauses(self) -> list[gate.Finding]:
    """Finds places that a delivered list cites and its documents do not have."""
    whole = self.readable()
    texts: dict[str, str] = {}
    found = []
    for path, name, data in await self.list_files():
      if path == REQUIREMENTS or not whole:
        continue
      try:
        rows = await asyncio.to_thread(cover.citations, name, data, whole)
      except (extract.Unreadable, *extract.BROKEN, ValueError):
        continue  # the gate has its own words for a damaged file
      texts |= await self.whole({row[1] for row in rows} - texts.keys())
      wrong = await asyncio.to_thread(cover.unfounded, rows, texts)
      if wrong:
        shown = "; ".join(wrong[: cover.MAX_WRONG])
        if len(wrong) > cover.MAX_WRONG:
          shown += f"; and {len(wrong) - cover.MAX_WRONG} more"
        inside = f"holds {name}, which cites" if name != path else "cites"
        found.append(gate.Finding("clauses", path, (
            f"{inside} places that do not exist in the document named there: {shown}."
            " Look each one up in its source. Correct the place, and the limit too if"
            " it says something else; remove the line if no source demands it"
        )))
    return found

  async def cover(self, letter: bool = False) -> bool:
    """Sends the agent to the documents that its lists of requirements do not name.

    Args:
      letter: Whether it wrote a memo. Then the single demands in them do not count.

    Returns:
      Whether the clock ended this, so that something may be half done.
    """
    documents = cover.choose(self.before or {}, self.session.workdir)
    before, texts = 0, {}
    sweep = self.on.sweep and not letter
    if sweep and documents:
      await self.sources()  # takes the texts out
      texts = await self.whole(self.readable())
    for _ in range(MAX_COVERS):
      if not documents or not self.ready(self.check_from, COVER_MIN_SEC):
        return False
      try:
        lists = await self.lists()
        left = cover.uncited(documents, lists.values())
        demands = await asyncio.to_thread(cover.left_out, texts, lists.values())
      except taskbridge.Cancelled:
        raise
      except Exception as exc:  # pylint: disable=broad-except
        await self.session.log(f"harness: the look at the lists failed: {exc!r}"[:500])
        return False
      self.tally["uncited"] = len(left)
      if sweep:
        self.tally["left_out"] = len(demands)
      # Without progress it would only hear the same again.
      count = len(left) + len(demands)
      if not count or before and count >= before:
        return False
      before = count
      self.tally["covers"] += 1
      sizes = ", ".join(f"{n} has {t.count(chr(10)) + 1} lines" for n, t in lists.items())
      gaps = ""
      if left:
        shown = "\n".join(f"- {path}" for path in left[: cover.MAX_LISTED])
        if len(left) > cover.MAX_LISTED:
          shown += f"\n- and {len(left) - cover.MAX_LISTED} more"
        gaps += UNNAMED.format(documents=shown)
      if demands:
        gaps += await self.demanded(demands)
      await self.work(
          (COVER_MEMO if letter else COVER).format(
              lists=f"So far {sizes}. " if sizes else "There is none so far. ",
              gaps=gaps, path=REQUIREMENTS,
          ),
          self.check_from,
      )
      await self.fix(self.check_from)
      if self.stopped and self.time_for(self.last_call):
        self.stopped = False
        return True
    return False

  async def demanded(self, demands: list[tuple[str, str, str]]) -> str:
    """Returns the prompt on demands that no list has, and leaves them all in a file."""
    lines = [
        f"- {path}{', ' + clause if clause else ''}: {extract.shorten(text, cover.MAX_WORDS)}"
        for path, clause, text in demands
    ]
    more = ""
    if len(lines) > cover.MAX_LEFT:
      try:
        await self.session.write_file(LEFT_OUT_PATH, "\n".join(lines))
        more = f"{LEFT_OUT_PATH} has all {len(lines)} of them. "
      except taskbridge.TaskError as exc:
        await self.session.log(f"harness: could not write the demands: {exc}")
    return LEFT_OUT.format(sentences="\n".join(lines[: cover.MAX_LEFT]), more=more)

  async def critic(self, late: bool) -> bool:
    """Has a fresh session read a memo, and the engineer act on what it finds.

    Returns:
      Whether that took place, so that the self-check is not needed any more.
    """
    await self.keep()
    now, left = await self.files() or {}, self.session.time_left()
    until, limit = self.last_call, ""
    if left is not None:
      span = (left - self.last_call) * CRITIC_SHARE
      until = left - span
      limit = CRITIC_TIME.format(minutes=int(span // 60))
    self.tally["critics"] += 1
    self.agent.second_note = CRITIC_NOTE.format(workdir=self.session.workdir)
    changed = await self.changed()
    _, points = await self.consult(
        CRITIC.format(
            files=_points(changed) or "- none; the work may be in an application",
            time=limit, task=self.given,
            summary=self.session.final_message or "There is none.",
        ),
        until,
    )
    try:
      back = await gate.restore(self.session, self.kept, self.watched, now)
      self.tally["critic_undone"] += len(back)
    except taskbridge.TaskError as exc:
      await self.session.log(f"harness: could not put files back: {exc}")
    if not points or self.dead:
      return False  # then the self-check has to do
    count = differences(points)
    self.tally["critic_points" if count else "critic_agreed"] += count or 1
    if not count:
      return not late
    if not self.ready(self.last_call):
      return False
    prompt = (LATE if late else "") + CRITIC_FOUND.format(points=points)
    await self.work(prompt, self.last_call)
    await self.fix(self.last_call)
    return True

  async def best(self) -> tuple[bool, bool]:
    """Has the engineer look for a better solution than the one it calls the best.

    Returns:
      Whether the clock ended this, so that something may be half done, and whether
      the self-check is done with it.
    """
    self.tally["bests"] += 1
    left, until = self.session.time_left(), self.check_from
    if left is not None:
      until = max(until, left - BEST_MOST_SEC)
    joined = self.on.one_turn and self.on.self_check
    check = BEST_CHECK.format(**self.check_parts()) if joined else ""
    replies = self.agent.tally["replies"]
    await self.work(BEST.format(path=BEST_PATH, check=check), until)
    answered = self.agent.tally["replies"] > replies
    ended = not (self.stopped or self.dead or self.stuck)
    await self.fix(until)
    if joined and ended and answered and not self.unsolved:
      self.tally["joined"] += 1
      return False, True
    if self.stopped and self.time_for(self.last_call):
      self.stopped = False
      return True, False
    return False, False

  def self_check(self) -> str:
    """Returns the prompt of the self-check."""
    return SELF_CHECK.format(**self.check_parts())

  def check_parts(self) -> dict[str, str]:
    """Returns how to list the requirements and how to test them, for a prompt."""
    listing = LIST_ALL
    if self.on.requirements:
      listing = LIST_AGAIN.format(path=REQUIREMENTS)
    testing = TEST
    named = gate.named_paths(self.session.instruction)
    if self.on.run_alone and any(p.endswith((".py", ".sh")) for p in named):
      testing += RUN_ALONE
    if self.on.second_way:
      testing += SECOND_WAY
    return {"listing": listing, "testing": testing}

  async def writer(self, task: str) -> str:
    """Puts the module that writes building models beside the task's files.

    Returns:
      The task, with how to use the module if it runs there.
    """
    path = f"{TOOLS_DIR}/ifc_write.py"
    try:
      await self.session.write_file(path, (PROGRAMS / "ifc_write.py").read_bytes())
      ran = await self.session.exec(f"python3 -I {path}", timeout_sec=30)
    except taskbridge.TaskError as exc:
      await self.session.log(f"harness: no module for building models: {exc}")
      return task
    if ran.get("exit_code") != 0:
      await self.session.log("harness: the module for building models does not run")
      return task
    return WRITER.format(task=task, path=path, help=str(ran["output"]).strip())

  async def router(self, task: str) -> str:
    """Puts the module that finds routes beside the task's files, as `writer` does."""
    path = f"{TOOLS_DIR}/route.py"
    try:
      await self.session.write_file(path, (PROGRAMS / "route.py").read_bytes())
      ran = await self.session.exec(f"python3 -I {path}", timeout_sec=60)
    except taskbridge.TaskError as exc:
      await self.session.log(f"harness: no module for routes: {exc}")
      return task
    if ran.get("exit_code") != 0:  # most likely there is no numpy
      await self.session.log("harness: the module for routes does not run there")
      return task
    self.tally["router"] = 1
    return ROUTER.format(task=task, path=path, help=str(ran["output"]).strip())

  async def symbols(self, task: str) -> str:
    """Puts the program that lists symbols beside the task's files, as `writer` does."""
    if self.before and not any(gate.extension(p) == "pdf" for p in self.before):
      return task
    path = f"{TOOLS_DIR}/symbols.py"
    try:
      await self.session.write_file(path, (PROGRAMS / "symbols.py").read_bytes())
      ran = await self.session.exec(
          f"python3 -I {path} && (python3 -c 'import pymupdf' ||"
          " python3 -c 'import pdfplumber')",
          timeout_sec=60,
      )
    except taskbridge.TaskError as exc:
      await self.session.log(f"harness: no program for symbols: {exc}")
      return task
    if ran.get("exit_code") != 0:
      await self.session.log("harness: the program for symbols does not run there")
      return task
    self.tally["symbols"] = 1
    return SYMBOLS.format(task=task, path=path)

  async def texts(
      self, documents: dict[str, str], seconds: float
  ) -> list[dict[str, Any]]:
    """Takes the text out of documents, in the task container.

    Args:
      documents: Their paths, and the name that each text gets in READ_DIR.
      seconds: After this long it opens no further file.

    Returns:
      What extract.py found, a record for each document.

    Raises:
      taskbridge.TaskError: If it cannot be run there.
      ValueError: If its result is damaged.
    """
    own = f"/tmp/.extract-{os.urandom(8).hex()}"
    program = (PARTS / "extract.py").read_bytes()
    await self.session.write_file(f"{own}.py", program)
    await self.session.write_file(f"{own}.json", json.dumps(documents))
    try:
      ran = await self.session.exec(
          f"python3 -I {own}.py {own}.json {own}.out {shlex.quote(READ_DIR)}"
          f" {seconds:.0f}",
          timeout_sec=int(seconds + EXTRACT_MORE_SEC),
      )
      if ran.get("exit_code") != 0:
        raise taskbridge.TaskError(str(ran.get("output"))[-300:])
      records = json.loads(await self.session.read_file(f"{own}.out"))
    finally:
      await self.session.exec(f"rm -f {own}.*", timeout_sec=30)
    for record in records:
      # This side has a program that reads PDF, whatever the task container has.
      if record["note"] == extract.NO_READER and record["path"] in documents:
        try:
          data = await self.session.read_file(record["path"])
          text, record["pages"], record["note"] = await asyncio.to_thread(
              extract.pdf, data
          )
          target = f"{READ_DIR}/{documents[record['path']]}.txt"
          await self.session.write_file(target, text)
          record["text"] = extract.digest(record["path"], text)
        except (taskbridge.TaskError, extract.Unreadable) as exc:
          await self.session.log(f"harness: a PDF stays unread: {type(exc).__name__}")
    return records

  async def sources(self) -> proofread.Sources | None:
    """Returns what the task's documents write, to compare delivered files with."""
    if not self.on.proofread or self.written:
      return self.written
    if self.records is None:  # nobody has read them
      self.records, left = [], self.session.time_left()
      documents = cover.choose(self.before or {}, self.session.workdir)
      if documents:
        seconds = EXTRACT_SEC if left is None else min(EXTRACT_SEC, left / 20)
        try:
          self.records = await self.texts(documents, seconds)
        except (taskbridge.TaskError, ValueError) as exc:
          await self.session.log(f"harness: could not open the documents: {exc}")
    texts = [self.session.instruction, *(r["text"] for r in self.records)]
    self.written = await asyncio.to_thread(
        proofread.Sources,
        [t for t in texts if len(t) <= cover.LONG],
        [t for t in texts if len(t) > cover.LONG],
    )
    return self.written

  async def restart(self, cut: bool = True) -> str:
    """Moves the work to an empty session. Returns the prompt it starts with.

    Args:
      cut: Whether replies that were too long are the reason. Otherwise it is a
        conversation that the model's server does not accept.
    """
    self.restarts += 1
    self.tally["restarts"] += 1
    self.name = f"work-{self.restarts}"
    if cut:
      self.agent.thinking = THINKING_LESS
    self.resumes = self.stale = 0
    left = LEFT_NOTHING
    if self.before is not None:
      try:
        now = await gate.snapshot(self.session, self.watched)
        new = {p: s for p, s in now.items() if self.before.get(p) != s}
        if new:
          files = gate.describe(new, self.session.workdir)
          left = LEFT_FILES.format(files=files)
      except taskbridge.TaskError as exc:
        left = "Look for them first."
        await self.session.log(f"harness: could not look for files: {exc}")
    return RESTART.format(
        why=RESTART_CUT if cut else RESTART_REFUSED,
        how=SMALL_STEPS if cut else "",
        files=left,
        task=self.agent.task,
    )

  def hopeless(self, kind: str) -> bool:
    """Whether waiting longer for the model makes no sense."""
    # A wrong key or name will not start to work. But an account that ran dry in
    # the middle of the work can be topped up, and then the work goes on.
    if cause(kind) == "denied" and not self.agent.useful:
      return self.waits >= len(OUTAGE_WAITS_SEC)
    silent = time.monotonic() - self.heard
    return self.session.time_left() is None and silent > MAX_OUTAGE_SEC

  async def reach(self, kind: str, until: float) -> bool | None:
    """Waits until the model answers a small request.

    Args:
      kind: How the last request failed.
      until: Seconds before the deadline at which the waiting has to end.

    Returns:
      True once it answers, False if time is up or there is no hope, and None if
      it stayed silent, but the session itself should be tried again.
    """
    at_once = cause(kind) == "refused"  # time does not change what was sent
    for _ in range(PROBES_IN_A_ROW):
      wait = OUTAGE_WAITS_SEC[min(self.waits, len(OUTAGE_WAITS_SEC) - 1)]
      wait *= 0 if at_once else random.uniform(0.75, 1.25)
      if self.hopeless(kind):
        self.dead = True
        await self.session.log(f"harness: giving up on the model, {kind}")
        return False
      if not self.time_for(until + wait):
        return False
      await self.session.log(
          f"harness: the model failed ({kind}), asking for one word in {wait:.0f} s"
      )
      self.waits += not at_once
      at_once = False
      await asyncio.sleep(wait)
      left = self.session.time_left()
      kind = await self.agent.probe(
          PROBE_SEC if left is None else min(PROBE_SEC, left - until)
      )
      if not kind:
        return True
      if cause(kind) == "refused" and not self.agent.plain:
        await self.agent.simplify()
        self.stale, at_once = 0, True
    return None

  async def wait(self, kind: str, until: float) -> bool | None:
    """Does what `reach` does, and counts the outage and the time it takes."""
    began = time.monotonic()
    self.tally["outages"] += 1
    try:
      return await self.reach(kind, until)
    finally:
      self.tally["lost_sec"] += time.monotonic() - began

  async def recover(self, run: Run, until: float) -> str:
    """Finds a way to go on after requests failed for longer than Pi repeats them.

    Args:
      run: The pass that ended so.
      until: Seconds before the deadline at which the work has to end.

    Returns:
      What to tell Pi next, or nothing if the work cannot go on.
    """
    refused = cause(run.error) == "refused"
    self.stale += not run.useful
    there = await self.wait(run.error, until)
    if there is False:
      return ""
    # The model answers a small request, but not this conversation: it may hold
    # something that the server does not accept, or be too large for a rate limit.
    if there and self.stale >= (1 if refused else 2):
      if (
          self.on.restart
          and self.agent.useful  # or there is no conversation to leave
          and self.restarts < MAX_RESTARTS
          and self.time_for(until, RESTART_MIN_SEC)
      ):
        await self.session.log("harness: starting afresh, only the session fails")
        return await self.restart(cut=False)
      if refused and not self.agent.plain:
        await self.agent.simplify()
      elif refused:
        self.dead = True
        await self.session.log("harness: giving up on the session, it is refused")
        return ""
    # Pi keeps the prompt of a failed pass in the session: it needs no repeating.
    return RESUME.format(reason=AWAY)

  def ready(self, until: float, seconds: float | None = None) -> bool:
    """Whether another pass makes sense and fits."""
    return not (self.stopped or self.dead) and self.time_for(until, seconds)

  async def look(self) -> None:
    """Notes which files the task starts with."""
    self.named = gate.named_paths(self.session.instruction)
    self.watched = gate.roots(self.session.workdir, self.named)
    try:
      self.before = await gate.snapshot(self.session, self.watched)
    except taskbridge.TaskError as exc:
      await self.session.log(f"harness: the gate is off, no file list: {exc}")

  async def files(self, places: list[str] | None = None) -> gate.Listing | None:
    """Returns the files there are now, or None if that cannot be told."""
    if self.before is None:
      return None
    try:
      return await gate.snapshot(self.session, places or self.watched)
    except taskbridge.TaskError as exc:
      await self.session.log(f"harness: could not look for files: {exc}")
      return None

  async def missing(self) -> list[str]:
    """Returns the files the task asks for that do not exist, if it can tell."""
    if self.before is None:
      return []
    place = self.session.workdir
    wanted = gate.outputs(self.named, self.watched, place, self.before)
    wanted = [p for p in wanted if p not in self.waived]
    now = await self.files() if wanted else None
    if now is None:
      return []
    return [p for p in wanted if not gate.locate(p, place, now)]

  async def overdue(self) -> bool:
    """Waits until a first version is due. Returns whether nothing exists."""
    await asyncio.sleep(max(self.session.time_left() - self.draft_due, 0))
    missing = await self.missing()
    wanted = gate.outputs(
        self.named, self.watched, self.session.workdir, self.before or {}
    )
    return bool(missing) and len(missing) == len(wanted)

  def watch(self) -> Any:
    """Returns the watch for the next pass, or `None` if it needs none."""
    if self.drafted or self.draft_due is None or self.before is None:
      return None
    return self.overdue()

  async def work(self, prompt: str, until: float) -> tuple[Run, Any]:
    """One pass of the engineer, resumed if it breaks off."""
    await self.keep()
    first = run, done = await self.agent.run(
        prompt, self.name, stop_before_sec=until, overdue=self.watch()
    )
    row = cuts = 0
    while True:
      if run.useful:
        self.heard, self.stale, self.waits = time.monotonic(), 0, 0
      reason = broke_off(run, done)
      if (
          reason
          and not self.drafted
          and self.draft_due is not None
          and self.session.time_left() <= self.draft_due
          and await self.overdue()
      ):
        reason = OVERDUE  # it broke off by itself, and a first version is due
      if reason == AWAY and self.on.patience:
        again = await self.recover(run, until)
        if not again:
          # Out of time, and not out of hope: later passes have time of their own.
          done = taskbridge.Finished(-1, done.stderr, not self.dead)
          break
        run, done = await self.agent.run(
            again, self.name, stop_before_sec=until, overdue=self.watch()
        )
        if not first[0].useful:
          first = run, done
        continue
      if reason == OVERDUE and self.time_for(until):
        self.drafted = True
        self.tally["drafts"] += 1
        await self.session.log(f"harness: asking for a first version, {reason}")
        level, self.agent.thinking = self.agent.thinking, THINKING_LESS
        points = _points(await self.missing())
        run, done = await self.agent.run(
            DRAFT.format(points=points), self.name, stop_before_sec=until
        )
        self.agent.thinking = level
        row = cuts = 0
        if not first[0].replies:
          first = run, done
        continue
      if not reason or not self.on.recovery:
        break
      row = 1 if run.useful >= PROGRESS else row + 1
      cuts = cuts + 1 if reason == CUT_OFF else 0
      if cuts > 1:
        self.agent.thinking = THINKING_LESS
      stalled = run.useful < PROGRESS and (
          cuts > 2 or row > MAX_RESUMES_IN_A_ROW
      )
      if (
          self.on.restart
          and reason in (CUT_OFF, OVERDUE, EMPTY, BLOCKED)  # it can be reached
          and (stalled or self.resumes >= MAX_RESUMES)
          and self.restarts < MAX_RESTARTS
          and self.time_for(until, RESTART_MIN_SEC)
      ):
        await self.session.log(f"harness: starting afresh, {reason}")
        prompt, row, cuts = await self.restart(cut=reason != BLOCKED), 0, 0
        run, done = await self.agent.run(
            prompt, self.name, stop_before_sec=until, overdue=self.watch()
        )
        continue
      wait = 0
      if reason != BLOCKED and (run.stop == "error" or not run.replies):
        wait = RESUME_WAITS_SEC[min(row, len(RESUME_WAITS_SEC)) - 1]
      if (
          row > MAX_RESUMES_IN_A_ROW
          or self.resumes >= MAX_RESUMES
          or not self.time_for(until + wait)
      ):
        self.dead = True
        self.stuck = reason in (CUT_OFF, OVERDUE)
        await self.session.log(f"harness: giving up on the session, {reason}")
        break
      await self.session.log(f"harness: resuming, {reason}")
      self.resumes += 1
      self.tally["resumes"] += 1
      await asyncio.sleep(wait)
      run, done = await self.agent.run(
          (RESUME_CUT_AGAIN if cuts > 1 else RESUME_CUT)
          if cuts
          else RESUME.format(reason=reason)
          if run.useful or reason == BLOCKED
          else prompt,
          self.name,
          stop_before_sec=until,
          overdue=self.watch(),
      )
      if not first[0].replies:
        first = run, done
    self.stopped = done.stopped
    names = [p for p in self.named if self.asked[p]]
    self.waived |= not_needed(run.last, names)
    points = [key for key in self.asked if key[0] in MEANT]
    self.asked.update(dict.fromkeys(meant(run.last, points), MAX_ASKED))
    return first

  async def findings(self) -> list[gate.Finding]:
    """Returns what the gate finds now, or nothing if it cannot look."""
    found: list[gate.Finding] = []
    try:
      found = await gate.check(
          self.session, self.named, self.watched, self.before or {},
          await self.sources(), self.on.clashes, self.on.layout,
          self.on.bare,
      )
      if self.on.clauses:
        found += await self.clauses()
    except taskbridge.TaskError as exc:
      await self.session.log(f"harness: the gate could not look: {exc}")
    except taskbridge.Cancelled:
      raise
    except Exception as exc:  # pylint: disable=broad-except
      # A file that surprises the gate may not end the work either.
      await self.session.log(f"harness: the gate failed: {exc!r}"[:500])
    self.unsolved = [f for f in found if f.kind == "clash"]
    return found

  async def fix(self, until: float) -> None:
    """Shows the agent what the gate finds, until it is fixed or judged."""
    if self.before is None or not self.on.gate:
      return
    clashes: list[int] = []  # the overlaps before each pass
    for number in range(MAX_CLASH_FIXES):
      if not self.ready(until):
        return
      found = await self.findings()
      clashes.append(sum(_overlaps(f) for f in self.unsolved))
      if number >= MAX_FIXES and not 0 < clashes[-1] < clashes[-2]:
        return
      # Each point is raised twice at most over the whole task, the second time
      # more firmly, and not at all once the agent has said it is not needed.
      found = [
          f
          for f in found
          if f.path not in self.waived and self.asked[_key(f)] < MAX_ASKED
      ]
      if not found:
        return
      for kind, count in gate.counts(found).items():
        self.tally[f"gate_{kind}"] += count
      # An overlap may take a new route, so nobody is told not to think about it.
      again = all(self.asked[_key(f)] and f.kind != "clash" for f in found)
      self.asked.update({_key(f) for f in found})
      self.tally["fixes"] += 1
      points = "\n".join(f"- {f}" for f in found)
      await self.work((FIX_AGAIN if again else FIX).format(points=points), until)
    if self.unsolved:  # the last pass may have solved them
      await self.findings()

  async def consult(self, prompt: str, until: float) -> tuple[bool, str]:
    """Gives the reader of a memo a prompt, and another one if the reply breaks off.

    Whatever goes wrong here must not end the work of the engineer, so this
    leaves alone what `work` notes about that session.

    Returns:
      Whether more can be asked of it, and its reply if it finished one.
    """
    worked, cuts, reply, level = 0, 0, "", self.agent.thinking
    for _ in range(1 + MAX_RESUMES_IN_A_ROW):
      run, done = await self.agent.run(
          prompt, "critic", stop_before_sec=until, reviewer=True
      )
      worked += run.useful
      self.tally["critic_replies"] += run.useful
      if run.useful:
        self.heard, self.waits = time.monotonic(), 0
      reason = broke_off(run, done)
      if not reason and not done.stopped:
        reply = run.last
      if not reason or not self.on.recovery or not self.time_for(until):
        break
      if reason == AWAY and (
          not self.on.patience or await self.wait(run.error, until) is False
      ):
        break
      await self.session.log(f"harness: resuming the reader, {reason}")
      self.tally["critic_resumes"] += 1
      if reason == CUT_OFF:
        cuts, prompt = cuts + 1, RESUME_CUT
        if cuts > 1:
          self.agent.thinking = THINKING_LESS
      elif run.useful or reason in (AWAY, BLOCKED):  # else Pi has not saved the prompt
        prompt = GO_ON.format(reason=reason)
    else:
      worked = 0  # it broke off each time, and would again
    self.agent.thinking = level
    return worked > 0 and not self.dead, reply

  async def keep(self) -> None:
    """Copies the deliverables that are sound before a pass that may edit them."""
    if self.before is None or not (self.on.keep_files and self.session.final_message):
      return
    try:
      # A file that is broken now keeps its older copy.
      self.kept.update(
          await gate.keep(
              self.session, self.named, self.watched, self.before, self.kept
          )
      )
    except taskbridge.TaskError as exc:
      await self.session.log(f"harness: could not keep copies: {exc}")

  async def restore(self) -> None:
    """Puts back what later passes lost or broke, and says so."""
    copies = {p: c for p, c in self.kept.items() if p not in self.waived}
    try:
      back = await gate.restore(self.session, copies, self.watched)
    except taskbridge.TaskError as exc:
      await self.session.log(f"harness: could not restore: {exc}")
      return
    if back:
      self.tally["restored"] += len(back)
      self.add(RESTORED.format(names=", ".join(back)))

  def add(self, remark: str) -> None:
    """Puts a remark of the harness below the final message."""
    said = self.session.final_message or ""
    self.session.final_message = f"{said}\n\n{remark}".strip()

  async def pack(self) -> None:
    """Builds a package the task names if the agent never did, and says so."""
    if self.before is None or not self.on.gate:
      return
    names = [p for p in self.named if p not in self.waived]
    try:
      packed = await gate.pack(self.session, names, self.watched, self.before)
    except taskbridge.TaskError as exc:
      await self.session.log(f"harness: could not pack: {exc}")
      return
    if packed:
      self.tally["packed"] += len(packed)
      self.add(PACKED.format(names=", ".join(packed)))


def _points(paths: list[str]) -> str:
  """Formats paths as a list for a prompt."""
  return "\n".join(f"- {path}" for path in paths[: gate.MAX_FINDINGS])


def _overlaps(finding: gate.Finding) -> int:
  """Returns how many overlaps a finding of that kind speaks of."""
  number = re.search(r"has (\d+) overlap", finding.text)
  return int(number[1]) if number else 0


def _key(finding: gate.Finding) -> str | Point:
  """Identifies a point across checks; for a missing file it is the path."""
  if finding.kind == "missing":
    return finding.path
  if finding.kind == "clash":  # fewer than before is progress, and a new point
    return finding.kind, finding.path, finding.text.partition(" overlap(s)")[0]
  inside = re.match(r"holds (.+?), which ", finding.text)
  return finding.kind, finding.path, inside[1] if inside else ""


async def solve(session: taskbridge.Session) -> str:
  """Runs the supervised agent on a single task and returns its final response.

  Creates an isolated temporary agent home, configures tools and MCP servers to
  communicate through `taskbridge.Relay`, and hands over to `Supervisor`.

  Args:
    session: Active task session.

  Returns:
    The final message produced by Pi.

  Raises:
    RuntimeError: If Pi exits before the model produces any assistant reply.
  """
  switches = Switches.from_environment()
  with tempfile.TemporaryDirectory(
      prefix="pi-",
      dir=os.environ.get("HOME") or None,
      ignore_cleanup_errors=True,
  ) as folder:
    scratch = pathlib.Path(folder)
    for name in ("agent", "work", "sessions"):
      (scratch / name).mkdir()
    async with taskbridge.Relay(session) as relay:
      env = relay.env()
      env.update(
          PI_CODING_AGENT_DIR=str(scratch / "agent"),
          PI_OFFLINE="1",
          PI_SKIP_VERSION_CHECK="1",
          PI_TELEMETRY="0",
          NODE_NO_WARNINGS="1",
          TASK_WORKDIR=session.workdir,
      )
      large = {}
      if switches.mcp_direct and switches.mcp_search and session.mcp_servers:
        large = await crowded(session)
      setup = functools.partial(
          configure, scratch / "agent", relay, session, env, large=large
      )
      name, model, sees, reply_tokens = await asyncio.to_thread(setup, switches)
      agent = Agent(
          session, switches, scratch, env, name, model, sees, reply_tokens, setup
      )
      if large:
        agent.on_demand = large
        agent.tally["on_demand"] = sum(map(len, large.values()))
      began = time.monotonic()
      run, done = await Supervisor(agent).run()
      if switches.patience:
        agent.tally["seconds"] = took = time.monotonic() - began
        agent.tally["unsteady"] = agent.tally["lost_sec"] > UNSTEADY * took
      if switches.supervised:
        counts = {key: round(count) for key, count in agent.tally.items()}
        await session.log(f"harness-ple: {json.dumps(counts)}")
  # To Pi a failed request is a reply too. If there was no other, nobody has worked
  # on the task, and it must not pass for finished.
  if not (agent.useful if switches.patience else run.replies):
    raise RuntimeError(
        f"pi exited with {done.code} before the model answered"
        f" ({run.error or 'no request'}): {done.stderr[-2000:]}"
    )
  return session.final_message or "(pi stopped without a final message)"
