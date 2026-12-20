#!/usr/bin/env python3
"""Check the capability agent against throwaway Git repositories, without network or an LLM."""
import json
from pathlib import Path
import tempfile

from capability_fixtures import make_fixture

import capability_agent
import report
from git_source import checkout

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    tmp = Path(tmp)
    module_repo, score_repo = make_fixture(tmp)
    # Uncommitted work must not leak into the report: capabilities come from Git.
    (module_repo / "terraform-aws/extra.tf").write_text('resource "aws_s3_bucket" "b" {}\n', encoding="utf-8")

    modules = checkout(str(module_repo), "v1.0.0", tmp / "work/modules")
    score = checkout(str(score_repo), None, tmp / "work/score")
    assert len(modules.commit) == 40 and modules.ref == "v1.0.0"
    result = report.build(modules, score)

    [cap] = result["capabilities"]
    assert cap["id"] == "terraform-aws"
    assert cap["terraform"]["resources"] == ["aws_db_instance.this"], "uncommitted file leaked"
    params = {p["terraform_variable"]: p for p in cap["parameters"]}
    assert {"resource": "provider.aws", "attribute": "region", "kind": "variable"} in params["region"]["drives"]
    assert any(d["attribute"] == "identifier" for d in params["resource_guid"]["drives"]), "locals not traced"
    assert params["storage_gb"]["validations"] == ["tonumber(var.storage_gb) <= 20"]
    source = lambda name: params[name]["score_sources"][0]  # noqa: E731
    assert source("region") == {"provisioner": "template://test/postgres", "set_by": "developer",
                                "score_param": "region", "default": "us-east-1"}
    assert source("publicly_accessible")["set_by"] == "platform" and source("publicly_accessible")["value"] == "true"
    assert source("password") == {"provisioner": "template://test/postgres", "set_by": "secret",
                                  "detail": "Kubernetes Secret secret-{{ .Guid }}"}
    assert source("resource_guid")["set_by"] == "score"
    assert [b["attribute"] for b in cap["conditional_behaviours"]] == ["multi_az", "backup_retention_period"]
    assert {"resource": "aws_db_instance.this", "attribute": "engine", "value": "postgres"} in cap["fixed_settings"]
    entry = cap["score"]["entrypoints"][0]
    assert entry["outputs"] == [
        {"name": "host", "source": "terraform_output", "terraform_output": "host"},
        {"name": "name", "source": "literal", "value": "appdb"},
    ]
    assert entry["example"]["resources"]["<name>"]["params"] == {
        "region": "us-east-1", "environment": "dev", "instance_class": "db.t3.micro", "storage_gb": "20"}
    issues = cap["score"]["binding_issues"]
    assert issues == [".score-k8s/pg.provisioners.yaml sets `not_declared`, which terraform-aws does not declare"]

    roots = {"modules": modules.path, "score": score.path}
    draft = {"capabilities": [
        {"id": "terraform-aws", "summary": "PostgreSQL on RDS", "aws_service": "Amazon RDS",
         "parameters": [{"terraform_variable": "environment", "effect": "prod enables Multi-AZ"},
                        {"terraform_variable": "invented", "effect": "x"}],
         "behaviours": [{"resource": "aws_db_instance.this", "attribute": "multi_az", "description": "prod only"},
                        {"resource": "aws_db_instance.this", "attribute": "storage_encrypted", "description": "x"}],
         "constraints": [{"text": "Engine is PostgreSQL", "evidence": "modules:terraform-aws/main.tf"},
                         {"text": "Made up", "evidence": "modules:nope.tf"},
                         {"text": "Escapes", "evidence": "modules:../score/.score-k8s/pg.provisioners.yaml"}]},
        {"id": "ghost", "summary": "x", "aws_service": "x", "parameters": [], "behaviours": [], "constraints": []},
    ]}
    merged = report.merge_llm(result, draft, roots, "test-model")
    cap = merged["capabilities"][0]
    assert cap["summary"] == "PostgreSQL on RDS"
    assert {p["terraform_variable"]: p for p in cap["parameters"]}["environment"]["effect"] == "prod enables Multi-AZ"
    assert cap["conditional_behaviours"][0]["description"] == "prod only"
    assert [c["text"] for c in cap["constraints"]] == ["Engine is PostgreSQL"]
    warnings = " | ".join(merged["extraction"]["warnings"])
    for dropped in ("ghost", "invented", "storage_encrypted", "Made up", "Escapes"):
        assert dropped in warnings, dropped

    # Wrap the tools exactly as the LLM tool loop does, so schemas and argument validation are exercised.
    captured: dict = {}
    tools = {t.name: t for t in map(capability_agent.Tool, capability_agent.crawl_tools(roots, result, captured))}
    assert set(tools) == {"list_files", "read_file", "get_facts", "submit_capabilities"}
    assert tools["submit_capabilities"].parameters["required"] == ["capabilities"]
    spec = tools["read_file"].spec()["function"]
    assert spec["description"] == "Read a text file from a repository checkout."
    assert spec["parameters"]["properties"]["path"]["description"].startswith("File path relative")
    # Schemas are self-contained (no $ref): not every model behind a gateway resolves references.
    assert "$ref" not in json.dumps(tools["submit_capabilities"].parameters)
    assert "terraform-aws/main.tf" in tools["list_files"].call({"repo": "modules"})
    assert 'resource "aws_db_instance"' in tools["read_file"].call({"repo": "modules", "path": "terraform-aws/main.tf"})
    for bad in ("../score/.score-k8s/pg.provisioners.yaml", ".git/config"):
        try:
            tools["read_file"].call({"repo": "modules", "path": bad})
        except ValueError:
            pass
        else:
            raise AssertionError(f"read_file allowed {bad}")
    assert tools["submit_capabilities"].parameters["properties"]["capabilities"]["type"] == "array"
    tools["submit_capabilities"].call({"capabilities": draft["capabilities"][:1]})
    assert captured["draft"]["capabilities"][0]["id"] == "terraform-aws"
    # Some models send the list as a JSON string, or the whole {"capabilities": [...]} object as one.
    for encoded in (json.dumps(draft["capabilities"][:1]), json.dumps({"capabilities": draft["capabilities"][:1]})):
        captured.clear()
        tools["submit_capabilities"].call({"capabilities": encoded})
        assert captured["draft"]["capabilities"][0]["id"] == "terraform-aws", encoded[:40]
    try:
        tools["submit_capabilities"].call({"capabilities": [{"id": "x"}]})
    except Exception:
        pass
    else:
        raise AssertionError("an incomplete submission passed validation")

