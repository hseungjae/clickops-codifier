"""감지기(A) 테스트. AWS 없이 돈다:  python3 -m unittest discover -s tests"""
from __future__ import annotations

import json
import os
import re
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src" / "detector"))

import collector  # noqa: E402
import flusher  # noqa: E402
import state_index  # noqa: E402
from identity import principal_name, resolve  # noqa: E402
from mapping import extract, scope_of  # noqa: E402

SCHEMA = json.loads((HERE.parent / "contract" / "change-event.schema.json").read_text())

SSO_USER = {
    "type": "AssumedRole",
    "arn": "arn:aws:sts::123456789012:assumed-role/AWSReservedSSO_PowerUser_0123abcd/Dev1@Example.com",
    "accountId": "123456789012",
}


def event(source, name, request=None, response=None, **extra):
    detail = {
        "eventID": f"evt-{name}",
        "eventSource": source,
        "eventName": name,
        "awsRegion": "ap-northeast-2",
        "recipientAccountId": "123456789012",
        "sessionCredentialFromConsole": "true",
        "userIdentity": SSO_USER,
        "requestParameters": request,
        "responseElements": response,
    }
    detail.update(extra)
    return detail


SG_CREATE = event("ec2.amazonaws.com", "CreateSecurityGroup",
                  {"groupName": "web-alb", "groupDescription": "alb"},
                  {"_return": True, "groupId": "sg-0a12b34c56d78e90f"})
SG_INGRESS = event("ec2.amazonaws.com", "AuthorizeSecurityGroupIngress",
                   {"groupId": "sg-0a12b34c56d78e90f"},
                   {"_return": True, "securityGroupRuleSet": {"items": [
                       {"groupId": "sg-0a12b34c56d78e90f", "securityGroupRuleId": "sgr-0123456789abcdef0",
                        "isEgress": False, "ipProtocol": "tcp", "fromPort": 443, "toPort": 443},
                       {"groupId": "sg-0a12b34c56d78e90f", "securityGroupRuleId": "sgr-0fedcba9876543210",
                        "isEgress": False, "ipProtocol": "tcp", "fromPort": 80, "toPort": 80},
                   ]}})
S3_CREATE = event("s3.amazonaws.com", "CreateBucket", {"bucketName": "team-logs-2026"}, None)
S3_VERSIONING = event("s3.amazonaws.com", "PutBucketVersioning", {"bucketName": "team-logs-2026"}, None)
IAM_ROLE = event("iam.amazonaws.com", "CreateRole", {"roleName": "batch-runner"},
                 {"role": {"roleName": "batch-runner", "arn": "arn:aws:iam::123456789012:role/batch-runner"}},
                 awsRegion="us-east-1")
IAM_ATTACH = event("iam.amazonaws.com", "AttachRolePolicy",
                   {"roleName": "batch-runner", "policyArn": "arn:aws:iam::aws:policy/ReadOnlyAccess"}, None,
                   awsRegion="us-east-1")


class MappingTest(unittest.TestCase):
    def test_security_group_and_rules(self):
        self.assertEqual([(r.tf_type, r.import_id, r.name_hint) for r in extract(SG_CREATE)],
                         [("aws_security_group", "sg-0a12b34c56d78e90f", "web-alb")])
        rules = extract(SG_INGRESS)
        self.assertEqual([r.import_id for r in rules], ["sgr-0123456789abcdef0", "sgr-0fedcba9876543210"])
        self.assertTrue(all(r.tf_type == "aws_vpc_security_group_ingress_rule" for r in rules))
        self.assertEqual(rules[0].name_hint, "sg-0a12b34c56d78e90f_tcp_443")

    def test_s3_and_iam(self):
        self.assertEqual(extract(S3_CREATE)[0].arn, "arn:aws:s3:::team-logs-2026")
        self.assertEqual(extract(S3_VERSIONING)[0].tf_type, "aws_s3_bucket_versioning")
        self.assertEqual(extract(IAM_ROLE)[0].import_id, "batch-runner")
        self.assertEqual(extract(IAM_ATTACH)[0].import_id,
                         "batch-runner/arn:aws:iam::aws:policy/ReadOnlyAccess")

    def test_scope(self):
        self.assertEqual(scope_of(SG_CREATE), "ap-northeast-2")
        self.assertEqual(scope_of(IAM_ROLE), "global")

    def test_failed_or_unknown_calls_are_ignored(self):
        self.assertEqual(extract(dict(SG_CREATE, errorCode="UnauthorizedOperation")), [])
        self.assertEqual(extract(event("ec2.amazonaws.com", "RunInstances", {}, {})), [])


