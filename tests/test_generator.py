"""코드 생성기(B) 테스트. terraform·AWS·Claude API 없이 돈다:
    python3 -m unittest discover -s tests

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
sys.path.insert(0, str(HERE.parent / "src" / "generator"))

import cleanup as llm  # noqa: E402
import codify  # noqa: E402
import hclutil  # noqa: E402
import publish  # noqa: E402
import resolve  # noqa: E402
import verify  # noqa: E402

EXAMPLE = json.loads((HERE.parent / "contract" / "example-change.json").read_text())
EXAMPLE_CHANGE = dict(EXAMPLE, events=[])  # HANDLERS 리소스만 있는 변경
REAL = {e["eventName"]: e for e in json.loads((HERE / "fixtures" / "cloudtrail-events.json").read_text())}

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


# --- HANDLERS 밖의 이벤트: 타입·import ID 추론 --------------------------------------

TYPES = {"aws_cloudwatch_log_group", "aws_route", "aws_subnet", "aws_lambda_permission",
         "aws_cloudwatch_event_target", "aws_ssm_parameter", "aws_security_group", "aws_iam_role_policy_attachment"}


def trimmed(*names):
    return {REAL[n]["eventID"]: resolve.trim_event(REAL[n]) for n in names}


def answer_item(name, tf_type, import_id, hint="x"):
    return {"event_id": REAL[name]["eventID"], "tf_type": tf_type, "import_id": import_id, "name_hint": hint}


# 실제 terraform 1.17.3에서 import에 실패했을 때 나온 stderr
REAL_IMPORT_STDERR = """
Error: Cannot import non-existent remote object

While attempting to import an existing object to "aws_route.missing", the
provider detected that no object exists with the given id.

Error: unexpected format for ID (not-a-valid-format), expected EVENTBUSNAME/RULENAME/TARGETID or RULENAME/TARGETID


Error: Value for unconfigurable attribute

  with aws_cloudwatch_log_group.collector,
  on probe.tf line 1:
