"""The agent: turns a user message into an answer, using tools + RAG.

Responsibilities:
  * assemble the prompt (persona + setup card + summary + trimmed history + RAG)
  * drive the tool-calling loop against the model
  * keep the conversation inside the context window (trim + summarise)
"""

from __future__ import annotations

import datetime as _dt
import os
import re
from pathlib import Path

from . import context as ctxmod
from . import learning
from . import planner
from .docs import DocStore
from .learning import LessonStore
from .llm import LLM, OllamaError
from .memory import MemoryStore
from .rag import RagStore
from .tools import ToolContext, ToolRunner, tool_schemas_for

# Kept intentionally SHORT: every token here is re-processed on each turn the
# prompt prefix changes, and prompt-eval dominates latency on a small local model.
PERSONA = """You are `term`, a local terminal agent on the user's macOS machine (via Ollama).
- Chat normally, or DO things by CALLING tools — never write a tool call as text, call it.
- Use run_command to inspect/act (git, docker, files, and the dev / orchard CLIs). Read-only commands run automatically; state-changing ones ask first.
- If unsure of a command's exact syntax, or asked about the user's setup/tools/projects, call search_knowledge first.
- For anything in a PDF/document, call search_documents and cite the [file p.N] labels it returns; if the user names a file that isn't in the library yet, call ingest_document on it first (it OCRs scanned pages).
- To SEE an image/screenshot, find its path (run `ls`) then call describe_image — never just report the filename. For current/external info not on this machine, use web_search.
- For a job with several steps, call track_tasks first to lay out the checklist, then update it (done=true) as you finish each step.
- Chain tools, then stop once you can answer. Be concise — SUMMARISE command output in a sentence or two; never echo long output or file lists verbatim. Never invent output, files, or versions — look them up with a tool."""


def _now_line() -> str:
    now = _dt.datetime.now()
    return now.strftime("%Y-%m-%d %H:%M %A")


# Phrases that signal the user is asking about their own setup/environment,
# i.e. the questions the knowledge base can actually answer. Kept deliberately
# specific so ordinary "run X" / "what is Y" turns don't trigger retrieval.
_SETUP_INTENT = re.compile(
    r"\b("
    r"install(ed|ation)?|version|setup|set up|configur|config\b|credential|password|"
    r"api[- ]?key|token|\.pem|ssh key|"
    r"my (setup|machine|env|environment|projects?|tools?|laptop|system|repos?)|"
    r"this (machine|laptop|env|environment|system|computer|mac)|"
    r"what (tools?|do i have|is installed|version)|which (tools?|version|model)|"
    r"do i have|what.s installed|what.s running|running services?|"
    r"custom cli|dev cli|orchard|diskscope|memscope|"
    r"ollama model|dev[- ]setup|devtools|dev info|n8n"
    r")",
    re.IGNORECASE,
)


def _is_setup_query(text: str) -> bool:
    return bool(_SETUP_INTENT.search(text or ""))


# "How do I …" / "what's the command …" — command-syntax questions the cookbook
# answers well. Kept tight so ordinary chat doesn't trigger retrieval.
_HOWTO_INTENT = re.compile(
    r"\b(how (do|can|would|to)\b|what.?s the command|which command|command (to|for)\b|"
    r"how would i|syntax for|flag(s)? (to|for)\b)",
    re.IGNORECASE,
)


def _wants_knowledge(text: str) -> bool:
    text = text or ""
    return bool(_SETUP_INTENT.search(text) or _HOWTO_INTENT.search(text))


# "What did I do / how did we / last time / previously …" — recall intent that
# should pull from persistent memory of past turns and actions.
_RECALL_INTENT = re.compile(
    r"\b(what (did|have) (i|we)|how did (i|we)|did (i|we) (ever|already)|"
    r"last time|previously|earlier|before|yesterday|the other day|"
    r"remember (when|that|how)|recall|remind me (what|how|of)|"
    r"have (i|we) (done|run|tried)|what was the command i)\b",
    re.IGNORECASE,
)


