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
import mapping  # noqa: E402
from identity import principal_name, resolve  # noqa: E402
from mapping import extract, scope_of  # noqa: E402

SCHEMA = json.loads((HERE.parent / "contract" / "change-event.schema.json").read_text())
# test-tf-code와 감지기를 배포할 때 Event history에 남은 실제 이벤트 21개 (계정 ID 등은 바꿔 둠)
REAL = {e["eventName"]: e for e in json.loads((HERE / "fixtures" / "cloudtrail-events.json").read_text())}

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
    event_schema = schema["properties"]["events"]["items"]
    for item in value["events"]:
        test.assertTrue(set(event_schema["required"]) <= set(item) <= set(event_schema["properties"]))
    test.assertTrue(value["resources"] or value["events"], "resources와 events 중 하나는 있어야 함")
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
        self.assertIn("#res :res", restore["UpdateExpression"])
        self.assertNotIn("#ev", restore["UpdateExpression"])  # 이벤트가 없던 묶음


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


# --- HANDLERS 밖의 이벤트 ------------------------------------------------------------

class UnknownEventMappingTest(unittest.TestCase):
    def test_real_events_are_create_events(self):
        self.assertEqual(len(REAL), 21)
        for name, ev in REAL.items():
            self.assertTrue(mapping.is_create_event(ev), name)

    def test_create_event_filter(self):
        log_group = REAL["CreateLogGroup"]
        for name in ("DeleteLogGroup", "UpdateFunctionConfiguration20150331v2", "TagResource", "Creates"):
            self.assertFalse(mapping.is_create_event(dict(log_group, eventName=name)), name)
        self.assertFalse(mapping.is_create_event(dict(log_group, errorCode="AccessDenied")))
        self.assertFalse(mapping.is_create_event(dict(log_group, eventSource="signin.amazonaws.com")))
        self.assertFalse(mapping.is_create_event(log_group, ["logs:CreateLog*"]))
        self.assertFalse(mapping.is_create_event(log_group, ["CreateLogGroup"]))
        self.assertTrue(mapping.is_create_event(log_group, ["ec2:CreateLogGroup"]))

    def test_name_candidates(self):
        names = {n: mapping.name_candidates(ev) for n, ev in REAL.items()}
        self.assertEqual(names["CreateSubnet"], ["clickops-subnet-pub-c"])        # EC2 Name 태그
        self.assertEqual(names["CreateLogGroup"], ["/aws/lambda/console-to-code-collector"])
        self.assertEqual(names["CreateFunction20150331"], ["console-to-code-flusher"])
        self.assertEqual(names["CreateTable"], ["console-to-code-groups"])
        self.assertEqual(names["PutRule"], ["console-to-code-flush"])             # name 인자
        self.assertEqual(names["CreateTrail"], ["console-to-code-trail"])         # s3BucketName은 참조
        for nameless in ("CreateRoute", "AssociateRouteTable", "AttachInternetGateway", "PutTargets",
                         "AddPermission20150331v2", "CreateOpenIDConnectProvider"):
            self.assertEqual(names[nameless], [], nameless)

    def test_name_candidates_other_shapes(self):
        nested = {"eventName": "CreateLaunchTemplate", "requestParameters": {"CreateLaunchTemplateRequest": {
            "LaunchTemplateName": "clickops-lt", "TagSpecification": {"Tag": [{"Key": "Name", "Value": "x"}]}}}}
        self.assertEqual(mapping.name_candidates(nested), ["clickops-lt", "x"])
        kms = {"eventName": "CreateKey", "requestParameters": {"tags": [{"tagKey": "Name", "tagValue": "k"}]}}
        self.assertEqual(mapping.name_candidates(kms), ["k"])
        stage = {"eventName": "CreateStage", "requestParameters": {"stageName": "clickops-dev"}}
        self.assertEqual(mapping.name_candidates(stage), ["clickops-dev"])
        self.assertTrue(mapping.matches_prefix(["alias/clickops-key"], ["clickops-"]))
        self.assertFalse(mapping.matches_prefix(["team-key"], ["clickops-"]))

    def test_refs_and_produced(self):
        self.assertEqual(mapping.refs(REAL["CreateRoute"]),
                         {"rtb-061aa3ff43c03b2df", "igw-06f6932a58795ea80", "0.0.0.0/0"})
        self.assertIn("console-to-code-flush", mapping.refs(REAL["PutTargets"]))
        made = mapping.produced(REAL["CreateRouteTable"])
        self.assertIn("rtb-061aa3ff43c03b2df", made)
        self.assertNotIn("123456789012", made)  # ownerId 같은 계정 ID로는 잇지 않는다
        self.assertNotIn("local", made)
        self.assertNotIn("vpc-0b3ca119b2501c024", made)  # 응답에 다시 나온 부모 VPC ID

    def test_trim_event(self):
        subnet = mapping.trim_event(REAL["CreateSubnet"])
        self.assertEqual(set(subnet), set(mapping.TRIM_KEYS))
        self.assertNotIn("requestId", subnet["responseElements"])
        self.assertNotIn("userIdentity", subnet)
        secret = mapping.trim_event(REAL["CreateSecret"])
        self.assertNotIn("clientRequestToken", secret["requestParameters"])
        long = mapping.trim_event(dict(REAL["CreateLogGroup"], requestParameters={"logGroupName": "x" * 600}))
        self.assertTrue(long["requestParameters"]["logGroupName"].endswith("…(잘림)"))
        self.assertLess(len(long["requestParameters"]["logGroupName"]), 600)
        for ev in REAL.values():
            self.assertLess(len(json.dumps(mapping.stored_event(ev))), 2600)
        huge = dict(REAL["CreateLogGroup"], requestParameters={f"k{i}": "x" * 500 for i in range(40)})
        self.assertTrue(mapping.stored_event(huge)["truncated"])

    def test_global_services(self):
        self.assertEqual(scope_of({"eventSource": "route53.amazonaws.com", "awsRegion": "us-east-1"}), "global")
        self.assertEqual(scope_of({"eventSource": "cloudfront.amazonaws.com", "awsRegion": "us-east-1"}), "global")


