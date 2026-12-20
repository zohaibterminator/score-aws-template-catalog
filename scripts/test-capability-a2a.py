#!/usr/bin/env python3
"""Check the capability agent's A2A server against throwaway Git repositories.

The LLM crawl is replaced by a stub, so this runs without network or an API key. It checks the wiring: the LLM
crawls only for list_capabilities (never for free text, check_request or start-up), results are cached per commit,
failures are not cached, and the skills.
"""
from pathlib import Path
import tempfile
import uuid

from capability_fixtures import MAIN_TF, commit, make_fixture
from starlette.testclient import TestClient

import report
import skills
from a2a_server import build_app
from hcl_eval import UNKNOWN, evaluate
from store import CapabilityStore

assert evaluate('var.environment == "prod" ? 7 : 0', {"environment": "dev"}) == 0
assert evaluate("tonumber(var.s) <= 20", {"s": "50"}) is False
assert evaluate('contains(["a", "b"], var.x) && !var.y', {"x": "b", "y": False}) is True
assert evaluate("local.name", {}, {"name": "appdb"}) == "appdb"
assert evaluate("jsondecode(var.ids)", {"ids": '["sg-1"]'}) == ["sg-1"]
assert evaluate('var.missing == "prod"', {}) is UNKNOWN
assert evaluate("somefunc(var.x)", {"x": 1}) is UNKNOWN
assert evaluate('"a${var.x}"', {"x": 1}) is UNKNOWN

TOKEN = "test-token"


def send(client: TestClient, part: dict, token: str | None = TOKEN) -> dict:
    headers = {"A2A-Version": "1.0"} | ({"Authorization": f"Bearer {token}"} if token else {})
    body = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
            "params": {"message": {"messageId": str(uuid.uuid4()), "role": "ROLE_USER", "parts": [part]}}}
    response = client.post("/", json=body, headers=headers)
    return {"status": response.status_code, "body": response.json()}


def reply(result: dict) -> tuple[str, dict]:
    parts = result["body"]["result"]["message"]["parts"]
    return parts[0]["text"], (parts[1]["data"] if len(parts) > 1 else {})


crawls: list[str] = []
fail_next_crawl = False


def fake_llm_crawl(facts: dict, roots: dict) -> dict:
    """Stands in for describe_with_llm: records the crawl and merges a draft the way the real agent's is merged."""
    if fail_next_crawl:
        raise RuntimeError("The model did not submit capabilities.")
    crawls.append(facts["sources"]["terraform_modules"]["commit"])
    draft = {"capabilities": [{
        "id": "terraform-aws", "summary": "PostgreSQL on Amazon RDS", "aws_service": "Amazon RDS",
        "parameters": [{"terraform_variable": "environment", "effect": "prod enables Multi-AZ and backups"}],
        "behaviours": [{"resource": "aws_db_instance.this", "attribute": "multi_az", "description": "prod only"}],
        "constraints": [{"text": "Engine is PostgreSQL", "evidence": "modules:terraform-aws/main.tf"}]}]}
    return report.merge_llm(facts, draft, roots, "fake")