print("Capability agent checks passed: Git checkout, Terraform facts, Score bindings, LLM grounding, tool sandbox.")

# ---- Cost controls: skipped built-in provisioners, vendored modules ----
import logging

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    root = Path(tmp)
    (root / ".score-k8s").mkdir()
    (root / ".score-k8s" / "zz-default.provisioners.yaml").write_text("- huge: defaults\n", encoding="utf-8")
    (root / ".score-k8s" / "pg.provisioners.yaml").write_text("- uri: x\n", encoding="utf-8")
    list_files, read_file = capability_agent.file_tools({"score": root})
    assert "zz-default" not in list_files("score") and "pg.provisioners.yaml" in list_files("score")
    assert read_file("score", ".score-k8s/zz-default.provisioners.yaml").startswith("Skipped:")

# Vendored third-party modules (score-tf-modules/vendor) are neither capabilities nor crawled.
import terraform_facts

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    root = Path(tmp)
    for d in ("eks", "vendor/terraform-aws-eks", "vendor/terraform-aws-eks/modules/karpenter"):
        (root / d).mkdir(parents=True)
        (root / d / "main.tf").write_text('variable "x" {}\n', encoding="utf-8")
    assert terraform_facts.module_dirs(root) == [root / "eks"], terraform_facts.module_dirs(root)
    list_files, _ = capability_agent.file_tools({"modules": root})
    assert list_files("modules").split() == ["eks/main.tf"], list_files("modules")

# ---- The LLM tool loop against a fake OpenAI-compatible gateway (streamed, as LiteLLM answers) ----
import http.server
import threading

requests_seen: list = []
script: list = []


def sse(*chunks) -> bytes:
    return b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks) + b"data: [DONE]\n\n"