class CollectorUnknownTest(unittest.TestCase):
    ENV = {"ALLOWED_SCOPES": "ap-northeast-2,global", "WATCH_NAME_PREFIXES": "clickops-"}

    def run_handler(self, detail, **env):
        table = mock.Mock()
        with mock.patch.object(collector, "_table", table), mock.patch.dict(os.environ, {**self.ENV, **env}):
            out = collector.handler({"detail": detail}, None)
        return out, table

    def test_named_event_matching_prefix_is_queued(self):
        out, table = self.run_handler(REAL["CreateSubnet"])
        self.assertEqual(out, {"queued_event": "CreateSubnet", "pending": False})
        kwargs = table.update_item.call_args.kwargs
        self.assertIn("#ev :ev", kwargs["UpdateExpression"])
        self.assertNotIn("#res", kwargs["UpdateExpression"])  # 빈 집합은 ADD할 수 없다
        self.assertIn("size(#ev) < :max", kwargs["ConditionExpression"])
        stored = [json.loads(e) for e in kwargs["ExpressionAttributeValues"][":ev"]]
        self.assertEqual(stored[0]["event"]["eventName"], "CreateSubnet")
        self.assertFalse(stored[0]["pending"])

    def test_named_event_outside_prefix_is_filtered(self):
        out, table = self.run_handler(REAL["CreateLogGroup"])
        self.assertEqual(out, {"skipped": "prefix"})
        table.update_item.assert_not_called()

    def test_nameless_event_is_pending(self):
        out, table = self.run_handler(REAL["CreateRoute"])
        self.assertEqual(out, {"queued_event": "CreateRoute", "pending": True})

    def test_no_prefix_keeps_everything(self):
        out, _ = self.run_handler(REAL["CreateLogGroup"], WATCH_NAME_PREFIXES="")
        self.assertEqual(out, {"queued_event": "CreateLogGroup", "pending": False})

    def test_switch_off_and_non_create(self):
        out, table = self.run_handler(REAL["CreateSubnet"], WATCH_UNKNOWN_EVENTS="false")
        self.assertEqual(out, {"skipped": "unsupported"})
        out, _ = self.run_handler(dict(REAL["CreateSubnet"], eventName="DeleteSubnet"))
        self.assertEqual(out, {"skipped": "unsupported"})
        out, _ = self.run_handler(REAL["CreateSubnet"], IGNORED_EVENTS="ec2:CreateSubnet")
        self.assertEqual(out, {"skipped": "unsupported"})
        table.update_item.assert_not_called()

    def test_full_group_stores_stub(self):
        class ConditionFailed(Exception):
            response = {"Error": {"Code": "ConditionalCheckFailedException"}}

        table = mock.Mock()
        table.update_item.side_effect = [ConditionFailed(), None]
        with mock.patch.object(collector, "_table", table), mock.patch.dict(os.environ, self.ENV):
            collector.handler({"detail": REAL["CreateSubnet"]}, None)
        stub = json.loads(next(iter(table.update_item.call_args.kwargs["ExpressionAttributeValues"][":ev"])))
        self.assertTrue(stub["event"]["truncated"])
        self.assertNotIn("requestParameters", stub["event"])


def group_with_events(*entries, resources=()):
    item = dict(dynamo_item(), resources={json.dumps(r.to_dict(), sort_keys=True) for r in resources})
    item["events"] = {json.dumps({"pending": p, "event": mapping.trim_event(ev)}, sort_keys=True) for ev, p in entries}
    if not item["resources"]:
        del item["resources"]  # DynamoDB는 빈 집합을 저장하지 않는다
    return item


