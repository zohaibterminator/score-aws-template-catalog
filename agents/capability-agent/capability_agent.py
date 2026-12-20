#!/usr/bin/env python3
"""LLM agent that crawls Git repositories to find what Score workloads can deploy through Terraform.

Any model works: the crawl talks to an OpenAI-compatible chat completions endpoint (LiteLLM serves every model it
knows this way), so switching models is a setting, not a code change.
"""
from __future__ import annotations

import argparse
import inspect
import json
import os
import logging
from pathlib import Path
import re
import tempfile
import typing
from typing import Annotated, Any, Callable
import urllib.error
import urllib.request

from pydantic import BaseModel, BeforeValidator, Field, create_model

import report as report_builder
from git_source import checkout

log = logging.getLogger(__name__)
DEFAULT_MODULE_REPO = "https://github.com/zohaibterminator/score-tf-modules.git"
DEFAULT_MODEL = "claude-opus-5"
DEFAULT_BASE_URL = "https://api.anthropic.com"   # its OpenAI-compatible endpoint; normally LLM_BASE_URL is LiteLLM
LLM_TIMEOUT_SECONDS = 900.0
LLM_MAX_TOKENS = 16000
MAX_FILE_BYTES = 60_000
# score-k8s's generic built-in provisioners (added by `score-k8s init`). They describe no platform capability
# and are large (~28k tokens between two projects), so the crawl never reads them.
SKIPPED_FILES = ("zz-default.provisioners.yaml",)


class ParameterNote(BaseModel):
    terraform_variable: str
    effect: str = Field(description="What changes in the deployed infrastructure when this is set")


class BehaviourNote(BaseModel):
    resource: str = Field(description="Resource address exactly as in the facts, e.g. aws_db_instance.this")
    attribute: str
    description: str = Field(description="Plain-language rule, e.g. 'Multi-AZ only when environment is prod'")


class Constraint(BaseModel):
    text: str
    evidence: str = Field(description="'modules:<path>' or 'score:<path>' of the file that shows this")


class CapabilityDraft(BaseModel):
    id: str = Field(description="Capability id exactly as in the facts")
    summary: str = Field(description="One sentence: what a Score workload can get from this capability")
    aws_service: str
    parameters: list[ParameterNote]
    behaviours: list[BehaviourNote]
    constraints: list[Constraint]


def _decode_capabilities(value: Any) -> Any:
    # Some models send the list as a JSON string, sometimes wrapped in {"capabilities": [...]}.
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return value
    if isinstance(value, dict) and "capabilities" in value:
        value = value["capabilities"]
    return value


Capabilities = Annotated[list[CapabilityDraft], BeforeValidator(_decode_capabilities)]


SYSTEM_PROMPT = """You catalogue what a platform can deploy. Terraform modules are run by tofu-controller \
when a Score workload requests a resource. You have read-only tools over Git checkouts of the repositories.

Crawl the repositories before answering:
1. list_files for every repository.
2. read_file every Terraform file (*.tf) and every Score provisioner (.score-k8s/*.provisioners.yaml), \
plus READMEs that explain them. Pay attention to comments: they often state intent and policy. Read each file once;
skip score-k8s's built-in zz-default.provisioners.yaml files, which are not platform capabilities.
3. get_facts to check your reading against the parsed variables, resources, conditions and Score bindings.
Then call submit_capabilities exactly once, describing every capability id from the facts:
- summary and aws_service in plain language;
- an effect for each parameter a developer or platform can influence;
- a description for every conditional behaviour listed in the facts;
- constraints and caveats (limits, security posture, deletion or backup policy), each with the file that shows it.
Use only ids, variables, resources and attributes that appear in the facts. Do not guess values that are not in the files."""


def file_tools(roots: dict[str, Path]) -> list[Callable[..., str]]:
    """Read-only, sandboxed access to the Git checkouts."""

    def resolve(repo: str, path: str = "") -> Path:
        if repo not in roots:
            raise ValueError(f"repo must be one of {sorted(roots)}")
        root = roots[repo].resolve()
        target = (root / path).resolve()
        if not target.is_relative_to(root) or ".git" in target.relative_to(root).parts:
            raise ValueError("path is outside the repository")
        return target

    def list_files(repo: str) -> str:
        """List every file in a repository checkout.

        Args:
            repo: Which repository: 'modules' (Terraform) or 'score' (Score provisioners).
        """
        root = resolve(repo)
        return "\n".join(
            p.relative_to(root).as_posix() for p in sorted(root.rglob("*"))
            if p.is_file() and not {".git", ".terraform", "vendor"}.intersection(p.relative_to(root).parts)
            and p.name not in SKIPPED_FILES
        )

    def read_file(repo: str, path: str) -> str:
        """Read a text file from a repository checkout.

        Args:
            repo: Which repository: 'modules' (Terraform) or 'score' (Score provisioners).
            path: File path relative to the repository root, as printed by list_files.
        """
        target = resolve(repo, path)
        if not target.is_file():
            return f"No such file: {path}"
        if target.name in SKIPPED_FILES:
            return f"Skipped: {path} holds score-k8s's built-in default provisioners, not platform capabilities."
        return target.read_text(encoding="utf-8", errors="replace")[:MAX_FILE_BYTES]

    return [list_files, read_file]