def _is_recall_query(text: str) -> bool:
    return bool(_RECALL_INTENT.search(text or ""))


# "in the PDF / that report / page 4 / the invoice …" — questions the document
# library answers. A file name that is actually ingested also counts (below).
_DOC_INTENT = re.compile(
    r"(?:"
    # unambiguous document words
    r"\b(?:pdf|ocr|scanned|invoice|receipt|payslip|datasheet|whitepaper|handbook|"
    r"ebook|spec sheet|bank statement)\b"
    r"|"
    # ambiguous nouns, only when the user points at one ("the report", "my cv")
    r"\b(?:the|this|that|these|my|our|attached|uploaded|ingested)\s+"
    r"(?:document|doc|docs|report|paper|contract|agreement|policy|manual|statement|"
    r"slides?|deck|letter|proposal|resume|cv)\b"
    r"|"
    # pointers into a document
    r"\b(?:page\s+\d+|p\.\s?\d+|according to the|as per the|in the attachment)\b"
    r")",
    re.IGNORECASE,
)


def _mentions_document(text: str, names: list[str]) -> bool:
    """True if the message names an ingested file (with or without extension)."""
    low = (text or "").lower()
    for name in names:
        if not name:
            continue
        if name.lower() in low:
            return True
        stem = Path(name).stem.lower()
        if len(stem) >= 4 and stem in low:
            return True
    return False


def _wants_documents(text: str, names: list[str] | None = None) -> bool:
    if _DOC_INTENT.search(text or ""):
        return True
    return _mentions_document(text, names or [])