class FlusherEventsTest(unittest.TestCase):
    def test_pending_event_follows_parent_in_same_group(self):
        item = group_with_events((REAL["CreateRouteTable"], False), (REAL["CreateRoute"], True),
                                 (REAL["AttachInternetGateway"], True))
        kept, dropped = flusher.select_events(item, ["clickops-"], set())
        self.assertEqual([e["eventName"] for e in kept], ["CreateRouteTable", "CreateRoute"])
        self.assertEqual([e["eventName"] for e in dropped], ["AttachInternetGateway"])

    def test_pending_event_follows_parent_in_state(self):
        item = group_with_events((REAL["CreateRoute"], True))
        kept, _ = flusher.select_events(item, ["clickops-"], {"rtb-061aa3ff43c03b2df"})
        self.assertEqual([e["eventName"] for e in kept], ["CreateRoute"])
        kept, dropped = flusher.select_events(item, ["clickops-"], set())
        self.assertEqual((kept, len(dropped)), ([], 1))

    def test_pending_event_pointed_to_by_kept_event(self):
        key = {"eventID": "k", "eventName": "CreateKey", "eventSource": "kms.amazonaws.com",
               "requestParameters": {"description": "x"}, "responseElements": {"keyMetadata": {"keyId": "1234abcd-12ab"}}}
        alias = {"eventID": "a", "eventName": "CreateAlias", "eventSource": "kms.amazonaws.com",
                 "requestParameters": {"aliasName": "alias/clickops-key", "targetKeyId": "1234abcd-12ab"}}
        kept, _ = flusher.select_events(group_with_events((key, True), (alias, False)), ["clickops-"], set())
        self.assertEqual({e["eventName"] for e in kept}, {"CreateKey", "CreateAlias"})

    def test_handlers_resources_count_as_parents(self):
        sg_rule = {"eventID": "r", "eventName": "CreateNetworkAclEntry", "eventSource": "ec2.amazonaws.com",
                   "requestParameters": {"groupRef": "sg-0a12b34c56d78e90f"}}
        item = group_with_events((sg_rule, True), resources=extract(SG_CREATE))
        kept, _ = flusher.select_events(item, ["clickops-"], set())
        self.assertEqual(len(kept), 1)

    def test_fit_events_and_payload_limit(self):
        events = [mapping.trim_event(ev) for ev in REAL.values()]
        fitted = flusher.fit_events(events)
        self.assertEqual(sum(1 for e in fitted if not e.get("truncated")), flusher.MAX_EVENTS)
        self.assertTrue(all(set(e) <= set(SCHEMA["properties"]["events"]["items"]["properties"]) for e in fitted))
        change = flusher.build_change(dynamo_item(), events=[dict(events[0], requestParameters={"x": "y" * 70000})])
        flusher.shrink_payload(change)
        self.assertTrue(change["events"][0]["truncated"])

    def test_events_only_group_is_dispatched_as_v2(self):
        item = group_with_events((REAL["CreateSubnet"], False), (REAL["CreateRoute"], True))
        table = mock.Mock()
        table.delete_item.return_value = {"Attributes": item}
        sent = []
        with mock.patch.object(flusher, "_due_items", return_value=[item]), \
                mock.patch.object(flusher, "_get_table", return_value=table), \
                mock.patch.object(flusher, "dispatch", side_effect=sent.append), \
                mock.patch.object(state_index, "managed_keys", return_value=set()), \
                mock.patch.object(state_index, "prefixed_refs", return_value={"rtb-061aa3ff43c03b2df"}), \
                mock.patch.dict(os.environ, {"WATCH_NAME_PREFIXES": "clickops-"}):
            self.assertEqual(flusher.handler({}, None), {"dispatched": 1})
        change = sent[0]
        assert_matches_schema(self, change, SCHEMA)
        self.assertEqual(change["schema_version"], 2)
        self.assertEqual(change["resources"], [])
        self.assertEqual({e["eventName"] for e in change["events"]}, {"CreateSubnet", "CreateRoute"})
        times = [e["eventTime"] for e in change["events"]]
        self.assertEqual(times, sorted(times))  # 시간 순서

    def test_restore_keeps_events(self):
        item = group_with_events((REAL["CreateSubnet"], False))
        table = mock.Mock()
        with mock.patch.object(flusher, "_get_table", return_value=table):
            flusher._restore(item)
        expression = table.update_item.call_args.kwargs["UpdateExpression"]
        self.assertIn("#ev :ev", expression)
        self.assertNotIn("#res", expression)


class StateNamesTest(unittest.TestCase):
    def test_prefixed_refs(self):
        state = {"resources": [
            {"mode": "managed", "type": "aws_route_table", "name": "public", "module": "module.vpc",
             "instances": [{"attributes": {"id": "rtb-1", "arn": "arn:aws:ec2:x:1:route-table/rtb-1",
                                           "tags": {"Name": "clickops-vpc-public"}}}]},
            {"mode": "managed", "type": "aws_s3_bucket", "name": "logs",
             "instances": [{"attributes": {"id": "team-logs", "bucket": "team-logs"}}]},
            {"mode": "managed", "type": "aws_lambda_function", "name": "fn",
             "instances": [{"attributes": {"id": "clickops-fn", "function_name": "clickops-fn"}}]},
        ]}
        named = state_index.index_names(state)
        refs = state_index.prefixed_refs(["clickops-"], named)
        self.assertEqual(refs, {"rtb-1", "arn:aws:ec2:x:1:route-table/rtb-1", "clickops-vpc-public", "clickops-fn"})


if __name__ == "__main__":
    unittest.main()