def crawl_tools(roots: dict[str, Path], report: dict[str, Any], captured: dict[str, Any]) -> list[Callable[..., str]]:
    def get_facts() -> str:
        """Return the parsed facts for every capability: Terraform variables, resources, conditions and Score bindings."""
        return json.dumps(report["capabilities"], default=str)

    def submit_capabilities(capabilities: Capabilities) -> str:
        """Submit the final capability descriptions. Call exactly once, after crawling.

        Args:
            capabilities: One entry per capability id in the facts.
        """
        captured["draft"] = {"capabilities": [c.model_dump() for c in capabilities]}
        return "Submitted."

    return [*file_tools(roots), get_facts, submit_capabilities]


class Tool:
    """A Python function offered to the model: its JSON schema, and a call that validates the arguments first."""

    def __init__(self, fn: Callable[..., str]):
        self.fn = fn
        self.name = fn.__name__
        doc = inspect.getdoc(fn) or ""
        self.description = doc.split("\n\n")[0].strip()
        hints = typing.get_type_hints(fn, include_extras=True)
        arg_docs = dict(re.findall(r"^\s+(\w+): (.+)$", doc.partition("Args:")[2], flags=re.M))
        fields = {name: (hints[name], Field(description=arg_docs.get(name)))
                  for name in inspect.signature(fn).parameters}
        self.args_model = create_model(f"{self.name}_args", **fields)
        self.parameters = _inline_refs(self.args_model.model_json_schema())

    def spec(self) -> dict[str, Any]:
        return {"type": "function",
                "function": {"name": self.name, "description": self.description, "parameters": self.parameters}}

    def call(self, arguments: dict[str, Any] | str) -> str:
        if isinstance(arguments, str):
            arguments = json.loads(arguments or "{}")
        validated = self.args_model.model_validate(arguments)
        return self.fn(**{name: getattr(validated, name) for name in type(validated).model_fields})


def _inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Resolve $ref/$defs and drop pydantic's titles: not every model behind a gateway accepts references."""
    defs = schema.pop("$defs", {})

    def walk(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(defs[node["$ref"].rsplit("/", 1)[-1]])
            return {k: walk(v) for k, v in node.items() if not (k == "title" and isinstance(v, str))}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(schema)


def _chat_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    return f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"


def _stream_round(url: str, api_key: str, body: dict[str, Any]) -> dict[str, Any]:
    """One streamed chat completion: the assistant's text, tool calls, finish reason and token usage."""
    request = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": f"Bearer {api_key}", "Content-Type": "application/json", "Accept": "text/event-stream"})
    text, calls, finish, usage = [], {}, None, {}
    try:
        # The timeout applies to each read: streaming keeps tokens flowing, so an idle timeout in front of the
        # gateway (e.g. an ingress closing silent connections after 60 s) cannot cut a long response.
        with urllib.request.urlopen(request, timeout=LLM_TIMEOUT_SECONDS) as response:
            for raw in response:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                chunk = json.loads(data)
                usage = chunk.get("usage") or usage
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if delta.get("content"):
                        text.append(delta["content"])
                    for part in delta.get("tool_calls") or []:
                        slot = calls.setdefault(part.get("index", 0), {"id": "", "name": "", "arguments": ""})
                        function = part.get("function") or {}
                        slot["id"] = part.get("id") or slot["id"]
                        slot["name"] = slot["name"] or function.get("name") or ""
                        slot["arguments"] += function.get("arguments") or ""
                    finish = choice.get("finish_reason") or finish
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"LLM gateway answered HTTP {exc.code}: {detail}") from None
    return {"text": "".join(text), "calls": [calls[i] for i in sorted(calls)], "finish": finish, "usage": usage}