class IdentityTest(unittest.TestCase):
    def test_principal_names(self):
        self.assertEqual(principal_name(SSO_USER), "Dev1@Example.com")
        self.assertEqual(principal_name({"type": "IAMUser", "userName": "ops", "arn": "arn:aws:iam::1:user/ops"}),
                         "ops")
        self.assertEqual(principal_name({"type": "Root", "arn": "arn:aws:iam::1:root"}), "root")

    def test_resolve_is_case_insensitive(self):
        actor = resolve(SSO_USER, {"dev1@example.com": {"github": "dev1", "slack": "U01"}})
        self.assertEqual((actor["github"], actor["slack"]), ("dev1", "U01"))
        self.assertIsNone(resolve(SSO_USER, {})["github"])


class CollectorTest(unittest.TestCase):
    def test_console_filter(self):
        self.assertTrue(collector.is_console_change(SG_CREATE))
        no_console = dict(SG_CREATE)
        del no_console["sessionCredentialFromConsole"]
        self.assertFalse(collector.is_console_change(no_console))
        self.assertFalse(collector.is_console_change(dict(SG_CREATE, errorCode="AccessDenied")))
        with mock.patch.dict(os.environ, {"EXCLUDED_PRINCIPALS": "arn:aws:sts::*:assumed-role/AWSReservedSSO_Power*"}):
            self.assertFalse(collector.is_console_change(SG_CREATE))

    def test_handler_writes_group(self):
        table = mock.Mock()
        with mock.patch.object(collector, "_table", table), \
                mock.patch.dict(os.environ, {"ALLOWED_SCOPES": "ap-northeast-2,global"}):
            out = collector.handler({"detail": SG_INGRESS}, None)
        self.assertEqual(out, {"queued": 2})
        kwargs = table.update_item.call_args.kwargs
        self.assertEqual(kwargs["Key"], {"group_key": "123456789012#ap-northeast-2#Dev1@Example.com"})
        resources = [json.loads(r) for r in kwargs["ExpressionAttributeValues"][":res"]]
        self.assertEqual(sorted(r["import_id"] for r in resources),
                         ["sgr-0123456789abcdef0", "sgr-0fedcba9876543210"])

    def test_prefix_filter(self):
        table = mock.Mock()
        env = {"ALLOWED_SCOPES": "ap-northeast-2,global", "WATCH_NAME_PREFIXES": "clickops-"}
        with mock.patch.object(collector, "_table", table), mock.patch.dict(os.environ, env):
            self.assertEqual(collector.handler({"detail": IAM_ROLE}, None), {"skipped": "prefix"})
            with mock.patch.object(collector, "_security_group_name", return_value="clickops-web"):
                self.assertEqual(collector.handler({"detail": SG_INGRESS}, None), {"queued": 2})
            with mock.patch.object(collector, "_security_group_name", return_value="other"):
                self.assertEqual(collector.handler({"detail": SG_INGRESS}, None), {"skipped": "prefix"})

    def test_handler_skips_disallowed_scope(self):
        with mock.patch.dict(os.environ, {"ALLOWED_SCOPES": "ap-northeast-2"}):
            self.assertIn("skipped", collector.handler({"detail": IAM_ROLE}, None))


def dynamo_item():
    """DynamoDB가 돌려주는 모양 그대로: 숫자는 Decimal, 집합은 set."""
    resources = extract(SG_CREATE) + extract(SG_INGRESS)
    return {
        "group_key": "123456789012#ap-northeast-2#Dev1@Example.com",
        "first_seen": Decimal(1796620350),
        "last_seen": Decimal(1796620410),
        "expires_at": Decimal(1797225210),
        "account_id": "123456789012",
        "scope_name": "ap-northeast-2",
        "user_identity": json.dumps(SSO_USER),
        "resources": {json.dumps(r.to_dict(), sort_keys=True) for r in resources},
        "event_ids": {"evt-CreateSecurityGroup", "evt-AuthorizeSecurityGroupIngress"},
    }