with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    tmp = Path(tmp)
    module_repo, score_repo = make_fixture(tmp)
    store = CapabilityStore(str(module_repo), None, str(score_repo), None, tmp / "work",
                            describe=fake_llm_crawl, check_interval=0)
    app = build_app(store, public_url="http://agent/", auth_token=TOKEN, warm_up=False)

    with TestClient(app) as client:
        assert client.get("/readyz").status_code == 503

        # A failed crawl (model down, key revoked) does not break discovery: the deterministic facts are served,
        # with the same tools and inputs and plainer descriptions, and nothing is cached.
        fail_next_crawl = True
        text, data = reply(send(client, {"data": {"skill": "list_capabilities"}}))
        [tool] = data["tools"]
        assert tool["id"] == "infra.aws_terraform.provision_postgres", tool["id"]
        assert tool["description"] == "Provision aws_db_instance.this.", tool["description"]
        assert set(tool["inputSchema"]["properties"]) == {"region", "environment", "instance_class", "storage_gb"}
        assert store.snapshot is None and crawls == []
        fail_next_crawl = False

        # Cost guard: right after a failure the agent backs off instead of re-running a paid crawl; still answers.
        text, data = reply(send(client, {"data": {"skill": "list_capabilities"}}))
        assert data["tools"] and crawls == [], text
        assert 0 < store.retry_in() <= 60
        store._retry_at = 0.0  # the backoff has passed

        # Free text is never sent to the LLM and never crawls.
        text, _ = reply(send(client, {"text": "What capabilities do you have?"}))
        assert text.startswith("Free-text questions are not answered"), text
        assert crawls == [], "free text must not crawl"

        # list_capabilities is the only request that crawls; later ones at the same commit reuse it.
        text, data = reply(send(client, {"data": {"skill": "list_capabilities", "detail": "summary"}}))
        assert data["capabilities"][0]["summary"] == "PostgreSQL on Amazon RDS"
        text, data = reply(send(client, {"data": {"skill": "list_capabilities", "detail": "summary"}}))
        assert data["capabilities"][0]["aws_service"] == "Amazon RDS"
        assert len(crawls) == 1, crawls
        first_commit = store.snapshot.commits[0]
        assert client.get("/readyz").status_code == 200

        card = client.get("/.well-known/agent-card.json").json()
        assert [s["id"] for s in card["skills"]] == ["list_capabilities", "check_request"]
        assert card["securitySchemes"]["bearer"]["httpAuthSecurityScheme"]["scheme"] == "bearer"
        assert card["supportedInterfaces"][0]["protocolBinding"] == "JSONRPC"

        assert send(client, {"data": {"skill": "list_capabilities"}}, token=None)["status"] == 401
        assert send(client, {"data": {"skill": "list_capabilities"}}, token="wrong")["status"] == 401

        # Default listing is the tool manifest other agents discover.
        text, manifest = reply(send(client, {"data": {"skill": "list_capabilities"}}))
        assert set(manifest) == {"provider", "discoveryMode", "manifestDigest", "plane", "tools"}
        assert manifest["plane"] == "resource"
        assert manifest["provider"] == "valueops" and manifest["discoveryMode"] == "agent-discovery-live"
        assert manifest["manifestDigest"].startswith("sha256:") and len(manifest["manifestDigest"]) == 71
        [tool] = manifest["tools"]
        assert list(tool) == ["agent", "provider", "name", "id", "description", "inputSchema", "annotations"] or \
            set(tool) == {"agent", "provider", "name", "id", "description", "inputSchema", "annotations"}
        assert tool["id"] == "infra.aws_terraform.provision_postgres"
        assert (tool["agent"], tool["provider"], tool["name"]) == ("infra", "aws_terraform", "provision_postgres")
        assert tool["description"] == "PostgreSQL on Amazon RDS"
        schema = tool["inputSchema"]
        assert set(schema["properties"]) == {"region", "environment", "instance_class", "storage_gb"}
        assert schema["properties"]["environment"] == {"type": "string", "default": "dev",
                                                       "description": "prod enables Multi-AZ and backups"}
        assert schema["required"] == [] and schema["additionalProperties"] is False
        assert tool["annotations"] == {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True,
                                       "openWorldHint": True}
        assert "- infra.aws_terraform.provision_postgres: PostgreSQL on Amazon RDS" in text
        again = reply(send(client, {"data": {"skill": "list_capabilities"}}))[1]
        assert again["manifestDigest"] == manifest["manifestDigest"], "digest must be stable for the same crawl"

        _, data = reply(send(client, {"data": {"skill": "list_capabilities", "detail": "summary"}}))
        [item] = data["capabilities"]
        assert set(item) == {"capability", "summary", "aws_service", "params", "outputs"}, item.keys()
        assert item["capability"] == "postgres.aws-terraform"
        assert {p["name"] for p in item["params"]} == {"region", "environment", "instance_class", "storage_gb"}
        assert next(p for p in item["params"] if p["name"] == "environment")["effect"].startswith("prod enables")
        _, data = reply(send(client, {"data": {"skill": "list_capabilities", "detail": "detailed"}}))
        [item] = data["capabilities"]
        assert item["constraints"][0]["text"] == "Engine is PostgreSQL" and item["conditional_behaviours"]

        text, data = reply(send(client, {"data": {"skill": "check_request", "request": {
            "score_type": "postgres", "params": {"environment": "prod", "storage_gb": 10},
            "expect": {"multi_az": True, "backup_retention_period": 7}}}}))
        assert text == "accepted", text
        assert data["resolved_attributes"]["aws_db_instance.this.db_name"] == "appdb"
        assert data["resolved_attributes"]["aws_db_instance.this.publicly_accessible"] is True
        assert data["score_resource"]["params"]["storage_gb"] == 10

        text, data = reply(send(client, {"data": {"skill": "check_request", "request": {
            "score_type": "postgres", "params": {"environment": "dev", "storage_gb": 50, "publicly_accessible": False,
                                                 "colour": "red"},
            "expect": {"multi_az": True}}}}))
        problems = {i["field"]: i["problem"] for i in data["issues"]}
        assert data["verdict"] == "rejected"
        assert problems["storage_gb"].startswith("fails Terraform validation")
        assert problems["publicly_accessible"] == "not settable from Score; set by platform"
        assert problems["colour"] == "unknown parameter"
        assert problems["expect.multi_az"] == "would be False, not True"

        _, data = reply(send(client, {"data": {"skill": "check_request", "request": {"score_type": "redis"}}}))
        assert data["verdict"] == "unsupported" and data["issues"][0]["available"] == ["postgres.aws-terraform"]

        assert len(crawls) == 1, "same commit must not be re-crawled"

        # A new commit adds a required variable the provisioner does not set. check_request sees it at once from the
        # deterministic facts, without an LLM crawl; the next list_capabilities crawls the new commit.
        commit(module_repo, {"terraform-aws/main.tf": MAIN_TF + 'variable "subnet_group" { type = string }\n'}, "v2")
        text, data = reply(send(client, {"data": {"skill": "check_request", "request": {"score_type": "postgres"}}}))
        assert len(crawls) == 1, "check_request must never crawl with the LLM"
        assert data["verdict"] == "rejected" and data["issues"][0]["field"] == "subnet_group", data
        assert store.facts_snapshot.commits[0] != first_commit
        reply(send(client, {"data": {"skill": "list_capabilities"}}))
        assert len(crawls) == 2 and store.snapshot.commits[0] != first_commit
        [cap] = store.snapshot.report["capabilities"]
        assert any("required variable `subnet_group`" in i for i in cap["score"]["binding_issues"])

        # Cost guard: once the hourly crawl budget is used up, a new commit is not crawled; the previous
        # crawl keeps being served until the budget frees up.
        store.max_crawls_per_hour = len(store._llm_crawls)
        served = store.snapshot.commits
        commit(module_repo, {"terraform-aws/main.tf": MAIN_TF + 'variable "extra" { default = "x" }' + chr(10)}, "v3")
        reply(send(client, {"data": {"skill": "list_capabilities"}}))
        assert len(crawls) == 2 and store.snapshot.commits == served, crawls
        assert store.retry_in() > 0

    assert skills.check_request(store.snapshot.report, {"capability_id": "terraform-aws"})["verdict"] == "rejected"

    # A pod restart reuses the saved crawl of unchanged commits instead of paying for a new one.
    cache = tmp / "cache"
    first = CapabilityStore(str(module_repo), None, str(score_repo), None, tmp / "work-a",
                            describe=fake_llm_crawl, check_interval=0, cache_dir=cache)
    before = len(crawls)
    first.current()
    assert len(crawls) == before + 1 and (cache / "crawl.json").exists()
    restarted = CapabilityStore(str(module_repo), None, str(score_repo), None, tmp / "work-b",
                                describe=fake_llm_crawl, check_interval=0, cache_dir=cache)
    assert restarted.snapshot is not None, "the saved crawl must load at start-up"
    restarted.current()
    assert len(crawls) == before + 1, "a restart with unchanged commits must not crawl again"
    commit(module_repo, {"terraform-aws/main.tf": MAIN_TF + 'variable "after_restart" { default = "x" }' + chr(10)}, "v4")
    restarted.max_crawls_per_hour = 100
    restarted.current()
    assert len(crawls) == before + 2, "a new commit after a restart crawls once"
    other = CapabilityStore(str(module_repo), "does-not-matter", str(score_repo), None, tmp / "work-c",
                            describe=fake_llm_crawl, check_interval=0, cache_dir=cache)
    assert other.snapshot is None, "a crawl saved for other refs is never served"

# No LLM configured at all: list_capabilities answers from the facts for free and never tries a crawl.
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    tmp = Path(tmp)
    module_repo, score_repo = make_fixture(tmp)
    store = CapabilityStore(str(module_repo), None, str(score_repo), None, tmp / "work", describe=None, check_interval=0)
    with TestClient(build_app(store, public_url="http://agent/", auth_token=TOKEN, warm_up=False)) as client:
        _, data = reply(send(client, {"data": {"skill": "list_capabilities"}}))
        assert [t["id"] for t in data["tools"]] == ["infra.aws_terraform.provision_postgres"]
        assert store.snapshot is None and store.retry_in() == 0

print("Capability A2A checks passed: LLM crawl only for list_capabilities, cache per commit, failed crawls not "
      "cached, agent card, bearer auth, list/check skills.")