def run_llm(system: str, prompt: str, tools: list[Callable[..., str]], model: str, max_iterations: int,
            base_url: str, api_key: str, label: str = "llm", done: Callable[[], bool] = lambda: False) -> str:
    """Run a tool loop on any model behind an OpenAI-compatible endpoint (LiteLLM serves every model this way).

    Returns the model's last text. Stops as soon as done() is true, so no round is spent after the result is in.
    No automatic retries: a gateway timeout must not re-send (and re-bill) a request whose first copy the gateway
    still completes upstream. Logs the tokens it used.
    """
    by_name = {t.name: t for t in map(Tool, tools)}
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
    url, rounds = _chat_url(base_url), 0
    used = {"prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0}
    final = ""
    try:
        while rounds < max_iterations:
            result = _stream_round(url, api_key, {
                "model": model, "messages": messages, "tools": [t.spec() for t in by_name.values()],
                "max_tokens": LLM_MAX_TOKENS, "stream": True, "stream_options": {"include_usage": True}})
            rounds += 1
            usage = result["usage"]
            used["prompt_tokens"] += usage.get("prompt_tokens") or 0
            used["completion_tokens"] += usage.get("completion_tokens") or 0
            used["cached_tokens"] += (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
            final = result["text"] or final
            if result["finish"] == "length":
                raise RuntimeError("The model's response hit max_tokens before finishing.")
            if result["finish"] == "content_filter":
                raise RuntimeError("The model's provider filtered the response.")
            if not result["calls"]:
                break
            calls = [{"id": c["id"] or f"call_{rounds}_{i}", "type": "function",
                      "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}}
                     for i, c in enumerate(result["calls"])]
            messages.append({"role": "assistant", "content": result["text"] or None, "tool_calls": calls})
            for call in calls:
                name = call["function"]["name"]
                try:
                    if name not in by_name:
                        raise ValueError(f"unknown tool {name}; use one of {sorted(by_name)}")
                    output = by_name[name].call(call["function"]["arguments"])
                except Exception as exc:  # the model sees the error and can correct its call
                    output = f"Error: {type(exc).__name__}: {exc}"
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": output})
            if done():
                break
    finally:
        log.info("LLM %s (%s): %d rounds, input %d, cached %d, output %d tokens", label, model, rounds,
                 used["prompt_tokens"], used["cached_tokens"], used["completion_tokens"])
    return final


def describe_with_llm(report: dict[str, Any], roots: dict[str, Path], model: str = DEFAULT_MODEL,
                      base_url: str | None = None, api_key: str | None = None) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    run_llm(
        SYSTEM_PROMPT,
        f"Repositories available: {', '.join(sorted(roots))}. "
        f"Capability ids: {', '.join(c['id'] for c in report['capabilities'])}. Crawl them and submit the capabilities.",
        crawl_tools(roots, report, captured),
        model,
        max_iterations=40,
        base_url=base_url or llm_settings()["base_url"],
        api_key=api_key or llm_settings()["api_key"] or "",
        label="crawl",
        done=lambda: "draft" in captured,
    )
    if "draft" not in captured:
        raise RuntimeError("The model did not submit capabilities.")
    return report_builder.merge_llm(report, captured["draft"], roots, model)


def llm_settings() -> dict[str, str | None]:
    """LLM_* settings, falling back to the older ANTHROPIC_* names. *_API_KEY_FILE reads a Vault-injected file."""
    def first(*names: str) -> str | None:
        for name in names:
            if os.environ.get(name):
                return os.environ[name]
            if path := os.environ.get(f"{name}_FILE"):
                return Path(path).read_text(encoding="utf-8").strip() or None
        return None

    return {"api_key": first("LLM_API_KEY", "ANTHROPIC_API_KEY"),
            "base_url": first("LLM_BASE_URL", "ANTHROPIC_BASE_URL") or DEFAULT_BASE_URL,
            "model": first("LLM_MODEL", "ANTHROPIC_MODEL") or DEFAULT_MODEL}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--module-repo", default=DEFAULT_MODULE_REPO, help="Git URL or local repo path of Terraform modules")
    parser.add_argument("--ref", help="Branch, tag or commit of the module repo (default: its default branch)")
    parser.add_argument("--score-repo", help="Optional Git URL or local path of a Score workload repo with .score-k8s provisioners")
    parser.add_argument("--score-ref", help="Branch, tag or commit of the Score repo")
    parser.add_argument("--no-llm", action="store_true", help="Return the parsed facts only, without calling the LLM")
    parser.add_argument("--model", default=llm_settings()["model"], help="Default: LLM_MODEL")
    parser.add_argument("--base-url", default=llm_settings()["base_url"], help="Default: LLM_BASE_URL")
    parser.add_argument("--output", type=Path, help="Write the JSON report here instead of stdout")
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory(prefix="capability-agent-", ignore_cleanup_errors=True) as tmp:
        workdir = Path(tmp)
        modules = checkout(args.module_repo, args.ref, workdir / "modules")
        score = checkout(args.score_repo, args.score_ref, workdir / "score") if args.score_repo else None
        result = report_builder.build(modules, score)
        if not args.no_llm:
            roots = {"modules": modules.path} | ({"score": score.path} if score else {})
            result = describe_with_llm(result, roots, args.model, base_url=args.base_url)

    text = json.dumps(result, indent=2, default=str)
    if args.output:
        args.output.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
