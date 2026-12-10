#!/usr/bin/env python3
"""Check provision_ecs against the real ecs module and Score provisioner (sibling checkouts of score-tf-modules and
score-gp-aws-rds): the advertised inputs, platform settings that are never inputs, launch_type normalisation,
validation before score-api, execution through /cgi-bin/ecs and the delete-all summaries that mention ECS.
Runs without network or an API key."""
import json
import os
from pathlib import Path
import sys
import tempfile
import uuid

import httpx
from capability_fixtures import MAIN_TF, PROVISIONER, make_repo
from starlette.testclient import TestClient

from a2a_server import _outcome, build_app
from score_api import ScoreApi
from store import CapabilityStore

REPOS = Path(os.environ.get("REPOS_ROOT", Path(__file__).resolve().parents[2]))
MODULES = REPOS / "score-tf-modules"
PROVISIONER_FILE = REPOS / "score-gp-aws-rds" / "ecs" / ".score-k8s" / "ecs.provisioners.yaml"
if not ((MODULES / "ecs").is_dir() and PROVISIONER_FILE.is_file()):
    print(f"Skipped ecs checks: {MODULES / 'ecs'} or {PROVISIONER_FILE} is not checked out.")
    sys.exit(0)

TOKEN, APP_SECRET = "test-token", "app-secret"
TOOL = "infra.aws_terraform.provision_ecs"
GUID = "7b1a2b3c-0000-4000-8000-0000000000e5"
INPUTS = {"workload", "service_name", "aws_account_id", "region", "environment", "launch_type", "image",
          "container_port", "health_check_path", "cpu", "memory", "desired_count", "min_count", "max_count",
          "instance_type", "enable_bastion", "bastion_access_mode"}
calls: list[tuple[str, dict]] = []


async def fake_score_api(request: httpx.Request) -> httpx.Response:
    endpoint, body = request.url.path.removeprefix("/cgi-bin/"), json.loads(request.content)
    calls.append((endpoint, body))
    return httpx.Response(200, json={"status": "ok", "guid": GUID, "terraform_cr": f"ecs-{GUID}",
                                     "namespace": "default", "output_secret": f"tf-output-{GUID}"})


