"""모듈 모드(기존 루트에 모듈로 넣기) 테스트. terraform·AWS·Claude API 없이 돈다:
    python3 -m unittest discover -s tests

인프라 레포는 test-tf-code와 같은 모양(루트 main.tf + vpc/ s3/ 모듈 폴더, 레지스트리 VPC 모듈)으로 만든다.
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
from typing import Dict, List
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src" / "generator"))

import cleanup as llm  # noqa: E402
import codify  # noqa: E402
import config  # noqa: E402
import hclutil  # noqa: E402
import placement  # noqa: E402
import publish  # noqa: E402
import verify  # noqa: E402

# 이벤트 추론은 test_generator.py에서 본다. 여기서는 HANDLERS 리소스만 다룬다.
EXAMPLE_CHANGE = dict(json.loads((HERE.parent / "contract" / "example-change.json").read_text()), events=[])
STATE_KEY = "test-tf-code/terraform.tfstate"
VPC_ID = "vpc-0abc1234def567890"
VPC_ADDRESS = "module.vpc.module.vpc.aws_vpc.this[0]"

CONFIG = {
    "roots": [{"path": ".", "state_key": STATE_KEY, "scopes": ["ap-northeast-2", "global"], "prefix_var": "prefix"}],
}

# test-tf-code와 같은 모양. 파일 끝 줄바꿈이 없는 것도 그대로 둔다.
INFRA = {
    "main.tf": 'module "vpc" {\n  source = "./vpc"\n  prefix = var.prefix\n  region = var.region\n}\n\n'
               'module "s3" {\n  source = "./s3"\n  prefix = var.prefix\n}',
    "var.tf": 'variable "prefix" {\n  default = "clickops"\n}\nvariable "region" {\n  default = "ap-northeast-2"\n}',
    "vpc/vpc.tf": 'module "vpc" {\n  source  = "terraform-aws-modules/vpc/aws"\n  version = "~> 6.9"\n\n'
                  '  name = "${var.prefix}-vpc"\n}\n',
    "vpc/var.tf": 'variable "prefix" {}\nvariable "region" {}',
    "s3/s3.tf": 'resource "aws_s3_bucket" "bucket" {\n  bucket = "${var.prefix}-s3-backend"\n}\n',
    "s3/var.tf": 'variable "prefix" {}',
    # terraform-aws-modules/vpc 6.9.0 outputs.tf에서 가져온 부분
    ".terraform/modules/vpc.vpc/outputs.tf":
        'output "vpc_id" {\n  description = "The ID of the VPC"\n  value       = try(aws_vpc.this[0].id, null)\n}\n\n'
        'output "vpc_arn" {\n  description = "The ARN of the VPC"\n  value       = try(aws_vpc.this[0].arn, null)\n}\n\n'
        'output "public_subnets" {\n  description = "List of IDs of public subnets"\n'
        '  value       = aws_subnet.public[*].id\n}\n',
    ".terraform/modules/modules.json": json.dumps({"Modules": [
        {"Key": "", "Source": "", "Dir": "."},
        {"Key": "s3", "Source": "./s3", "Dir": "s3"},
        {"Key": "vpc", "Source": "./vpc", "Dir": "vpc"},
        {"Key": "vpc.vpc", "Source": "registry.terraform.io/terraform-aws-modules/vpc/aws", "Version": "6.9.0",
         "Dir": ".terraform/modules/vpc.vpc"},
    ]}),
}


def make_infra(root: Path, files: Dict[str, str] = INFRA) -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


def tf_files(root: Path) -> Dict[str, str]:
    return placement.snapshot(root)


class ConfigTest(unittest.TestCase):
    def test_from_dict_and_candidates(self):
        cfg = config.from_dict(CONFIG)
        self.assertEqual([r.path for r in cfg.candidates("123456789012", "ap-northeast-2")], ["."])
        self.assertEqual(cfg.candidates("123456789012", "us-east-1"), [])
        self.assertEqual(cfg.module_dir("aws_vpc_security_group_ingress_rule"), "sg")
        self.assertEqual(cfg.module_dir("aws_s3_bucket_versioning"), "s3")
        self.assertIsNone(cfg.module_dir("aws_instance"))

    def test_account_filter(self):
        cfg = config.from_dict({"roots": [dict(CONFIG["roots"][0], account="111111111111")]})
        self.assertEqual(cfg.candidates("123456789012", "ap-northeast-2"), [])

    def test_invalid(self):
        root = CONFIG["roots"][0]
        for bad in ({"roots": []},
                    {"roots": [dict(root, state_key="test-tf-code/state")]},
                    {"roots": [dict(root, path="../other")]},
                    {"roots": [dict(root, unknown=1)]},
                    {"roots": [root], "module_dirs": {"Bad Name": ["aws_*"]}}):
            with self.assertRaises(config.ConfigError, msg=bad):
                config.from_dict(bad)

    def test_nested_module_dir(self):
        cfg = config.from_dict(dict(CONFIG, module_dirs={"modules/sg": ["aws_security_group"]}))
        self.assertEqual(cfg.module_dir("aws_security_group"), "modules/sg")

    @unittest.skipUnless(sys.version_info >= (3, 11), "TOML 읽기는 Python 3.11+ (워크플로는 3.12)")
    def test_load_toml(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            self.assertIsNone(config.load(repo))
            (repo / config.CONFIG_FILE).write_text(
                '[[roots]]\npath = "."\nstate_key = "a/terraform.tfstate"\nscopes = ["ap-northeast-2"]\n\n'
                '[module_dirs]\nsg = ["aws_security_group"]\n')
            cfg = config.load(repo)
            assert cfg is not None
            self.assertEqual(cfg.module_dirs, {"sg": ["aws_security_group"]})
            (repo / config.CONFIG_FILE).write_text('[[roots]]\npath = "nope"\nstate_key = "a.tfstate"\nscopes = []\n')
            with self.assertRaises(config.ConfigError):
                config.load(repo)

    def test_choose_root(self):
        a = config.Root(path="a", state_key="a/terraform.tfstate", scopes=["ap-northeast-2"])
        b = config.Root(path="b", state_key="b/terraform.tfstate", scopes=["ap-northeast-2"])
        root, _ = config.choose_root([a, b], {"vpc-1": ["b/terraform.tfstate"]}, {"vpc-1"})
        self.assertIs(root, b)
        root, why = config.choose_root([a, b], {"vpc-1": ["a/terraform.tfstate"], "sg-1": ["b/terraform.tfstate"]},
                                       {"vpc-1", "sg-1"})
        self.assertIsNone(root)
        self.assertIn("여러 루트", why)
        root, why = config.choose_root([a], {}, {"vpc-9"})  # 코드로 관리하지 않는 VPC
        self.assertIsNone(root)
        self.assertIn("state에 없음", why)
        root, _ = config.choose_root([a], {"vpc-1": ["other-repo/terraform.tfstate"]}, {"vpc-1"})
        self.assertIsNone(root)
        self.assertIs(config.choose_root([a], {}, set())[0], a)  # 참조 없는 S3 버킷
        self.assertIsNone(config.choose_root([a, b], {}, set())[0])
        self.assertIsNone(config.choose_root([], {}, set())[0])


class HclBlockTest(unittest.TestCase):
    def test_blocks_and_attributes(self):
        found = hclutil.blocks(INFRA["main.tf"] + "\n" + INFRA["var.tf"])
        self.assertEqual([(b.kind, b.labels) for b in found],
                         [("module", ("vpc",)), ("module", ("s3",)), ("variable", ("prefix",)),
                          ("variable", ("region",))])
        self.assertEqual(found[0].attributes(), {"source": '"./vpc"', "prefix": "var.prefix", "region": "var.region"})
        self.assertEqual(hclutil.blocks('variable "x" {}')[0].attributes(), {})

    def test_code_parts_ignores_strings_and_comments(self):
        hcl = ('resource "aws_x" "y" {\n'
               '  name = "${var.prefix}-a" # var.comment\n'
               '  description = "mentions var.fake and file(x) $${var.escaped}"\n'
               '  policy = <<EOT\n{"a": "${var.in_heredoc}"}\nEOT\n'
               '}\n')
        self.assertEqual(hclutil.variable_refs(hcl), {"prefix", "in_heredoc"})
        self.assertNotIn("file(", hclutil.code_parts(hcl))

    def test_rename_resources(self):
        hcl = 'resource "aws_security_group" "web" {\n}\nresource "aws_s3_bucket" "web" {\n}\n'
        renamed = hclutil.rename_resources(hcl, {"aws_security_group.web": "web_2"})
        self.assertIn('resource "aws_security_group" "web_2"', renamed)
        self.assertIn('resource "aws_s3_bucket" "web"', renamed)


class PlacementTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        make_infra(self.root)

    def test_new_folder(self):
        place = placement.place(self.root, "sg")
        self.assertEqual((place.module_name, place.new_module, place.call_file), ("sg", True, "main.tf"))

    def test_existing_folder(self):
        place = placement.place(self.root, "s3")
        self.assertFalse(place.new_module)
        self.assertEqual(place.existing_vars, {"prefix"})
        self.assertEqual(place.passed["prefix"], "var.prefix")
        self.assertEqual(place.taken, {"aws_s3_bucket.bucket"})

    def test_for_each_and_orphan_folders_fall_back(self):
        (self.root / "main.tf").write_text(
            INFRA["main.tf"] + '\n\nmodule "s3_more" {\n  source   = "./s3"\n  for_each = toset(["a"])\n}\n')
        with self.assertRaisesRegex(placement.PlacementError, "여러 번"):
            placement.place(self.root, "s3")
        (self.root / "main.tf").write_text(INFRA["main.tf"].replace('source = "./s3"\n',
                                                                    'source = "./s3"\n  count = 1\n'))
        with self.assertRaisesRegex(placement.PlacementError, "count"):
            placement.place(self.root, "s3")
        make_infra(self.root, {"iam/role.tf": 'resource "aws_iam_role" "r" {}\n'})
        with self.assertRaisesRegex(placement.PlacementError, "호출하지 않음"):
            placement.place(self.root, "iam")

    def resolve(self, address, attr="id", folder="sg"):
        place = placement.place(self.root, folder)
        return placement.resolve(self.root, place, "x", address, attr, placement.module_dirs(self.root))

    def test_resolve_through_registry_module(self):
        ref = self.resolve(VPC_ADDRESS)
        self.assertEqual((ref.expression, ref.var), ("module.vpc.vpc_id", "vpc_id"))
        self.assertEqual([(o.directory, o.name, o.value) for o in ref.new_outputs],
                         [("vpc", "vpc_id", "module.vpc.vpc_id")])

    def test_resolve_list_output_and_arn(self):
        ref = self.resolve("module.vpc.module.vpc.aws_subnet.public[1]")
        self.assertEqual((ref.expression, ref.var), ("module.vpc.public_subnets[1]", None))
        self.assertEqual(self.resolve(VPC_ADDRESS, "arn").expression, "module.vpc.vpc_arn")

    def test_resolve_uses_existing_output(self):
        make_infra(self.root, {"vpc/outputs.tf": 'output "id" {\n  value = module.vpc.vpc_id\n}\n'})
        ref = self.resolve(VPC_ADDRESS)
        self.assertEqual((ref.expression, ref.new_outputs), ("module.vpc.id", []))

    def test_resolve_failures_stay_literal(self):
        self.assertIsNone(self.resolve("module.vpc.module.vpc.aws_internet_gateway.this[0]").expression)
        self.assertIsNone(self.resolve('module.envs["a"].aws_vpc.this').expression)

    def test_resolve_in_same_and_root(self):
        ref = self.resolve("module.s3.aws_s3_bucket.bucket", "arn", folder="s3")
        self.assertEqual((ref.inner, ref.replacement), ("aws_s3_bucket.bucket.arn", "aws_s3_bucket.bucket.arn"))
        self.assertEqual(self.resolve("aws_vpc.main").expression, "aws_vpc.main.id")

    def test_name_variables(self):
        place = placement.place(self.root, "s3")
        refs = [placement.Reference("vpc-1", VPC_ADDRESS, "module.vpc.vpc_id", var="vpc_id"),
                placement.Reference("subnet-1", "module.vpc.module.vpc.aws_subnet.public[0]",
                                    "module.vpc.public_subnets[0]"),
                placement.Reference("subnet-2", "module.vpc.module.vpc.aws_subnet.public[1]",
                                    "module.vpc.public_subnets[1]"),
                placement.Reference("x", "aws_x.prefix", "var.prefix")]
        placement.name_variables(refs, place, {"prefix"})
        self.assertEqual([r.var for r in refs], ["vpc_id", "subnet_id", "subnet_id_2", "prefix"])

    def test_root_variable_value(self):
        self.assertEqual(placement.root_variable_value(self.root, "prefix", []), "clickops")
        make_infra(self.root, {"prod.tfvars": 'prefix = "prod" # 운영\n'})
        self.assertEqual(placement.root_variable_value(self.root, "prefix", ["prod.tfvars"]), "prod")
        self.assertIsNone(placement.root_variable_value(self.root, "region_x", []))

    def test_write_new_module_and_restore(self):
        before = tf_files(self.root)
        place = placement.place(self.root, "sg")
        changed = placement.write_files(
            place, "sg/web.tf", 'resource "aws_security_group" "web" {\n  vpc_id = var.vpc_id\n}',
            {"prefix": "var.prefix", "vpc_id": "module.vpc.vpc_id"},
            [placement.NewOutput("vpc", "vpc_id", "module.vpc.vpc_id")],
            [("module.sg.aws_security_group.web", "sg-1")], "imports_chg-1.tf", "# header\n\n")
        self.assertEqual(changed, ["sg/web.tf", "sg/var.tf", "vpc/outputs.tf", "main.tf", "imports_chg-1.tf"])
        after = tf_files(self.root)
        self.assertEqual(after["sg/var.tf"], 'variable "prefix" {}\nvariable "vpc_id" {}\n')
        self.assertEqual(after["vpc/outputs.tf"], 'output "vpc_id" {\n  value = module.vpc.vpc_id\n}\n')
        self.assertTrue(after["main.tf"].endswith(
            '}\n\nmodule "sg" {\n  source = "./sg"\n  prefix = var.prefix\n  vpc_id = module.vpc.vpc_id\n}\n'))
        self.assertIn("to = module.sg.aws_security_group.web", after["imports_chg-1.tf"])
        self.assertEqual(verify.check_file_changes(before, after, set(changed)), [])

        placement.restore(self.root, before)
        self.assertEqual(tf_files(self.root), before)
        self.assertFalse((self.root / "sg").exists())

    def test_write_into_existing_module(self):
        before = tf_files(self.root)
        place = placement.place(self.root, "s3")
        changed = placement.write_files(place, "s3/logs.tf", 'resource "aws_s3_bucket" "logs" {}',
                                        {"kms_key_arn": "module.kms.key_arn"}, [], [], "imports_chg-1.tf", "")
        after = tf_files(self.root)
        self.assertEqual(after["s3/var.tf"], 'variable "prefix" {}\nvariable "kms_key_arn" {}\n')
        self.assertIn('module "s3" {\n  source = "./s3"\n  prefix = var.prefix\n\n'
                      '  kms_key_arn = module.kms.key_arn\n}', after["main.tf"])
        self.assertEqual(verify.check_file_changes(before, after, set(changed)), [])


class VerifyModuleTest(unittest.TestCase):
    GOOD = ('resource "aws_security_group" "web" {\n  name   = "${var.prefix}-web"\n'
            '  description = "copy of data.x and var.secret"\n  vpc_id = var.vpc_id\n}\n')

    def test_lint_module_file(self):
        expected = {"aws_security_group.web"}
        self.assertEqual(verify.lint_module_file(self.GOOD, expected, {"prefix", "vpc_id"}), [])
        bad = self.GOOD + ('data "aws_vpc" "x" {}\nresource "aws_s3_bucket" "b" {\n'
                           '  bucket = file("/etc/passwd")\n  tags = { a = module.vpc.vpc_id, b = data.aws_vpc.x.id }\n'
                           '  lifecycle {\n    ignore_changes = all\n  }\n}\n')
        joined = "\n".join(verify.lint_module_file(bad, expected, {"prefix"}))
        for needle in ("`data` 블록", "aws_s3_bucket.b: 가져오기 대상이 아닌", "lifecycle", "var.vpc_id",
                       "`module.` 참조", "`data.` 참조", "`file()`"):
            self.assertIn(needle, joined)

    def test_check_file_changes(self):
        before = {"main.tf": "a\nb\n", "var.tf": "x\n"}
        self.assertEqual(verify.check_file_changes(before, {"main.tf": "a\nnew\nb\n", "var.tf": "x\n"}, {"main.tf"}), [])
        problems = verify.check_file_changes(
            before, {"main.tf": "a\nB\n", "other.tf": "y\n"}, {"main.tf"})
        self.assertEqual(len(problems), 3)  # main.tf 줄 수정, other.tf 허용 밖, var.tf 삭제

    def test_baseline_comparison(self):
        drift = {"address": "module.s3.aws_s3_bucket.bucket", "change": {"actions": ["update"]}}
        baseline = {"resource_changes": [drift]}
        imported = {"address": "module.sg.aws_security_group.web",
                    "change": {"actions": ["no-op"], "importing": {"id": "sg-1"}}}
        problems, found = verify.check_plan_against_baseline(
            {"resource_changes": [drift, imported]}, {"module.sg.aws_security_group.web"}, baseline)
        self.assertEqual((problems, found), ([], ["module.s3.aws_s3_bucket.bucket: update"]))
        new_change = {"address": "module.vpc.module.vpc.aws_vpc.this[0]", "change": {"actions": ["update"]}}
        problems, _ = verify.check_plan_against_baseline(
            {"resource_changes": [drift, imported, new_change]}, {"module.sg.aws_security_group.web"}, baseline)
        self.assertEqual(len(problems), 1)
        self.assertIn("aws_vpc.this[0]", problems[0])


# --- codify 모듈 모드 흐름 ------------------------------------------------------

SG_ARN = "arn:aws:ec2:ap-northeast-2:123456789012:security-group/sg-0a12b34c56d78e90f"


def raw_block(address: str) -> str:
    tf_type, name = address.rsplit(".", 2)[-2:]
    if tf_type == "aws_security_group":
        # 실제 초안처럼 계산 속성(arn)이 섞여 있다. 자기 ARN을 다른 리소스 참조로 보면 안 된다.
        return (f'resource "{tf_type}" "{name}" {{\n  arn = "{SG_ARN}"\n  name = "web-alb"\n  ingress = []\n'
                f'  vpc_id = "{VPC_ID}"\n}}\n')
    return f'resource "{tf_type}" "{name}" {{\n  security_group_id = "sg-0a12b34c56d78e90f"\n}}\n'


DRIFT = {"address": "module.s3.aws_s3_bucket.bucket", "change": {"actions": ["update"]}}


def fake_terraform(args, cwd):
    """init·fmt는 성공, plan은 import 블록을 읽어 '전부 import, 변경 없음'으로 답한다.

    기존 루트(main.tf에 module "s3"가 있는 곳)에는 원래 드리프트가 하나 있다.
    """
    cwd = Path(cwd)
    done = lambda out="": subprocess.CompletedProcess(args, 0, out, "")  # noqa: E731
    text = "".join(p.read_text() for p in cwd.rglob("*.tf") if ".terraform" not in p.parts)
    imports = re.findall(r'to = (\S+)\n\s*id = "([^"]+)"', text)
    if args[0] == "plan":
        target = next((a.split("=", 1)[1] for a in args if a.startswith("-generate-config-out=")), None)
        if target:
            (cwd / target).write_text("\n".join(raw_block(a) for a, _ in imports))
        (cwd / "tfplan").write_text("binary plan")
        return done()
    if args[0] == "show" and "-json" in args:
        changes: List[dict] = [
            {"address": a, "change": {"actions": ["no-op"], "importing": {"id": i}, "after": {"id": i}}}
            for a, i in imports]
        if 'module "s3"' in text:
            changes.append(DRIFT)
        return done(json.dumps({"resource_changes": changes}))
    return done("plan text")


MODULE_HCL = '''\
resource "aws_security_group" "web_alb" {
  name   = "web-alb"
  vpc_id = var.vpc_id

  tags = {
    Name = "${var.prefix}-web-alb"
  }
}

resource "aws_vpc_security_group_ingress_rule" "sg_0a12b34c56d78e90f_tcp_443" {
  security_group_id = aws_security_group.web_alb.id
}
'''

IMPORTED_HCL = '''\
resource "aws_security_group" "web_alb" {
  name   = "web-alb"
  vpc_id = "vpc-0abc1234def567890"
}

resource "aws_vpc_security_group_ingress_rule" "sg_0a12b34c56d78e90f_tcp_443" {
  security_group_id = aws_security_group.web_alb.id
}
'''


class CodifyModuleFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        make_infra(self.repo)
        self.located = {VPC_ID: [(STATE_KEY, VPC_ADDRESS, "id")]}
        self.located_queries: List[set] = []
        self.contexts: List[str] = []

        def fake_locate(ids):
            self.located_queries.append(set(ids))
            return {k: v for k, v in self.located.items() if k in ids}

        for p in [
            mock.patch.object(codify, "terraform", side_effect=fake_terraform),
            mock.patch.dict(os.environ, {"STATE_BUCKET": "test-state"}),
            mock.patch.object(config, "load", side_effect=lambda repo: config.from_dict(CONFIG)),
            mock.patch.object(codify, "locate_ids", side_effect=fake_locate),
            mock.patch.object(codify, "lookup_references", return_value=({}, {})),
            mock.patch.object(llm, "enabled", return_value=True),
        ]:
            p.start()
            self.addCleanup(p.stop)

    def run_codify(self, module_hcl=MODULE_HCL):
        def fake_cleanup(context, previous=None, problems=None, mode="imported"):
            self.contexts.append(context)
            return {"hcl": module_hcl if mode == "module" else IMPORTED_HCL, "notes": [f"{mode} 정리"]}

        result = {"change_id": EXAMPLE_CHANGE["change_id"], "status": "failed", "resources": [],
                  "notes": [], "problems": [], "warnings": [], "attempts": 0}
        with mock.patch.object(llm, "cleanup", side_effect=fake_cleanup):
            codify.codify(EXAMPLE_CHANGE, self.repo, result)
        return result

    def test_module_mode(self):
        result = self.run_codify()
        self.assertEqual((result["mode"], result["status"], result["source"], result["attempts"]),
                         ("module", "ok", "llm", 1), result.get("fallback_details"))
        stem = EXAMPLE_CHANGE["change_id"]
        self.assertEqual(result["changed_files"],
                         ["sg/web_alb.tf", "sg/var.tf", "vpc/outputs.tf", "main.tf", f"imports_{stem}.tf"])
        self.assertEqual(result["references"],
                         [{"literal": VPC_ID, "expression": "module.vpc.vpc_id", "variable": "vpc_id"}])
        self.assertEqual(result["drift"], ["module.s3.aws_s3_bucket.bucket: update"])
        self.assertEqual(result["plan_summary"], {"import": 2, "add": 0, "change": 1, "destroy": 0})

        files = tf_files(self.repo)
        self.assertTrue(files["main.tf"].endswith(
            'module "sg" {\n  source = "./sg"\n  prefix = var.prefix\n  vpc_id = module.vpc.vpc_id\n}\n'))
        self.assertEqual(files["sg/var.tf"], 'variable "prefix" {}\nvariable "vpc_id" {}\n')
        self.assertIn("output \"vpc_id\"", files["vpc/outputs.tf"])
        self.assertIn("to = module.sg.aws_vpc_security_group_ingress_rule.sg_0a12b34c56d78e90f_tcp_443",
                      files[f"imports_{stem}.tf"])
        self.assertTrue(files["sg/web_alb.tf"].startswith(f"# console-to-code {stem}"))
        self.assertFalse((self.repo / "tfplan").exists())
        self.assertFalse((self.repo / "imported").exists())

        context = self.contexts[0]
        self.assertIn(f'"{VPC_ID}" -> var.vpc_id', context)
        self.assertIn('"sg-0a12b34c56d78e90f" -> aws_security_group.web_alb.id', context)
        self.assertIn(f'"{SG_ARN}" -> aws_security_group.web_alb.arn', context)
        self.assertNotIn(SG_ARN, self.located_queries[0])
        self.assertIn('var.prefix = "clickops"', context)
        self.assertIn("## Repository sample: s3/s3.tf", context)

    def assert_untouched(self):
        files = tf_files(self.repo)
        for rel in ("main.tf", "var.tf", "vpc/var.tf", "s3/var.tf"):
            self.assertEqual(files[rel], INFRA[rel])
        self.assertNotIn("vpc/outputs.tf", files)
        self.assertFalse((self.repo / "sg").exists())

    def test_unmanaged_vpc_falls_back(self):
        self.located = {}
        result = self.run_codify()
        self.assertEqual((result["mode"], result["status"]), ("imported", "ok"))
        self.assertIn("state에 없음", result["fallback_reason"])
        self.assert_untouched()
        self.assertTrue((self.repo / "imported" / "123456789012" / "ap-northeast-2").is_dir())

    def test_failed_module_attempts_restore_and_fall_back(self):
        result = self.run_codify(MODULE_HCL + 'data "aws_vpc" "x" {}\n')
        self.assertEqual((result["mode"], result["status"]), ("imported", "ok"))
        self.assertEqual(result["fallback_reason"], "모듈 모드로 검증을 통과하지 못함")
        self.assertTrue(any("`data` 블록" in d for d in result["fallback_details"]))
        self.assert_untouched()

    def test_placement_failure_falls_back(self):
        make_infra(self.repo, {"main.tf": INFRA["main.tf"] + '\n\nmodule "sg" {\n  source   = "./sg"\n'
                               '  for_each = toset(["a"])\n}\n', "sg/var.tf": 'variable "x" {}\n'})
        result = self.run_codify()
        self.assertEqual(result["mode"], "imported")
        self.assertIn("for_each", result["fallback_reason"])

    def test_bad_config_warns_and_uses_imported(self):
        with mock.patch.object(config, "load", side_effect=config.ConfigError("형식 오류")):
            result = self.run_codify()
        self.assertEqual(result["mode"], "imported")
        self.assertTrue(any("형식 오류" in w for w in result["warnings"]))


class PublishModuleTextTest(unittest.TestCase):
    def test_pr_body_module_mode(self):
        result = {"status": "ok", "mode": "module", "root": ".", "module": "sg",
                  "resources": [{"address": "module.sg.aws_security_group.web_alb", "import_id": "sg-1"}],
                  "changed_files": ["sg/web_alb.tf", "main.tf"],
                  "references": [{"literal": VPC_ID, "expression": "module.vpc.vpc_id", "variable": "vpc_id"}],
                  "drift": ["module.s3.aws_s3_bucket.bucket: update"],
                  "plan_summary": {"import": 1, "add": 0, "change": 1, "destroy": 0},
                  "notes": [], "problems": [], "warnings": []}
        body = publish.pr_body(EXAMPLE_CHANGE, result)
        self.assertIn('기존 루트 `.`의 `module "sg"`', body)
        self.assertIn("- `sg/web_alb.tf`", body)
        self.assertIn(f"| `{VPC_ID}` | `var.vpc_id` ← `module.vpc.vpc_id` |", body)
        self.assertIn("- `module.s3.aws_s3_bucket.bucket: update`", body)
        self.assertIn(json.dumps(EXAMPLE_CHANGE, ensure_ascii=False), body)

    def test_pr_body_fallback(self):
        result = {"status": "ok", "mode": "imported", "root": "imported/123456789012/ap-northeast-2",
                  "fallback_reason": "참조가 여러 루트로 갈림", "fallback_details": [], "resources": [],
                  "plan_summary": {"import": 1, "add": 0, "change": 0, "destroy": 0},
                  "notes": [], "problems": [], "warnings": []}
        body = publish.pr_body(EXAMPLE_CHANGE, result)
        self.assertIn("모듈로 넣지 못해 별도 루트에 만들었습니다: 참조가 여러 루트로 갈림", body)


if __name__ == "__main__":
    unittest.main()