"""


class ResolveValidateTest(unittest.TestCase):
    EVENTS = trimmed("CreateLogGroup", "CreateRoute", "AddPermission20150331v2", "PutTargets")

    def validate(self, resources, skipped=(), known=frozenset()):
        return resolve.validate({"resources": list(resources), "skipped": list(skipped)},
                                self.EVENTS, TYPES, "123456789012", set(known))

    def test_accepts_ids_built_from_the_event(self):
        check = self.validate([
            answer_item("CreateLogGroup", "aws_cloudwatch_log_group", "/aws/lambda/console-to-code-collector"),
            answer_item("CreateRoute", "aws_route", "rtb-061aa3ff43c03b2df_0.0.0.0/0"),
            answer_item("AddPermission20150331v2", "aws_lambda_permission", "console-to-code-flusher/AllowSchedule"),
            answer_item("PutTargets", "aws_cloudwatch_event_target",
                        "console-to-code-flush/terraform-ndA1FBHZxfJPmrC0LazFGJm0vg"),
        ])
        self.assertEqual(check.problems, [])
        self.assertEqual(len(check.accepted), 4)

    def test_rejects_ids_not_in_the_event(self):
        # 프롬프트 주입 등으로 이 변경과 상관없는 리소스를 가리키는 경우
        check = self.validate([answer_item("CreateRoute", "aws_route", "rtb-0aaaaaaaaaaaaaaaa_0.0.0.0/0")],
                              skipped=[{"event_id": e, "reason": "-"} for e in self.EVENTS
                                       if e != REAL["CreateRoute"]["eventID"]])
        self.assertEqual(check.accepted, [])
        self.assertIn("rtb-0aaaaaaaaaaaaaaaa", check.problem_text()[0])

    def test_rejects_unknown_type_with_suggestion_and_other_account(self):
        check = self.validate([
            answer_item("CreateLogGroup", "aws_cloudwatch_loggroup", "/aws/lambda/console-to-code-collector"),
            answer_item("AddPermission20150331v2", "aws_lambda_permission",
                        "arn:aws:events:ap-northeast-2:999999999999:rule/console-to-code-flush"),
        ])
        text = "\n".join(check.problem_text())
        self.assertIn("비슷한 타입: aws_cloudwatch_log_group", text)
        self.assertIn("이벤트에 없음", text)  # 999999999999는 이벤트에 없다
        self.assertIn("답에 없음", text)       # CreateRoute, PutTargets를 빠뜨림

    def test_other_account_arn(self):
        events = {"e": {"eventID": "e", "requestParameters": {"x": "arn:aws:iam::999999999999:role/r"}}}
        check = resolve.validate({"resources": [{"event_id": "e", "tf_type": "aws_iam_role_policy_attachment",
                                                 "import_id": "r/arn:aws:iam::999999999999:role/r", "name_hint": "r"}],
                                  "skipped": []}, events, TYPES, "123456789012", set())
        self.assertIn("다른 계정의 ARN", check.problem_text()[0])

    def test_denied_known_and_duplicates(self):
        check = self.validate(
            [answer_item("CreateLogGroup", "aws_ssm_parameter", "/aws/lambda/console-to-code-collector"),
             answer_item("CreateRoute", "aws_route", "rtb-061aa3ff43c03b2df_0.0.0.0/0"),
             answer_item("CreateRoute", "aws_route", "rtb-061aa3ff43c03b2df_0.0.0.0/0"),
             answer_item("PutTargets", "aws_cloudwatch_event_target", "console-to-code-flush/terraform-ndA1FBHZxfJPmrC0LazFGJm0vg")],
            skipped=[{"event_id": REAL["AddPermission20150331v2"]["eventID"], "reason": "기존 함수 권한 변경"}],
            known={("aws_cloudwatch_event_target", "console-to-code-flush/terraform-ndA1FBHZxfJPmrC0LazFGJm0vg")})
        self.assertEqual(check.problems, [])
        self.assertEqual([d["tf_type"] for d in check.denied], ["aws_ssm_parameter"])
        self.assertEqual([c["tf_type"] for c in check.accepted], ["aws_route"])
        self.assertEqual(check.skipped[0]["reason"], "기존 함수 권한 변경")

    def test_too_many_resources(self):
        events = {"e": {"eventID": "e", "requestParameters": {"ids": [f"sub-{i:03d}" for i in range(40)]}}}
        answer = {"resources": [{"event_id": "e", "tf_type": "aws_subnet", "import_id": f"sub-{i:03d}",
                                 "name_hint": "s"} for i in range(40)], "skipped": []}
        check = resolve.validate(answer, events, TYPES, "123456789012", set())
        self.assertIn("너무 많음", check.problem_text()[0])

    def test_import_pieces(self):
        self.assertEqual(resolve.import_pieces("batch/arn:aws:iam::aws:policy/ReadOnlyAccess"),
                         ["arn:aws:iam::aws:policy/ReadOnlyAccess", "batch"])
        self.assertEqual(resolve.import_pieces("rtb-1_0.0.0.0/0"), ["rtb-1", "0.0.0.0"])

    def test_import_errors_from_real_output(self):
        imports = {"aws_cloudwatch_log_group.collector": "/aws/lambda/x", "aws_route.missing": "rtb-1_0.0.0.0/0",
                   "aws_cloudwatch_event_target.bad": "not-a-valid-format"}
        errors = resolve.import_errors(REAL_IMPORT_STDERR, imports, {"aws_cloudwatch_log_group.collector"})
        self.assertEqual(set(errors), {"aws_route.missing", "aws_cloudwatch_event_target.bad"})
        self.assertTrue(errors["aws_route.missing"].startswith("Error: Cannot import non-existent remote object"))
        self.assertIn("unexpected format for ID", errors["aws_cloudwatch_event_target.bad"])
        self.assertNotIn("unconfigurable", errors["aws_route.missing"])

    def test_context_is_stable(self):
        events = list(trimmed("CreateLogGroup").values())
        args = ("123456789012", "global", [{"tf_type": "aws_iam_role", "import_id": "r"}], events)
        context = resolve.build_context(*args)
        self.assertEqual(context, resolve.build_context(*args))
        self.assertIn("us-east-1 (global service)", context)
        self.assertIn("- aws_iam_role = r", context)
        self.assertIn(REAL["CreateLogGroup"]["eventID"], context)


FAIL_IMPORT_TYPES = {"aws_route"}


def fake_terraform_with_schema(args, cwd):
    """fake_terraform + providers schema, 그리고 FAIL_IMPORT_TYPES 타입은 import에 실패한다."""
    cwd = Path(cwd)
    if args[:2] == ["providers", "schema"]:
        schema = {"provider_schemas": {"registry.terraform.io/hashicorp/aws": {
            "resource_schemas": {t: {} for t in TYPES}}}}
        return subprocess.CompletedProcess(args, 0, json.dumps(schema), "")
    target = next((a.split("=", 1)[1] for a in args if a.startswith("-generate-config-out=")), None)
    if args[0] == "plan" and target:
        text = "".join(p.read_text() for p in cwd.glob("*.tf"))
        pairs = re.findall(r'to = (\S+)\n\s*id = "([^"]+)"', text)
        ok = [a for a, _ in pairs if a.split(".")[0] not in FAIL_IMPORT_TYPES]
        failed = [a for a, _ in pairs if a.split(".")[0] in FAIL_IMPORT_TYPES]
        (cwd / target).write_text("\n".join(raw_block(a) for a in ok))
        (cwd / "tfplan").write_text("binary plan")
        stderr = "".join(f'\nError: Cannot import non-existent remote object\n\nWhile attempting to import '
                         f'an existing object to "{a}", the provider detected that no object exists.\n' for a in failed)
        return subprocess.CompletedProcess(args, 1 if failed else 0, "", stderr)
    return fake_terraform(args, cwd)


class ResolveFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.located: dict = {}
        self.answers: list = []
        self.calls: list = []

        def fake_infer(context, previous=None, problems=None):
            self.calls.append((context, previous, problems))
            return self.answers[min(len(self.calls), len(self.answers)) - 1]

        for p in [
            mock.patch.object(codify, "terraform", side_effect=fake_terraform_with_schema),
            mock.patch.dict(os.environ, {"STATE_BUCKET": "test-state"}),
            mock.patch.object(codify, "lookup_references", return_value=({}, {})),
            mock.patch.object(codify, "locate_ids", side_effect=lambda ids: {k: v for k, v in self.located.items()
                                                                             if k in ids}),
            mock.patch.object(llm, "enabled", return_value=True),
            mock.patch.object(llm, "infer", side_effect=fake_infer),
            mock.patch.object(llm, "cleanup", side_effect=llm.CleanupError("정리는 이 테스트에서 안 함")),
        ]:
            p.start()
            self.addCleanup(p.stop)

    def run_codify(self, *names, resources=()):
        change = dict(EXAMPLE, resources=list(resources),
                      events=[resolve.trim_event(REAL[n]) for n in names])
        result = {"change_id": change["change_id"], "status": "failed", "resources": [],
                  "notes": [], "problems": [], "warnings": [], "attempts": 0}
        codify.codify(change, self.repo, result)
        return result

    def answer(self, resources=(), skipped=()):
        return {"resources": list(resources), "skipped": list(skipped)}

    def test_inferred_resource_goes_into_pr(self):
        self.answers = [self.answer([answer_item("CreateLogGroup", "aws_cloudwatch_log_group",
                                                 "/aws/lambda/console-to-code-collector",
                                                 "/aws/lambda/console-to-code-collector")])]
        result = self.run_codify("CreateLogGroup", resources=EXAMPLE["resources"][1:])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("- aws_vpc_security_group_ingress_rule = sgr-0123456789abcdef0", self.calls[0][0])  # 이미 찾은 것
        inferred = [r for r in result["resources"] if r.get("inferred")]
        self.assertEqual(inferred, [{"address": "aws_cloudwatch_log_group.aws_lambda_console_to_code_collector",
                                     "import_id": "/aws/lambda/console-to-code-collector", "inferred": True,
                                     "event_name": "CreateLogGroup"}])
        final = (self.repo / result["file"]).read_text()
        self.assertIn('id = "/aws/lambda/console-to-code-collector"', final)

    def test_validation_problems_are_sent_back(self):
        self.answers = [
            self.answer([answer_item("CreateLogGroup", "aws_cloudwatch_loggroup", "/aws/lambda/console-to-code-collector")]),
            self.answer([answer_item("CreateLogGroup", "aws_cloudwatch_log_group", "/aws/lambda/console-to-code-collector")]),
        ]
        result = self.run_codify("CreateLogGroup")
        self.assertEqual((result["status"], len(self.calls)), ("ok", 2))
        _, previous, problems = self.calls[1]
        self.assertEqual(previous["resources"][0]["tf_type"], "aws_cloudwatch_loggroup")
        self.assertIn("비슷한 타입: aws_cloudwatch_log_group", problems[0])

    def test_import_failure_is_retried_then_left_to_human(self):
        route = answer_item("CreateRoute", "aws_route", "rtb-061aa3ff43c03b2df_0.0.0.0/0")
        self.answers = [self.answer([route])]
        result = self.run_codify("CreateRoute")
        self.assertEqual(result["status"], "manual")
        self.assertEqual(len(self.calls), 2)
        self.assertIn("import 실패", self.calls[1][2][0])
        self.assertEqual(result["manual"][0]["event_name"], "CreateRoute")
        self.assertIn("Cannot import non-existent remote object", result["manual"][0]["reason"])

    def test_skipped_denied_and_managed(self):
        self.located = {"/aws/lambda/console-to-code-collector": [
            ("logs/terraform.tfstate", "module.logs.aws_cloudwatch_log_group.collector", "id")]}
        self.answers = [self.answer(
            [answer_item("CreateLogGroup", "aws_cloudwatch_log_group", "/aws/lambda/console-to-code-collector"),
             answer_item("CreateSecret", "aws_ssm_parameter", "console-to-code/github-token")],
            [{"event_id": REAL["PutTargets"]["eventID"], "reason": "기존 규칙에 대상만 추가"}])]
        result = self.run_codify("CreateLogGroup", "CreateSecret", "PutTargets")
        self.assertEqual(result["status"], "manual")
        self.assertEqual([m["event_name"] for m in result["manual"]], ["CreateSecret"])
        self.assertEqual({n["event_name"] for n in result["not_new"]}, {"PutTargets", "CreateLogGroup"})
        self.assertTrue(any("이미 코드로 관리 중" in n["reason"] for n in result["not_new"]))

    def test_without_llm_everything_is_manual(self):
        with mock.patch.object(llm, "enabled", return_value=False):
            result = self.run_codify("CreateLogGroup")
        self.assertEqual(result["status"], "manual")
        self.assertIn("Claude를 쓸 수 없어", result["manual"][0]["reason"])

    def test_truncated_event_is_looked_up(self):
        self.answers = [self.answer([answer_item("CreateLogGroup", "aws_cloudwatch_log_group",
                                                 "/aws/lambda/console-to-code-collector")])]
        stub = {k: REAL["CreateLogGroup"][k] for k in ("eventID", "eventSource", "eventName", "awsRegion")}
        change = dict(EXAMPLE, resources=[], events=[dict(stub, truncated=True)])
        result = {"change_id": change["change_id"], "status": "failed", "resources": [],
                  "notes": [], "problems": [], "warnings": [], "attempts": 0}
        with mock.patch.object(codify, "lookup_event", return_value=REAL["CreateLogGroup"]) as lookup:
            codify.codify(change, self.repo, result)
        lookup.assert_called_once_with(stub["eventID"], "ap-northeast-2")
        self.assertEqual(result["status"], "ok")
        self.assertNotIn("userIdentity", self.calls[0][0])  # 다시 찾은 원본도 다듬어서 보낸다


class PublishEventsTextTest(unittest.TestCase):
    MANUAL = [{"event_id": "e1", "event_name": "CreateRoute", "reason": "import 실패: Error: Cannot import"}]

    def test_inferred_and_manual_in_pr_body(self):
        result = dict(PublishTextTest.RESULT, resources=[
            {"address": "aws_security_group.web_alb", "import_id": "sg-1"},
            {"address": "aws_cloudwatch_log_group.web", "import_id": "web", "inferred": True,
             "event_name": "CreateLogGroup"}], manual=self.MANUAL,
            not_new=[{"event_id": "e2", "event_name": "PutTargets", "reason": "기존 규칙 변경"}])
        body = publish.pr_body(EXAMPLE, result)
        self.assertIn("| `aws_cloudwatch_log_group.web` | `web` | Claude 추론 (`CreateLogGroup`) |", body)
        self.assertIn("| `aws_security_group.web_alb` | `sg-1` | 이벤트 매핑 |", body)
        self.assertIn("### 직접 옮겨야 하는 변경", body)
        self.assertIn("- `CreateRoute` (`e1`): import 실패", body)
        self.assertIn("새 리소스가 아니라서 건너뛴 이벤트", body)
        self.assertEqual(publish.summary(EXAMPLE, result), "보안 그룹 1개, aws_cloudwatch_log_group 1개")
        self.assertIn("직접 옮겨야 하는 변경", publish.message(EXAMPLE, result, "https://example.com/pr/1"))

    def test_manual_message(self):
        text = publish.message(EXAMPLE, {"status": "manual", "manual": self.MANUAL}, None)
        self.assertIn("직접 옮겨 주셔야", text)
        self.assertIn("• `CreateRoute`: import 실패", text)
        self.assertEqual(publish.summary(dict(EXAMPLE, resources=[]), {}), "콘솔 변경 1건")


if __name__ == "__main__":
    unittest.main()
