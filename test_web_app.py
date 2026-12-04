"""Offline Web platform regressions; fake agents verify orchestration, not product acceptance."""
from __future__ import annotations

import io
import json
import os
import re
import socket
import subprocess
import tempfile
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

import acceptance_evidence
import agent
import manage
import product
import tools
import tools_delivery as delivery
import tools_development as development
import tools_requirements as requirements
import workflow
from execution_policy import authorization_scope
from requirement_templates import requirement_template


ROOT = Path(__file__).resolve().parent
FLOW_PATH = ROOT / "workflows" / "web_app_product.yaml"


class WebAppTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="web-app-tests-", dir=tools.WORKSPACE)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        for module in (tools, manage, requirements, workflow):
            self.enterContext(patch.object(module, "WORKSPACE", self.root))
        self.enterContext(patch.dict(tools._PROJECT_ROOTS, {}, clear=True))
        self.enterContext(authorization_scope(None))
        self.model = self.enterContext(patch.object(agent, "create_model_client", side_effect=AssertionError("real API forbidden")))
        self.spec_path = self.save("requirements.yaml", requirement_template("web_app", "offline-web"))
        self.config_path = self.save("project.yaml", {
            "project": {"name": "offline-web", "platform": "web_app", "version": "0.2.0",
                        "source_dir": "source", "requirement_spec": "requirements.yaml"},
            "build": {"method": "auto"},
        })
        _, self.project = product._project(str(self.config_path))
        self.project["_config_path"] = str(self.config_path)
        self.variables = product._vars(self.config_path, self.project)
        self.flow = yaml.safe_load(FLOW_PATH.read_text(encoding="utf-8"))

    def save(self, name, data):
        path = self.root / name
        path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
        return path

    def run_flow(self, *, missing=(), failed=(), blocked_step="", claim_only=False):
        agents = []

        def factory(**options):
            step = self.flow["steps"][len(agents)]
            self.assertEqual(options["allowed_tools"], step["allowed_tools"])
            calls = [{"name": name, "success": name not in failed,
                      "status": "failed" if name in failed else "completed"}
                     for name in step["required_tools"] if name not in missing]
            text = ("offline fake-agent orchestration only\nSTEP_STATUS: BLOCKED" if step["id"] == blocked_step
                    else "offline fake-agent orchestration only\nSTEP_STATUS: COMPLETED")
            runner = SimpleNamespace(last_status="completed", tool_calls=[] if claim_only else calls,
                                     usage={}, run=lambda prompt: text)
            agents.append(runner)
            return runner

        with redirect_stdout(io.StringIO()):
            result = workflow.run_workflow(str(FLOW_PATH), self.variables, auto_confirm=True,
                                           agent_factory=factory, return_result=True)
        self.model.assert_not_called()
        return result, agents

    def test_platform_registration_and_project_variables(self):
        self.assertIn("web_app", requirements.PLATFORMS)
        self.assertEqual(product.WORKFLOWS["web_app"], FLOW_PATH.name)
        self.assertEqual(self.variables["project_dir"], str(self.source))
        self.assertEqual(self.variables["spec_path"], str(self.spec_path))
        self.assertEqual(self.variables["version"], "0.2.0")

    def test_web_template_has_quantified_unapproved_local_cases(self):
        spec = requirement_template("web_app", "web")
        self.assertEqual(requirements._validate_spec(spec), [])
        self.assertEqual(spec["baseline_status"], "draft_requires_customer_review")
        self.assertEqual([req["id"] for req in spec["requirements"]], ["FR-001", "SAFE-001", "NFR-001"])
        for req in spec["requirements"][:2]:
            self.assertEqual(req["method"], "bench_test")
            self.assertEqual(req["evidence_scope"], "local_simulation")
            self.assertRegex(req["acceptance"], r"\d")
            self.assertIn("客户", req["source"])
            self.assertEqual(req["trace"], {"design": [], "code": [], "tests": []})
        functional, security = spec["requirements"][:2]
        self.assertIn("浏览器", functional["acceptance"])
        self.assertIn("后端", functional["acceptance"])
        self.assertIn("401/403/4xx", security["acceptance"])
        self.assertIn("10", security["acceptance"])

    def test_web_nfr_requires_target_environment_resources_and_24_hours(self):
        nfr = requirement_template("web_app", "web")["requirements"][-1]
        self.assertEqual(nfr["method"], "bench_test")
        self.assertEqual(nfr["evidence_scope"], "device")
        for phrase in ("目标", "24 小时", "CPU", "RSS", "连接数", "P95", "客户批准预算"):
            self.assertIn(phrase, nfr["acceptance"])
        self.assertNotIn("固件", nfr["acceptance"])

    def test_existing_platform_templates_keep_their_methods(self):
        for platform in requirements.PLATFORMS - {"web_app"}:
            with self.subTest(platform=platform):
                spec = requirement_template(platform, "unchanged")
                self.assertEqual(requirements._validate_spec(spec), [])
                self.assertEqual(spec["requirements"][-1]["method"], "stress_test")
                self.assertNotIn("evidence_scope", spec["requirements"][-1])
        self.assertEqual(requirement_template("stm32", "firmware")["requirements"][0]["method"], "hil_test")

    def test_templates_are_independent_and_unknown_platform_rejected(self):
        first = requirement_template("web_app", "one")
        first["requirements"][0]["trace"]["tests"].append("changed")
        self.assertEqual(requirement_template("web_app", "two")["requirements"][0]["trace"]["tests"], [])
        with self.assertRaises(ValueError):
            requirement_template("unknown-web", "invalid")

    def test_local_evidence_cannot_prove_target_nfr(self):
        spec = requirement_template("web_app", "web")
        (self.source / "app.py").write_text("VERSION = 'fixture'\n", encoding="utf-8")
        spec["project"]["source_dir"] = "source"
        for req in spec["requirements"]:
            req["trace"]["code"] = ["source/app.py"]
            document = requirements.build_evidence_document(
                self.spec_path, spec, [req["id"]], scope="local_simulation", reporter="offline-fixture",
                run_id="scope-check", checks=[{"name": "fixture only", "status": "PASS"}])
            issues = acceptance_evidence.document_issues(document, spec, req, document["source_sha256"], {})
            if req["id"] == "NFR-001":
                self.assertIn("证据范围与需求 evidence_scope 不一致", issues)
            else:
                self.assertEqual(issues, [])

    def test_init_web_sets_auto_build_and_does_not_overwrite(self):
        target = manage.init_project("new-web", "web_app", "New Web")
        self.assertEqual(target, self.root / "new-web")
        project = yaml.safe_load((target / "project.yaml").read_text(encoding="utf-8"))
        spec = yaml.safe_load((target / "requirements.yaml").read_text(encoding="utf-8"))
        self.assertEqual(project["build"]["method"], "auto")
        self.assertEqual(project["project"]["platform"], "web_app")
        self.assertEqual(spec["baseline_status"], "draft_requires_customer_review")
        before = (target / "project.yaml").read_bytes()
        with self.assertRaises(ValueError):
            manage.init_project("new-web", "web_app")
        self.assertEqual((target / "project.yaml").read_bytes(), before)

    def test_doctor_reads_manifest_with_source_alias_without_process_or_network(self):
        manifest = {"scripts": {"build": "vite build", "test": "vitest run"},
                    "dependencies": {"react": "fixture"}}
        path = self.source / "package.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        before = {item.relative_to(self.root): item.read_bytes() for item in self.root.rglob("*") if item.is_file()}
        # CI machines can contain unrelated service passwords whose values
        # collide with public metadata keys. This is a schema/IO test, so keep
        # the real PATH but isolate ambient credentials; redaction tests retain
        # their own explicit credential fixtures.
        with patch.dict(os.environ, development._tool_environment(), clear=True), \
                patch.object(development, "inspect_dev_project", wraps=development.inspect_dev_project) as inspect, \
                patch.object(subprocess, "Popen") as popen, patch.object(subprocess, "run") as command, \
                patch.object(socket, "create_connection") as network, patch.object(urllib.request, "urlopen") as fetch:
            result = product.doctor(self.project)
        inspect.assert_called_once_with("source")
        self.assertTrue(result.outcome.success, result)
        data = json.loads(result)
        self.assertIn("root", data, result)
        self.assertEqual(data["root"], "source")
        self.assertEqual(data["manifests"][0]["path"], "package.json")
        self.assertEqual(data["scripts"]["package.json"], manifest["scripts"])
        self.assertEqual(tools._PROJECT_ROOTS["source"], self.source)
        for mock in (popen, command, network, fetch, self.model):
            mock.assert_not_called()
        after = {item.relative_to(self.root): item.read_bytes() for item in self.root.rglob("*") if item.is_file()}
        self.assertEqual(before, after)

    def test_doctor_empty_project_reports_no_manifests(self):
        result = json.loads(product.doctor(self.project))
        self.assertEqual(result["manifests"], [])
        self.assertEqual(result["scripts"], {})

    def test_doctor_invalid_manifest_reports_warning(self):
        (self.source / "package.json").write_text("{invalid", encoding="utf-8")
        result = json.loads(product.doctor(self.project))
        self.assertTrue(result["warnings"])
        self.assertEqual(result["scripts"], {})

    def test_doctor_does_not_create_missing_source(self):
        self.project["project"]["source_dir"] = "missing"
        result = product.doctor(self.project)
        self.assertFalse(result.outcome.success)
        self.assertNotIn("source", tools._PROJECT_ROOTS)
        self.assertFalse((self.root / "missing").exists())

    def test_workflow_permissions_are_explicit_and_registered(self):
        workflow._validate_workflow(self.flow)
        all_required = set()
        for step in self.flow["steps"]:
            self.assertTrue(step["allowed_tools"])
            self.assertTrue(step["required_tools"])
            self.assertLessEqual(set(step["required_tools"]), set(step["allowed_tools"]))
            self.assertLessEqual(set(step["allowed_tools"]), set(tools._REGISTRY))
            all_required.update(step["required_tools"])
        self.assertLessEqual({"inspect_dev_project", "project_search", "search_skills", "load_skill", "run_project_command"}, all_required)
        self.assertNotIn("http_get", {name for step in self.flow["steps"] for name in step["allowed_tools"]})
        for sid in ("build", "acceptance", "deliver"):
            self.assertIs(next(step for step in self.flow["steps"] if step["id"] == sid)["confirm"], True)

    def test_workflow_variables_render_with_only_product_variables(self):
        self.assertLessEqual(set(self.flow["vars"]), set(self.variables))
        context = {"vars": self.variables, "steps": {}}
        for step in self.flow["steps"]:
            rendered = workflow.render(step["task"], context)
            self.assertNotRegex(rendered, r"\{\{\s*(?:vars|steps)\.")
            context["steps"][step["id"]] = "offline fixture"
        used = set(re.findall(r"\{\{vars\.([\w]+)\}\}", FLOW_PATH.read_text(encoding="utf-8")))
        self.assertLessEqual(used, set(self.variables))

    def test_dry_run_renders_every_step_without_agent_or_state_files(self):
        with patch.object(workflow, "_confirm", side_effect=AssertionError("dry-run confirmation")), redirect_stdout(io.StringIO()):
            factory = unittest.mock.Mock(side_effect=AssertionError("dry-run agent"))
            result = workflow.run_workflow(str(FLOW_PATH), self.variables, dry_run=True,
                                           agent_factory=factory, return_result=True)
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(set(result["step_states"].values()), {"dry_run"})
        self.assertEqual(len(result["step_states"]), len(self.flow["steps"]))
        factory.assert_not_called()
        self.model.assert_not_called()
        self.assertFalse((self.root / "workflow_results").exists())

    def test_product_cli_selects_web_workflow_for_dry_run(self):
        with patch.object(product.sys, "argv", ["product.py", "run", str(self.config_path), "--dry-run"]), \
                patch.object(workflow, "_confirm", side_effect=AssertionError("dry-run confirmation")), redirect_stdout(io.StringIO()):
            code = product.main()
        self.assertEqual(code, 0)
        self.model.assert_not_called()
        self.assertFalse((self.root / "workflow_results").exists())

    def test_fake_agent_can_exercise_all_workflow_steps(self):
        result, agents = self.run_flow()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(agents), len(self.flow["steps"]))
        self.assertFalse((self.root / "acceptance_results.yaml").exists())
        self.assertFalse((self.root / "delivery").exists())

    def test_claim_only_cannot_satisfy_required_tools(self):
        result, agents = self.run_flow(claim_only=True)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(len(agents), 1)
        self.assertIn("缺少真实成功工具调用", result["steps"]["baseline"])

    def test_missing_or_failed_required_tools_stop_before_delivery(self):
        for name, sid in (("inspect_dev_project", "baseline"), ("project_search", "baseline"),
                          ("search_skills", "skills"), ("load_skill", "skills"), ("run_project_command", "build")):
            for option in ("missing", "failed"):
                with self.subTest(tool=name, option=option):
                    result, _ = self.run_flow(**{option: (name,)})
                    self.assertEqual(result["status"], "failed")
                    self.assertEqual(result["step_states"][sid], "failed")
                    self.assertNotIn("deliver", result["step_states"])

    def test_browser_block_stops_before_gate_and_package(self):
        result, _ = self.run_flow(blocked_step="acceptance")
        self.assertEqual(result["status"], "blocked")
        self.assertNotIn("gate", result["step_states"])
        self.assertNotIn("deliver", result["step_states"])
        task = next(step["task"] for step in self.flow["steps"] if step["id"] == "acceptance")
        for phrase in ("宿主无适配", "STEP_STATUS: BLOCKED", "HTTP 自测不能替代浏览器验证", "24 小时"):
            self.assertIn(phrase, task)

    def test_gate_and_package_require_successful_tools(self):
        for name in ("check_delivery_gate", "package_delivery", "verify_delivery_package"):
            with self.subTest(tool=name):
                result, _ = self.run_flow(failed=(name,))
                self.assertEqual(result["status"], "failed")
        deliver = next(step for step in self.flow["steps"] if step["id"] == "deliver")
        self.assertIn("allow_incomplete=false", deliver["task"])
        self.assertIn("DELIVERY_PASS", deliver["task"])

    def test_real_gate_and_packager_reject_draft_or_untested_web(self):
        self.assertIn("草案", delivery.check_delivery_gate(str(self.spec_path)))
        spec = requirement_template("web_app", "offline-web")
        spec["baseline_status"] = "approved"
        self.save("requirements.yaml", spec)
        self.assertTrue(delivery.check_delivery_gate(str(self.spec_path)).startswith("DELIVERY_BLOCKED"))
        with authorization_scope(lambda operation: True):
            result = delivery.package_delivery(str(self.spec_path), "0.2.0", str(self.source),
                                               output_dir=str(self.root / "release"))
        self.assertTrue(result.startswith("DELIVERY_BLOCKED"), result)
        self.assertFalse((self.root / "release").exists())
        self.assertFalse(list(self.root.rglob("*.zip")))


if __name__ == "__main__":
    unittest.main()