def tool_call_round(index_args: list, usage: dict) -> bytes:
    # The call's id and name come first, its JSON arguments in pieces, as streaming APIs send them.
    chunks = []
    for i, (call_id, name, args) in enumerate(index_args):
        chunks.append({"choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": i, "id": call_id, "type": "function", "function": {"name": name, "arguments": ""}}]}}]})
        for piece in (args[: len(args) // 2], args[len(args) // 2:]):
            chunks.append({"choices": [{"index": 0, "delta": {"tool_calls": [
                {"index": i, "function": {"arguments": piece}}]}}]})
    chunks.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
    chunks.append({"choices": [], "usage": usage})
    return sse(*chunks)


class Gateway(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        requests_seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
        status, payload = script.pop(0)
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream" if status == 200 else "application/json")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
threading.Thread(target=server.serve_forever, daemon=True).start()
base_url = f"http://127.0.0.1:{server.server_port}"


class Capture(logging.Handler):
    records: list = []

    def emit(self, record):
        Capture.records.append(record.getMessage())


logging.getLogger("capability_agent").addHandler(Capture())
logging.getLogger("capability_agent").setLevel(logging.INFO)

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    tmp = Path(tmp)
    module_repo, score_repo = make_fixture(tmp)
    modules = checkout(str(module_repo), "v1.0.0", tmp / "work/modules")
    score = checkout(str(score_repo), None, tmp / "work/score")
    facts = report.build(modules, score)
    roots = {"modules": modules.path, "score": score.path}
    submission = json.dumps({"capabilities": [{
        "id": "terraform-aws", "summary": "PostgreSQL on RDS", "aws_service": "Amazon RDS",
        "parameters": [{"terraform_variable": "environment", "effect": "prod enables Multi-AZ"}],
        "behaviours": [], "constraints": []}]})
    script[:] = [
        (200, tool_call_round([("c1", "list_files", '{"repo": "modules"}'),
                               ("c2", "read_file", '{"repo": "modules", "path": "../escape"}')],
                              {"prompt_tokens": 100, "completion_tokens": 5,
                               "prompt_tokens_details": {"cached_tokens": 10}})),
        (200, tool_call_round([("c3", "submit_capabilities", submission)],
                              {"prompt_tokens": 200, "completion_tokens": 5,
                               "prompt_tokens_details": {"cached_tokens": 20}})),
    ]
    described = capability_agent.describe_with_llm(json.loads(json.dumps(facts)), roots, "any-model",
                                                   base_url=base_url, api_key="test-key")
    assert described["capabilities"][0]["summary"] == "PostgreSQL on RDS"
    assert described["extraction"] == {"method": "llm", "model": "any-model", "warnings": []}, described["extraction"]
    # The loop stops as soon as the result is in: two rounds, no third request.
    assert len(requests_seen) == 2 and not script, len(requests_seen)
    first, second = requests_seen
    assert first["path"] == "/v1/chat/completions" and first["auth"] == "Bearer test-key"
    sent = first["body"]
    assert sent["model"] == "any-model" and sent["stream"] is True and sent["stream_options"] == {"include_usage": True}
    assert sent["max_tokens"] == 16000 and "temperature" not in sent
    assert [t["function"]["name"] for t in sent["tools"]] == ["list_files", "read_file", "get_facts", "submit_capabilities"]
    assert [m["role"] for m in sent["messages"]] == ["system", "user"]
    # The second round carries the assistant's calls and every tool result, errors included, by call id.
    history = second["body"]["messages"]
    assert [m["role"] for m in history] == ["system", "user", "assistant", "tool", "tool"], [m["role"] for m in history]
    assert [c["id"] for c in history[2]["tool_calls"]] == ["c1", "c2"]
    assert history[2]["tool_calls"][0]["function"]["arguments"] == '{"repo": "modules"}'
    assert history[3]["tool_call_id"] == "c1" and "terraform-aws/main.tf" in history[3]["content"]
    assert history[4]["tool_call_id"] == "c2" and history[4]["content"].startswith("Error: ValueError"), history[4]
    line = next(r for r in Capture.records if r.startswith("LLM crawl"))
    assert line == "LLM crawl (any-model): 2 rounds, input 300, cached 30, output 10 tokens", line

    # A base URL that already ends in /v1 is not doubled.
    assert capability_agent._chat_url("http://gw/v1/") == "http://gw/v1/chat/completions"
    assert capability_agent._chat_url("http://litellm.example") == "http://litellm.example/v1/chat/completions"

    # A gateway error is raised once (no retry, so a request is never billed twice) with the gateway's reason.
    requests_seen.clear()
    script[:] = [(401, b'{"error": {"message": "key not allowed to access model"}}')]
    try:
        capability_agent.describe_with_llm(json.loads(json.dumps(facts)), roots, "m", base_url=base_url, api_key="k")
    except RuntimeError as exc:
        assert "HTTP 401" in str(exc) and "not allowed" in str(exc), exc
    else:
        raise AssertionError("a 401 from the gateway must fail the crawl")
    assert len(requests_seen) == 1

    # A model that ends without submitting fails the crawl (nothing is cached), after one round.
    requests_seen.clear()
    script[:] = [(200, sse({"choices": [{"index": 0, "delta": {"content": "Done."}, "finish_reason": "stop"}]}))]
    try:
        capability_agent.describe_with_llm(json.loads(json.dumps(facts)), roots, "m", base_url=base_url, api_key="k")
    except RuntimeError as exc:
        assert "did not submit" in str(exc), exc
    else:
        raise AssertionError("a crawl without a submission must fail")
    assert len(requests_seen) == 1

    # Older ANTHROPIC_* settings still work; LLM_* win when both are set.
    import os
    keyfile = tmp / "key"
    keyfile.write_text("from-file\n", encoding="utf-8")
    saved = {k: os.environ.pop(k, None) for k in ("LLM_API_KEY", "LLM_API_KEY_FILE", "LLM_BASE_URL", "LLM_MODEL",
                                                  "ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY_FILE",
                                                  "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL")}
    try:
        os.environ.update(ANTHROPIC_API_KEY_FILE=str(keyfile), ANTHROPIC_BASE_URL="http://old", ANTHROPIC_MODEL="old-m")
        assert capability_agent.llm_settings() == {"api_key": "from-file", "base_url": "http://old", "model": "old-m"}
        os.environ.update(LLM_BASE_URL="http://new", LLM_MODEL="new-m")
        assert capability_agent.llm_settings() == {"api_key": "from-file", "base_url": "http://new", "model": "new-m"}
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v

server.shutdown()
print("Capability LLM loop passed: any model over an OpenAI-compatible stream, tool results by id, stop on submit, "
      "no retries, token usage logged, ANTHROPIC_* names still read.")