def assert_matches_schema(test: unittest.TestCase, value: dict, schema: dict):
    """jsonschema 없이 확인할 수 있는 만큼: 필수 키와 추가 키."""
    test.assertEqual(set(value), set(schema["properties"]))
    test.assertTrue(set(schema["required"]) <= set(value))
    for key in ("actor",):
        test.assertEqual(set(value[key]), set(schema["properties"][key]["properties"]))
    item_schema = schema["properties"]["resources"]["items"]
    for item in value["resources"]:
        test.assertEqual(set(item), set(item_schema["properties"]))
    test.assertRegex(value["change_id"], schema["properties"]["change_id"]["pattern"])
    test.assertRegex(value["account"], schema["properties"]["account"]["pattern"])


class FlusherTest(unittest.TestCase):
    def test_build_change_matches_contract(self):
        change = flusher.build_change(dynamo_item(), {"dev1@example.com": {"github": "dev1", "slack": "U01"}})
        assert_matches_schema(self, change, SCHEMA)
        self.assertEqual(change["detected_at"], "2026-12-07T05:12:30Z")
        self.assertEqual([r["tf_type"] for r in change["resources"]],
                         ["aws_security_group", "aws_vpc_security_group_ingress_rule",
                          "aws_vpc_security_group_ingress_rule"])
        # 같은 묶음이면 change_id가 항상 같아야 재시도해도 브랜치가 겹치지 않는다.
        self.assertEqual(change["change_id"], flusher.build_change(dynamo_item())["change_id"])

    def test_example_contract_file_matches_schema(self):
        example = json.loads((HERE.parent / "contract" / "example-change.json").read_text())
        assert_matches_schema(self, example, SCHEMA)

    def _run_handler(self, managed=frozenset(), dispatch_error=None):
        item = dynamo_item()
        table = mock.Mock()
        table.delete_item.return_value = {"Attributes": item}
        sent = []

        def fake_dispatch(change):
            if dispatch_error:
                raise dispatch_error
            sent.append(change)

        with mock.patch.object(flusher, "_due_items", return_value=[item]), \
                mock.patch.object(flusher, "_get_table", return_value=table), \
                mock.patch.object(flusher, "dispatch", side_effect=fake_dispatch), \
                mock.patch.object(state_index, "managed_keys", return_value=set(managed)):
            out = flusher.handler({}, None)
        return out, sent, table

    def test_handler_dispatches_unmanaged(self):
        out, sent, _ = self._run_handler(managed={("aws_security_group", "sg-0a12b34c56d78e90f")})
        self.assertEqual(out, {"dispatched": 1})
        flags = {r["import_id"]: r["managed"] for r in sent[0]["resources"]}
        self.assertTrue(flags["sg-0a12b34c56d78e90f"])
        self.assertFalse(flags["sgr-0123456789abcdef0"])

    def test_handler_restores_group_when_dispatch_fails(self):
        out, sent, table = self._run_handler(dispatch_error=RuntimeError("github down"))
        self.assertEqual((out, sent), ({"dispatched": 0}, []))
        restore = table.update_item.call_args.kwargs
        self.assertIn("ADD #res :res", restore["UpdateExpression"])


class StateIndexTest(unittest.TestCase):
    def test_index_state(self):
        state = {"resources": [
            {"mode": "managed", "type": "aws_security_group", "name": "web",
             "instances": [{"attributes": {"id": "sg-1", "arn": "arn:aws:ec2:...:security-group/sg-1"}}]},
            {"mode": "managed", "type": "aws_iam_role_policy_attachment", "name": "ro",
             "instances": [{"attributes": {"id": "batch-runner-2026", "role": "batch-runner",
                                           "policy_arn": "arn:aws:iam::aws:policy/ReadOnlyAccess"}}]},
            {"mode": "data", "type": "aws_vpc", "name": "main", "instances": [{"attributes": {"id": "vpc-1"}}]},
        ]}
        keys = state_index.index_state(state)
        self.assertIn(("aws_security_group", "sg-1"), keys)
        self.assertIn(("aws_iam_role_policy_attachment",
                       "batch-runner/arn:aws:iam::aws:policy/ReadOnlyAccess"), keys)
        self.assertFalse(any(k[0] == "aws_vpc" for k in keys))


if __name__ == "__main__":
    unittest.main()
