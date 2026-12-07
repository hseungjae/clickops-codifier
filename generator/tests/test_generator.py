"""코드 생성기(B) 테스트. terraform·AWS·Claude API 없이 돈다:
    python3 -m unittest discover -s generator/tests

terraform은 가짜로 바꿔 끼워서 codify.py의 흐름(생성 → 정리 → 검증 → 재시도 → 합치기)만 확인한다.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools" / "console_to_code"))

import cleanup as llm  # noqa: E402
import codify  # noqa: E402
import hclutil  # noqa: E402
import publish  # noqa: E402
import verify  # noqa: E402

EXAMPLE_CHANGE = json.loads((HERE.parents[1] / "contract" / "example-change.json").read_text())

GENERATED = '''\
# __generated__ by Terraform
resource "aws_security_group" "web_alb" {
  description = "alb"
  ingress = [{
    cidr_blocks = ["0.0.0.0/0"]
    description = "https { not a block }"
    from_port   = 443
  }]
  name   = "web-alb"
  vpc_id = "vpc-0abc1234def567890"
  tags   = {}
}

resource "aws_iam_role" "batch" {
  assume_role_policy = <<EOT
{"Statement": [{"Effect": "Allow"}]}
EOT
  managed_policy_arns = ["arn:aws:iam::aws:policy/ReadOnlyAccess"]
  name                = "batch-runner"
}
'''


class HclUtilTest(unittest.TestCase):
    def test_hcl_string_escapes_interpolation(self):
        self.assertEqual(hclutil.hcl_string('a"${b}'), '"a\\"$${b}"')

    def test_tf_name(self):
        taken = {"aws_security_group.web_alb"}
        self.assertEqual(hclutil.tf_name("web-alb", "aws_security_group", taken), "web_alb_2")
        self.assertEqual(hclutil.tf_name("2026-logs", "aws_s3_bucket", taken), "r_2026_logs")
        self.assertEqual(hclutil.tf_name("---", "aws_iam_role", taken), "iam_role")

    def test_top_level_arguments_ignore_nested_and_heredoc(self):
        args = hclutil.top_level_arguments(GENERATED)
        self.assertEqual(args["aws_security_group.web_alb"], {"description", "ingress", "name", "vpc_id", "tags"})
        self.assertEqual(args["aws_iam_role.batch"], {"assume_role_policy", "managed_policy_arns", "name"})

    def test_literal_ids(self):
        self.assertEqual(hclutil.literal_ids(GENERATED),
                         {"vpc-0abc1234def567890", "arn:aws:iam::aws:policy/ReadOnlyAccess"})

    def test_address_index(self):
        state = {"resources": [{"mode": "managed", "module": "module.network", "type": "aws_vpc", "name": "this",
                                "instances": [{"index_key": 0, "attributes": {"id": "vpc-0abc1234def567890"}}]}]}
        self.assertEqual(hclutil.address_index(state, {"vpc-0abc1234def567890"}),
                         {"vpc-0abc1234def567890": ["module.network.aws_vpc.this[0]"]})


class VerifyTest(unittest.TestCase):
    def test_lint(self):
        problems = verify.lint(GENERATED, {"aws_security_group.web_alb", "aws_s3_bucket.logs"})
        joined = "\n".join(problems)
        self.assertIn("aws_s3_bucket.logs: resource 블록이 없음", joined)
        self.assertIn("aws_iam_role.batch: 가져오기 대상이 아닌", joined)
        self.assertIn("aws_security_group.web_alb: ingress", joined)
        self.assertIn("aws_iam_role.batch: managed_policy_arns", joined)

    def test_check_plan(self):
        ok_plan = {"resource_changes": [
            {"address": "aws_security_group.web_alb", "change": {"actions": ["no-op"], "importing": {"id": "sg-1"}}},
            {"address": "data.aws_vpc.main", "change": {"actions": ["read"]}},
        ]}
        self.assertEqual(verify.check_plan(ok_plan, {"aws_security_group.web_alb"}), [])
        self.assertEqual(verify.summarize(ok_plan), {"import": 1, "add": 0, "change": 0, "destroy": 0})

        drift_plan = {"resource_changes": [
            {"address": "aws_security_group.web_alb", "change": {"actions": ["update"], "importing": {"id": "sg-1"}}},
        ]}
        problems = verify.check_plan(drift_plan, {"aws_security_group.web_alb", "aws_s3_bucket.logs"})
        self.assertEqual(len(problems), 2)
        self.assertIn("update", problems[0])
        self.assertIn("import가 없음", problems[1])


class CleanupPromptTest(unittest.TestCase):
    def test_context_is_stable_and_complete(self):
        args = (GENERATED, {"aws_security_group.web_alb": "sg-1"}, {},
                {"vpc-0abc1234def567890": ["network/terraform.tfstate: aws_vpc.main"]}, None)
        context = llm.build_context(*args)
        self.assertEqual(context, llm.build_context(*args))  # 재시도 때 캐시가 맞으려면 같아야 함
        self.assertIn("- aws_security_group.web_alb = sg-1", context)
        self.assertIn("vpc-0abc1234def567890 -> network/terraform.tfstate: aws_vpc.main", context)
        self.assertTrue(context.rstrip().endswith("```"))

    def test_enabled(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "x", "CONSOLE_TO_CODE_LLM": "off"}):
            self.assertFalse(llm.enabled())
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "x", "CONSOLE_TO_CODE_LLM": "on"}):
            self.assertTrue(llm.enabled())


# --- codify.py 흐름 -----------------------------------------------------------

def raw_block(address: str) -> str:
    tf_type, name = address.split(".")
    if tf_type == "aws_security_group":
        return (f'resource "{tf_type}" "{name}" {{\n  name = "web-alb"\n  ingress = []\n'
                f'  vpc_id = "vpc-0abc1234def567890"\n}}\n')
    return f'resource "{tf_type}" "{name}" {{\n  security_group_id = "sg-0a12b34c56d78e90f"\n}}\n'


def fake_terraform(args, cwd):
    cwd = Path(cwd)
    done = lambda out="": subprocess.CompletedProcess(args, 0, out, "")  # noqa: E731
    imported = re.findall(r"to = (\S+)", "".join(p.read_text() for p in cwd.glob("*.tf")))
    if args[0] == "plan":
        target = next((a.split("=", 1)[1] for a in args if a.startswith("-generate-config-out=")), None)
        if target:
            (cwd / target).write_text("\n".join(raw_block(a) for a in imported))
        (cwd / "tfplan").write_text("binary plan")
        return done()
    if args[0] == "show" and "-json" in args:
        return done(json.dumps({"resource_changes": [
            {"address": a, "change": {"actions": ["no-op"], "importing": {"id": "x"}}} for a in imported]}))
    return done("plan text")


CLEAN_HCL = '''\
resource "aws_security_group" "web_alb" {
  name   = "web-alb"
  vpc_id = "vpc-0abc1234def567890"
}

resource "aws_vpc_security_group_ingress_rule" "sg_0a12b34c56d78e90f_tcp_443" {
  security_group_id = aws_security_group.web_alb.id
}
'''


class CodifyFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        patches = [
            mock.patch.object(codify, "terraform", side_effect=fake_terraform),
            mock.patch.dict(os.environ, {"STATE_BUCKET": "test-state"}),
            mock.patch.object(codify, "lookup_references", return_value=({}, {})),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def run_codify(self):
        result = {"change_id": EXAMPLE_CHANGE["change_id"], "status": "failed", "resources": [],
                  "notes": [], "problems": [], "warnings": [], "attempts": 0}
        codify.codify(EXAMPLE_CHANGE, self.repo, result)
        root = self.repo / "imported" / "123456789012" / "ap-northeast-2"
        return result, root

    def test_without_llm_goes_to_human_when_lint_fails(self):
        with mock.patch.object(llm, "enabled", return_value=False):
            result, root = self.run_codify()
        self.assertEqual(result["status"], "needs_human")
        self.assertEqual(result["source"], "raw")
        self.assertTrue(any("ingress" in p for p in result["problems"]))
        self.assertTrue((root / "backend.tf").exists())
        self.assertIn('allowed_account_ids = ["123456789012"]', (root / "backend.tf").read_text())
        self.assertFalse(list(root.glob("*_imports.tf")), "import 파일은 최종 파일로 합쳐져야 함")
        self.assertFalse((root / "tfplan").exists())

    def test_llm_cleanup_passes(self):
        with mock.patch.object(llm, "enabled", return_value=True), \
                mock.patch.object(llm, "cleanup", return_value={"hcl": CLEAN_HCL, "notes": ["ingress 인자 제거"]}):
            result, root = self.run_codify()
        self.assertEqual((result["status"], result["source"], result["attempts"]), ("ok", "llm", 1))
        self.assertEqual(result["plan_summary"], {"import": 2, "add": 0, "change": 0, "destroy": 0})
        final = (root / f"{EXAMPLE_CHANGE['change_id']}.tf").read_text()
        self.assertIn('to = aws_security_group.web_alb', final)
        self.assertIn('security_group_id = aws_security_group.web_alb.id', final)

    def test_llm_retries_with_problems(self):
        renamed = CLEAN_HCL.replace('"web_alb" {', '"alb" {')
        calls = []

        def fake_cleanup(context, previous=None, problems=None):
            calls.append((previous, problems))
            return {"hcl": renamed if len(calls) == 1 else CLEAN_HCL, "notes": []}

        with mock.patch.object(llm, "enabled", return_value=True), \
                mock.patch.object(llm, "cleanup", side_effect=fake_cleanup):
            result, _ = self.run_codify()
        self.assertEqual((result["status"], result["attempts"]), ("ok", 2))
        previous, problems = calls[1]
        self.assertIn('"alb"', previous)
        self.assertTrue(any("aws_security_group.web_alb: resource 블록이 없음" in p for p in problems))

    def test_llm_error_falls_back_to_raw(self):
        with mock.patch.object(llm, "enabled", return_value=True), \
                mock.patch.object(llm, "cleanup", side_effect=llm.CleanupError("API 오류")):
            result, _ = self.run_codify()
        self.assertEqual((result["status"], result["source"]), ("needs_human", "raw"))
        self.assertIn("자동 정리 1회차 실패: API 오류", result["warnings"])

    def test_everything_managed_is_skipped(self):
        change = dict(EXAMPLE_CHANGE, resources=[dict(r, managed=True) for r in EXAMPLE_CHANGE["resources"]])
        result = {"warnings": []}
        codify.codify(change, self.repo, result)
        self.assertEqual(result["status"], "skipped")


class PublishTextTest(unittest.TestCase):
    RESULT = {"status": "ok", "root": "imported/123456789012/ap-northeast-2",
              "resources": [{"address": "aws_security_group.web_alb", "import_id": "sg-1"}],
              "plan_summary": {"import": 2, "add": 0, "change": 0, "destroy": 0},
              "notes": ["ingress 인자 제거"], "problems": [], "warnings": []}

    def test_summary_and_messages(self):
        self.assertEqual(publish.summary(EXAMPLE_CHANGE), "보안 그룹 1개, 인바운드 규칙 1개")
        ok = publish.message(EXAMPLE_CHANGE, self.RESULT, "https://example.com/pr/1")
        self.assertIn("변경 없음 ✅", ok)
        failed = publish.message(EXAMPLE_CHANGE, {"status": "failed", "problems": ["init 실패:\n긴 로그"]}, None)
        self.assertIn("init 실패:", failed)
        self.assertNotIn("긴 로그", failed)

    def test_pr_body(self):
        body = publish.pr_body(EXAMPLE_CHANGE, self.RESULT)
        self.assertIn("바꾼 사람: @dev1", body)
        self.assertIn("`2 to import, 0 to add, 0 to change, 0 to destroy`", body)
        self.assertIn("- ingress 인자 제거", body)
        self.assertNotIn("사람이 봐야 할 부분", body)


if __name__ == "__main__":
    unittest.main()