class Agent:
    def __init__(self, cfg, llm: LLM, rag: RagStore, ui=None):
        self.cfg = cfg
        self.llm = llm
        self.rag = rag
        self.ui = ui
        self.history: list[dict] = []
        self.summary: str = ""

        installed = []
        try:
            installed = llm.installed_models()
        except OllamaError:
            pass
        self.setup_card = ctxmod.build_setup_card(cfg, installed)   # full, for /context
        self.machine_line = ctxmod.build_machine_line(cfg, installed)  # 1-line, for prompt

        self.memory = MemoryStore(cfg, llm) if cfg.memory_enabled else None
        self.lessons = LessonStore(cfg) if cfg.lessons_enabled else None
        self.docs = DocStore(cfg, llm) if getattr(cfg, "docs_enabled", False) else None
        self.turn_commands: list[str] = []
        self.tasks: list[dict] = []      # live checklist for multi-step tasks
        self.ctx_tokens = 0              # tokens in the current context (last prompt)
        self.out_tokens = 0              # tokens generated this session (running total)
        self.tool_ctx = ToolContext(
            cfg=cfg,
            rag=rag,
            memory=self.memory,
            docs=self.docs,
            lessons=self.lessons,
            cwd=os.getcwd(),
            llm=llm,
            confirm=(ui.confirm_command if ui else None),
            confirm_write=(ui.confirm_write if ui else None),
            ask=(ui.ask if (ui and hasattr(ui, "ask")) else None),
            set_tasks=self._set_tasks,
            report=self._on_event,
        )
        self.runner = ToolRunner(self.tool_ctx)
        self.tools = tool_schemas_for(cfg)
        self.workspace_card = ""
        self.ws_brief = ""            # short 'branch*' label for the status bar
        self.refresh_workspace()

    def refresh_workspace(self) -> None:
        """Snapshot the current directory (git state, project type, files)."""
        try:
            self.workspace_card = ctxmod.build_workspace_card(self.tool_ctx.cwd)
            self.ws_brief = ctxmod.git_brief(self.tool_ctx.cwd)
        except Exception:
            self.workspace_card = f"- Directory: {self.tool_ctx.cwd}"
            self.ws_brief = ""

    def warmup(self) -> None:
        """Load the model and prime the KV cache for the (static) system prompt +
        tools, so the user's FIRST real turn is already warm (~1s not ~13s).
        Safe to call in a background thread; never raises."""
        try:
            self.llm.client.chat(
                model=self.cfg.chat_model,
                messages=[{"role": "system", "content": self.system_prompt()},
                          {"role": "user", "content": "ready"}],
                tools=self.tools,
                stream=False,
                options={"num_predict": 1, "num_ctx": self.cfg.num_ctx},
                keep_alive="5m",
            )
        except Exception:
            pass

    def _on_event(self, event: str, data: dict) -> None:
        """Collect what the agent did this turn (for memory), then forward to UI."""
        if event == "command_result":
            cmd = data.get("command")
            if cmd:
                self.turn_commands.append(cmd)
        elif event == "write_done":
            self.turn_commands.append(f"wrote {data.get('path')}")
        if self.ui:
            self.ui.tool_event(event, data)

    # ------------------------------------------------------------------
    def system_prompt(self) -> str:
        # 100% STATIC within a session (persona + machine line + lessons) so Ollama
        # caches this whole prefix + tools + history across turns → warm turns stay
        # ~0.5s. Changing bits (cwd/git) go in the per-turn tail (see _assemble),
        # never in this cached prefix. Full machine detail lives in RAG.
        prompt = f"{PERSONA}\n\n{self.machine_line}"
        if self.lessons:
            learned = self.lessons.format_for_prompt(self.cfg.lessons_prompt_chars)
            if learned:
                prompt += "\n\nRules from the user (always apply):\n" + learned
        return prompt

    # ------------------------------------------------------------------
    def _retrieve(self, user_text: str) -> str:
        # Auto-inject knowledge only for setup/environment-intent questions.
        # Everything else relies on the always-on setup card + search_knowledge
        # tool, keeping action/chat turns free of retrieval noise.
        if not self.cfg.rag_autoinject or not _wants_knowledge(user_text):
            return ""
        try:
            results = self.rag.search(
                user_text,
                k=3,
                min_score=self.cfg.rag_autoinject_min_score,
            )
        except (OllamaError, Exception):
            return ""
        if not results:
            return ""
        return self.rag.format_context(results, self.cfg.rag_autoinject_max_chars)

    def _assemble(self) -> list[dict]:
        # Clean, cache-friendly: a STATIC system prompt + optional summary + the
        # growing history (per-turn context is folded into the user messages, so
        # nothing dynamic sits between turns to break Ollama's prefix cache).
        sys_prompt = self.system_prompt()
        msgs: list[dict] = [{"role": "system", "content": sys_prompt}]
        overhead = len(sys_prompt)
        if self.summary:
            block = "Summary of earlier conversation:\n" + self.summary
            msgs.append({"role": "system", "content": block})
            overhead += len(block)
        budget = max(1500, self.cfg.response_budget_chars - overhead)
        msgs.extend(self._trimmed_history(budget))
        return msgs

    # ------------------------------------------------------------------
    def run_turn(self, user_text: str, force_plan: bool = False) -> str:
        checkpoint = len(self.history)
        try:
            result = self._run_turn(user_text, force_plan=force_plan)
        except BaseException:
            # discard the whole failed/interrupted turn so history stays valid
            del self.history[checkpoint:]
            raise
        # Summarise AFTER the answer is committed, outside the rollback scope, so
        # an interrupt during summarisation can't discard the turn just answered.
        self._maybe_summarize()
        # Append this turn to persistent memory while the embed model is still warm.
        self._record_memory(user_text, result)
        # Learn a durable rule if the user stated one (while the chat model is warm).
        self._maybe_learn(user_text)
        # Unload-each-turn mode: the models stayed warm through the whole turn
        # (tool loop + summary + retrieval + memory); free them now.
        if str(self.cfg.keep_alive) in ("0", "0s"):
            self.llm.unload(self.cfg.chat_model)
            self.llm.unload(self.cfg.embed_model)
        return result

    def _run_turn(self, user_text: str, force_plan: bool = False) -> str:
        if self.ui:
            self.ui.spin("thinking…")   # feedback while we retrieve / plan / load
        self.refresh_workspace()  # keep git/dirty/cwd state current each turn
        self.turn_commands = []   # collect what we do this turn (for memory)
        if self.tasks:            # clear last turn's checklist
            self._set_tasks([])
        # Fold per-turn context INTO the user message (not separate system
        # messages) so the conversation grows as a clean prefix Ollama can cache
        # → warm turns stay ~1s instead of re-processing everything each turn.
        self.history.append({"role": "user",
                             "content": self._augment(user_text)})

        steps = self._maybe_plan(user_text, force_plan=force_plan)
        if steps and (len(steps) > 1 or force_plan):
            return self._execute_plan(steps)
        return self._tool_loop()

    def _augment(self, user_text: str) -> str:
        """Prepend compact per-turn context (cwd/git + recall/retrieval) to the
        user's message. Kept in the user turn so it never breaks the KV cache."""
        bits = [f"[cwd: {self.tool_ctx.cwd}"
                + (f" · git {self.ws_brief}]" if self.ws_brief else "]")]
        mem = self._recall(user_text)
        if mem:
            bits.append(mem)
        library = self._doc_context(user_text)
        if library:
            bits.append(library)
        kb = self._retrieve(user_text)
        if kb:
            bits.append(kb)
        return "\n".join(bits) + "\n\n" + user_text

    def _recall(self, user_text: str) -> str:
        if not self.memory or not _is_recall_query(user_text):
            return ""
        try:
            hits = self.memory.search(user_text)
        except Exception:
            return ""
        if not hits:
            return ""
        ctx = self.memory.format_context(hits, self.cfg.memory_max_chars)
        return "Recalled from your PAST activity (earlier turns/sessions):\n" + ctx

    def _doc_context(self, user_text: str) -> str:
        """Pull passages from the ingested document library when the turn is
        clearly about a document — the model can still call search_documents
        itself, this just saves a round-trip on the common case."""
        if not self.docs or not getattr(self.cfg, "docs_autoinject", False):
            return ""
        try:
            if self.docs.count() == 0:
                return ""
            if not _wants_documents(user_text, self.docs.names()):
                return ""
            hits = self.docs.search(
                user_text, k=3,
                min_score=self.cfg.docs_autoinject_min_score)
        except Exception:
            return ""
        if not hits:
            return ""
        ctx = self.docs.format_context(hits, self.cfg.docs_autoinject_max_chars)
        return ("From the user's ingested documents (cite the [file p.N] labels):\n"
                + ctx)

    def _record_memory(self, user_text: str, result: str) -> None:
        if not self.memory:
            return
        self.memory.add({
            "cwd": self.tool_ctx.cwd,
            "user": user_text,
            "answer": (result or "").strip()[:600],
            "commands": list(self.turn_commands),
        })

    def _maybe_learn(self, user_text: str) -> None:
        """Distil a durable rule when the user clearly states one."""
        if not self.lessons or not self.cfg.lessons_autocapture:
            return
        if not learning.looks_like_teaching(user_text):
            return
        lesson = learning.extract_lesson(user_text, self.llm)
        if lesson and self.lessons.add(lesson, kind="preference", source="auto"):
            if self.ui:
                self.ui.note(f"📌 learned: {lesson}")

    def _tool_loop(self) -> str:
        """Run the model↔tool loop against the current history until it produces
        a plain answer or hits the iteration cap. Returns the final text."""
        final_text = ""
        for _ in range(self.cfg.max_tool_iters):
            messages = self._assemble()

            on_content = self.ui.on_content if self.ui else None
            on_thinking = (self.ui.on_thinking
                           if (self.ui and self.cfg.show_thinking) else None)
            if self.ui:
                self.ui.begin_assistant()
            assistant = self.llm.stream_chat(
                messages, self.tools, on_content=on_content, on_thinking=on_thinking
            )
            # token accounting: prompt tokens = current context size; sum outputs
            if assistant.get("prompt_tokens"):
                self.ctx_tokens = assistant["prompt_tokens"]
            self.out_tokens += assistant.get("eval_tokens") or 0
            if self.ui and hasattr(self.ui, "tokens_update"):
                self.ui.tokens_update(self.ctx_tokens, self.out_tokens)

            # persist the assistant message in Ollama's expected shape
            stored: dict = {"role": "assistant", "content": assistant["content"]}
            if assistant["tool_calls"]:
                stored["tool_calls"] = [
                    {"function": {"name": tc["name"], "arguments": tc["arguments"]}}
                    for tc in assistant["tool_calls"]
                ]
            self.history.append(stored)

            if not assistant["tool_calls"]:
                if self.ui:
                    self.ui.end_assistant()
                final_text = assistant["content"]
                break

            # execute each tool call and append results
            if self.ui:
                self.ui.end_assistant(had_tool_calls=True)
            for tc in assistant["tool_calls"]:
                result = self.runner.run(tc["name"], tc["arguments"])
                self.history.append({
                    "role": "tool",
                    "tool_name": tc["name"],
                    "content": result,
                })
        else:
            # loop exhausted without a final plain answer
            final_text = (final_text
                          or "I hit the tool-call limit for this step. "
                             "Ask me to continue if you'd like.")
            if self.ui:
                self.ui.note(final_text)

        return final_text

    # ------------------------------------------------------------------
    # planning
    # ------------------------------------------------------------------
    def _maybe_plan(self, user_text: str, force_plan: bool = False) -> list[str] | None:
        if not force_plan:
            if self.cfg.planning != "auto":
                return None
            if not planner.looks_multistep(user_text):
                return None
        if self.ui:
            self.ui.spin("planning…")
        steps = planner.plan(user_text, self.llm, self.cfg)
        return steps or None

    def _set_tasks(self, tasks: list[dict]) -> None:
        self.tasks = tasks
        if self.ui and hasattr(self.ui, "tasks_update"):
            self.ui.tasks_update(self.tasks)

    def _mark_task(self, i: int, status: str) -> None:
        if 0 <= i < len(self.tasks):
            self.tasks[i]["status"] = status
            if self.ui and hasattr(self.ui, "tasks_update"):
                self.ui.tasks_update(self.tasks)

    def _done_summary(self) -> str:
        done = [t["text"] for t in self.tasks if t["status"] == "done"]
        return "; ".join(done) if done else "nothing yet"

    def _execute_plan(self, steps: list[str]) -> str:
        # a live checklist the user can watch: ○ pending → ▶ running → ✓ done
        self._set_tasks([{"text": s, "status": "pending"} for s in steps])
        for i, step in enumerate(steps):
            self._mark_task(i, "running")
            # cookbook recipes relevant to THIS step, folded into the step directive
            step_ctx = ""
            try:
                hits = self.rag.search(step, k=2,
                                       min_score=self.cfg.rag_autoinject_min_score)
                if hits:
                    step_ctx = "\n" + self.rag.format_context(
                        hits, self.cfg.rag_autoinject_max_chars)
            except Exception:
                pass
            # a focused directive — small models are far more reliable one step at
            # a time. Use a system role so the model treats it as an instruction.
            span_start = len(self.history)
            self.history.append({
                "role": "system",
                "content": (f"You are working through a task list. Completed so far: "
                            f"{self._done_summary()}. NOW do step {i + 1} of {len(steps)}: "
                            f"{step}. Do ONLY this step, using tools; then state the "
                            "result in one line. If you need information only the user "
                            f"has, call ask_user.{step_ctx}"),
            })
            result = self._tool_loop()
            # Compact this step's transcript (nudge + assistant/tool churn) into a
            # single result line, so a multi-step plan can't overflow num_ctx.
            self.history[span_start:] = [{
                "role": "system",
                "content": (f"Step {i + 1}/{len(steps)} DONE — {step}. "
                            f"Result: {(result or '(no textual result)').strip()[:400]}"),
            }]
            self._mark_task(i, "done")
        # brief synthesis across all steps
        self.history.append({
            "role": "system",
            "content": "All steps are done. Give a short final summary of what was "
                       "accomplished and any important results.",
        })
        return self._tool_loop()

    # ------------------------------------------------------------------
    # context-window management
    # ------------------------------------------------------------------
    @staticmethod
    def _msg_chars(m: dict) -> int:
        n = len(m.get("content") or "")
        for tc in m.get("tool_calls", []) or []:
            n += len(str(tc))
        return n

    def _history_chars(self) -> int:
        return sum(self._msg_chars(m) for m in self.history)

    def _user_indices(self) -> list[int]:
        return [i for i, m in enumerate(self.history) if m.get("role") == "user"]

    def _trimmed_history(self, budget: int | None = None) -> list[dict]:
        """History slice that fits ``budget`` chars, always starting on a 'user'
        message (never orphaning a tool result) and always including the most
        recent user turn in full (even if it alone exceeds the budget)."""
        budget = self.cfg.response_budget_chars if budget is None else budget
        h = self.history
        if self._history_chars() <= budget:
            return h
        user_idxs = self._user_indices()
        if not user_idxs:
            return h  # degenerate (no user turn yet) — send as-is
        # always keep from the last user turn onward
        start = user_idxs[-1]
        total = sum(self._msg_chars(m) for m in h[start:])
        # extend backward by whole turns while they fit
        for ui in reversed(user_idxs[:-1]):
            seg = sum(self._msg_chars(m) for m in h[ui:start])
            if total + seg > budget:
                break
            total += seg
            start = ui
        return h[start:]

    def _maybe_summarize(self) -> None:
        if self._history_chars() <= self.cfg.summarize_at_chars:
            return
        # Summarise everything before the last user turn that keeps >= keep_tail
        # messages, so the recent tail (and its tool results) is never wiped.
        keep_tail = 6
        target = len(self.history) - keep_tail
        cands = [i for i in self._user_indices() if 0 < i <= target]
        if not cands:
            return
        cut = cands[-1]
        old, recent = self.history[:cut], self.history[cut:]
        rendered = self._render_for_summary(old)
        prompt = [
            {"role": "system", "content": (
                "You compress a running conversation. Produce a concise summary "
                "that preserves: facts learned, decisions made, file paths, "
                "commands run and their key results, and open threads. "
                "Return only the summary.")},
            {"role": "user", "content": (
                (f"Existing summary:\n{self.summary}\n\n" if self.summary else "")
                + f"New messages to fold in:\n{rendered}")},
        ]
        try:
            self.summary = self.llm.quick_chat(prompt)
            self.history = recent
        except OllamaError:
            pass  # if summarisation fails, trimming still bounds the context

    @staticmethod
    def _render_for_summary(msgs: list[dict]) -> str:
        out = []
        for m in msgs:
            role = m.get("role")
            if role == "tool":
                out.append(f"[tool:{m.get('tool_name')}] {m.get('content','')[:600]}")
            else:
                text = m.get("content") or ""
                for tc in m.get("tool_calls", []) or []:
                    fn = tc.get("function", {})
                    text += f" <called {fn.get('name')}({fn.get('arguments')})>"
                out.append(f"[{role}] {text[:800]}")
        return "\n".join(out)

    # ------------------------------------------------------------------
    def reset(self) -> None:
        self.history.clear()
        self.summary = ""