def rpc(client: TestClient, data: dict) -> dict:
    body = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": {
        "messageId": str(uuid.uuid4()), "role": "ROLE_USER", "parts": [{"data": data}]}}}
    response = client.post("/", json=body, headers={"A2A-Version": "1.0", "Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200 and "result" in response.json(), response.text
    return response.json()["result"]


with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    tmp = Path(tmp)
    module_files = {f"ecs/{p.name}": p.read_text(encoding="utf-8") for p in (MODULES / "ecs").glob("*.tf")}
    make_repo(tmp / "modules", {"terraform-aws/main.tf": MAIN_TF, **module_files}, "v1")
    make_repo(tmp / "score", {".score-k8s/pg.provisioners.yaml": PROVISIONER,
                              "ecs/.score-k8s/ecs.provisioners.yaml": PROVISIONER_FILE.read_text(encoding="utf-8"),
                              "ecs/.score-k8s/state.yaml": "workloads: {}\nresources: {}\n"}, "v1")
    store = CapabilityStore(str(tmp / "modules"), None, str(tmp / "score"), None, tmp / "work",
                            describe=lambda facts, roots: facts, check_interval=0)
    score_api = ScoreApi("http://score-api", APP_SECRET, transport=httpx.MockTransport(fake_score_api))
    app = build_app(store, public_url="http://agent/", auth_token=TOKEN, warm_up=False, score_api=score_api)

    with TestClient(app) as client:
        facts = store.facts().report
        ecs = next(c for c in facts["capabilities"] if c["id"] == "ecs")
        assert [e["score_type"] for e in ecs["score"]["entrypoints"]] == ["ecs"], ecs["score"]["entrypoints"]
        assert ecs["score"]["binding_issues"] == [], ecs["score"]["binding_issues"]

        manifest = rpc(client, {"skill": "list_capabilities"})["message"]["parts"][1]["data"]
        tools = {t["id"]: t for t in manifest["tools"]}
        schema = tools[TOOL]["inputSchema"]
        props = schema["properties"]
        # Platform settings (runner role, fixed bastion address) and network allow-lists are never inputs.
        assert set(props) == INPUTS, sorted(set(props) ^ INPUTS)
        assert set(schema["required"]) == {"workload", "service_name", "aws_account_id", "region"}, schema["required"]
        assert props["launch_type"]["enum"] == ["FARGATE", "EC2"] and props["launch_type"]["default"] == "FARGATE"
        assert props["container_port"]["type"] == "number" and props["container_port"]["default"] == 8080
        assert props["service_name"]["pattern"].startswith("^[a-z]"), props["service_name"]
        # The bastion is advertised like the EKS bundle: on by default, ssm or ssh; its fixed address never an input.
        assert props["enable_bastion"]["type"] == "boolean" and props["enable_bastion"]["default"] is True, props["enable_bastion"]
        assert props["bastion_access_mode"]["enum"] == ["ssm", "ssh"], props["bastion_access_mode"]
        assert "ECS" in tools["infra.score_api.delete_all_resources"]["description"]

        request = {"workload": "tapestry-ecs", "service_name": "tapestry-demo", "aws_account_id": "412662188858",
                   "region": "us-east-1"}
        # A form label ("Ec2") is normalised to the AWS value; only what the user gave is sent.
        task = rpc(client, {"skill": "call_tool", "tool": TOOL, "arguments": {
            **request, "launch_type": "Ec2", "health_check_path": "/healthz", "bastion_access_mode": "SSH"}})["task"]
        assert task["status"]["state"] == "TASK_STATE_COMPLETED", task["status"]
        text = task["status"]["message"]["parts"][0]["text"]
        assert f"ecs-{GUID}" in text and f"tf-output-{GUID}" in text and "NLB" in text and "bastion" in text, text
        endpoint, body = calls[-1]
        assert endpoint == "ecs", endpoint
        assert body == {**request, "launch_type": "EC2", "health_check_path": "/healthz", "bastion_access_mode": "ssh"}, body

        before = len(calls)
        for bad, field in (({**request, "launch_type": "k8s"}, "launch_type"),
                           ({**request, "service_name": "Tapestry_Demo"}, "service_name"),
                           ({**request, "health_check_path": "healthz"}, "health_check_path"),
                           ({**request, "bitbucket_repository_uuid": "{01234567-89ab-cdef-0123-456789abcdef}"},
                            "bitbucket_repository_uuid"),
                           ({**request, "vpc_cidr": "10.0.0.0/16"}, "vpc_cidr"),
                           ({**request, "bastion_access_mode": "rdp"}, "bastion_access_mode"),
                           ({**request, "bastion_eip_allocation_id": "eipalloc-01c9e84df5abe6ee2"},
                            "bastion_eip_allocation_id")):
            data = rpc(client, {"skill": "call_tool", "tool": TOOL, "arguments": bad})["message"]["parts"][1]["data"]
            assert data["verdict"] == "rejected" and field in {i["field"] for i in data["issues"]}, (field, data)
        assert len(calls) == before, "invalid requests must not reach score-api"

# delete-all summaries name the ECS stacks.
dry = _outcome({"status": "dry_run", "would_delete_workloads": "", "would_delete_ecs_workloads": "tapestry-ecs"})
assert "ECS services [tapestry-ecs]" in dry, dry
done = _outcome({"status": "partial", "wiped_workloads": "", "wiped_ecs_workloads": "tapestry-ecs",
                 "ecs_destroyed_by_terraform": f"ecs-{GUID} ", "ecs_destroy_in_progress": ""})
assert "ECS workloads [tapestry-ecs]" in done and f"ecs-{GUID}" in done, done
running = _outcome({"status": "partial", "wiped_workloads": "", "wiped_ecs_workloads": "x",
                    "ecs_destroy_in_progress": f"ecs-{GUID}"})
assert "Still being destroyed" in running and f"ecs-{GUID}" in running, running

print("Capability ECS checks passed: real ecs provisioner, advertised inputs only, launch_type normalised, "
      "invalid requests stopped before score-api, execution via /cgi-bin/ecs, delete-all summaries.")
