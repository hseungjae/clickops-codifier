"""EventBridge가 넘겨 준 CloudTrail 이벤트를 받아 DynamoDB의 '묶음'에 쌓는다.

묶음 키 = 계정#범위(리전 또는 global)#사람. 같은 사람이 1분 동안 조용해지면
flusher가 묶음 하나를 변경 이벤트 하나로 만들어 B에 보낸다.

- HANDLERS에 있는 이벤트는 리소스로 바꿔 `resources`에 쌓는다.
- 나머지 생성 이벤트는 다듬은 원본을 `events`에 쌓는다 (WATCH_UNKNOWN_EVENTS가 꺼져 있으면 버린다).
  자기 이름이 없는 이벤트(CreateRoute 등)는 pending으로 두고, flusher가 부모를 보고 남길지 정한다.
"""
from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import time
from typing import List, Optional, Tuple

from identity import principal_name
from mapping import (Resource, extract, handled, is_create_event, matches_prefix, name_candidates,
                     scope_of, stored_event, stub_event)

log = logging.getLogger()
log.setLevel(logging.INFO)

TTL_SECONDS = 7 * 24 * 3600
MAX_EVENTS_PER_GROUP = 50  # 넘으면 eventID만 남긴다 (DynamoDB 항목 400KB 한도)
_table = None


def _get_table():
    global _table
    if _table is None:
        import boto3  # type: ignore  # Lambda 런타임에 기본 포함
        _table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return _table


def _csv_env(name: str) -> list:
    return [x.strip() for x in os.environ.get(name, "").split(",") if x.strip()]


def _flag_env(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    return default if value is None else value.strip().lower() in ("1", "true", "yes", "on")


def is_console_change(detail: dict) -> bool:
    # EventBridge 규칙에서도 거르지만, 규칙이 바뀌어도 안전하게 한 번 더 본다.
    if str(detail.get("sessionCredentialFromConsole", "")).lower() != "true":
        return False
    if detail.get("readOnly") is True or detail.get("errorCode"):
        return False
    arn = (detail.get("userIdentity") or {}).get("arn", "")
    return not any(fnmatch.fnmatch(arn, p) for p in _csv_env("EXCLUDED_PRINCIPALS"))


_SG_ID = re.compile(r"sg-[0-9a-f]+")
_sg_names: dict = {}
_ec2 = None


def _get_ec2():
    global _ec2
    if _ec2 is None:
        import boto3  # type: ignore
        _ec2 = boto3.client("ec2")
    return _ec2


def _security_group_name(group_id: str) -> Optional[str]:
    """규칙은 이름이 없어서 대상 보안 그룹 이름을 EC2에서 찾는다. 그룹이 없으면 None.

    조회가 실패하면(권한·한도·방금 만든 그룹이 아직 안 보임) 예외를 그대로 올린다. 여기서 None을 돌려주면
    prefix에 안 맞는 규칙으로 보고 조용히 버리게 된다. 실패하면 Lambda가 다시 시도하고, 그래도 안 되면 실패 큐로 간다.
    """
    if group_id not in _sg_names:
        try:
            groups = _get_ec2().describe_security_groups(GroupIds=[group_id])["SecurityGroups"]
        except Exception:
            log.warning("보안 그룹 이름 조회 실패: %s", group_id)
            raise
        _sg_names[group_id] = groups[0].get("GroupName") if groups else None
    return _sg_names[group_id]


def resource_name(r: Resource) -> Optional[str]:
    """prefix를 비교할 이름. 이름이 없는 딸린 리소스는 부모(버킷·역할·보안 그룹) 이름을 쓴다."""
    t = r.tf_type
    if t in ("aws_security_group", "aws_s3_bucket", "aws_iam_role", "aws_iam_policy"):
        return r.name_hint or r.import_id
    if t.startswith("aws_s3_bucket_"):
        return r.import_id  # 버킷 이름
    if t == "aws_iam_role_policy_attachment":
        return r.import_id.split("/", 1)[0]  # 역할 이름/정책 ARN
    if t == "aws_iam_role_policy":
        return r.import_id.split(":", 1)[0]  # 역할 이름:정책 이름
    if t.startswith("aws_vpc_security_group_"):
        m = _SG_ID.search(r.name_hint)
        return _security_group_name(m.group(0)) if m else None
    return r.name_hint or None


def watched(resources: List[Resource]) -> Tuple[List[Resource], List[Resource]]:
    """WATCH_NAME_PREFIXES가 있으면 이름이 그 prefix로 시작하는 리소스만 남긴다. (남김, 버림)"""
    prefixes = _csv_env("WATCH_NAME_PREFIXES")
    if not prefixes:
        return resources, []
    keep, drop = [], []
    for r in resources:
        name = resource_name(r) or ""
        (keep if any(name.startswith(p) for p in prefixes) else drop).append(r)
    return keep, drop


def group_key(account: str, scope: str, user_identity: dict) -> str:
    return f"{account}#{scope}#{principal_name(user_identity)}"


def handler(event, context):
    detail = event.get("detail") or {}
    if not is_console_change(detail):
        return {"skipped": "not-console-change"}

    scope = scope_of(detail)
    allowed = _csv_env("ALLOWED_SCOPES")
    if allowed and scope not in allowed:
        return {"skipped": f"scope {scope} not allowed"}

    if not handled(detail):
        return _handle_unknown(detail, scope, event.get("account", ""))

    resources = extract(detail)
    if not resources:
        log.info(json.dumps({"unsupported": True, "eventSource": detail.get("eventSource"),
                             "eventName": detail.get("eventName"), "scope": scope}))
        return {"skipped": "unsupported"}

    resources, dropped = watched(resources)
    if dropped:
        # prefix 밖의 리소스. 무엇을 거르고 있는지 Logs Insights로 볼 수 있게 남긴다.
        log.info(json.dumps({"filtered": True, "eventName": detail.get("eventName"), "scope": scope,
                             "resources": [r.to_dict() for r in dropped]}))
    if not resources:
        return {"skipped": "prefix"}

    _store(detail, scope, resources=resources, fallback_account=event.get("account", ""))
    log.info(json.dumps({"queued": [r.to_dict() for r in resources], "scope": scope}))
    return {"queued": len(resources)}


def _handle_unknown(detail: dict, scope: str, fallback_account: str) -> dict:
    """HANDLERS에 없는 이벤트. 생성 이벤트면 다듬은 원본을 묶음에 넣는다."""
    meta = {"eventSource": detail.get("eventSource"), "eventName": detail.get("eventName"), "scope": scope}
    if not _flag_env("WATCH_UNKNOWN_EVENTS", True) or not is_create_event(detail, _csv_env("IGNORED_EVENTS")):
        # Logs Insights로 모아 보면 무엇을 버리고 있는지 보인다.
        log.info(json.dumps({"unsupported": True, **meta}))
        return {"skipped": "unsupported"}

    prefixes = _csv_env("WATCH_NAME_PREFIXES")
    names = name_candidates(detail)
    pending = False
    if prefixes and not matches_prefix(names, prefixes):
        if names:
            log.info(json.dumps({"filtered": True, **meta, "names": names}))
            return {"skipped": "prefix"}
        pending = True  # 자기 이름이 없다. flusher가 가리키는 대상을 보고 정한다.

    _store(detail, scope, event_entry={"pending": pending, "event": stored_event(detail)},
           stub_entry={"pending": pending, "event": stub_event(detail)}, fallback_account=fallback_account)
    log.info(json.dumps({"queued_event": True, **meta, "names": names, "pending": pending}))
    return {"queued_event": detail.get("eventName"), "pending": pending}


def _is_condition_failure(error: Exception) -> bool:
    return (getattr(error, "response", None) or {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def _store(detail: dict, scope: str, resources: Optional[List[Resource]] = None,
           event_entry: Optional[dict] = None, stub_entry: Optional[dict] = None,
           fallback_account: str = "") -> None:
    user_identity = detail.get("userIdentity") or {}
    account = detail.get("recipientAccountId") or user_identity.get("accountId") or fallback_account
    now = int(time.time())
    names = {
        "#ls": "last_seen", "#fs": "first_seen", "#acct": "account_id", "#scope": "scope_name",
        "#ui": "user_identity", "#exp": "expires_at", "#eids": "event_ids",
    }
    values = {
        ":now": now,
        ":acct": account,
        ":scope": scope,
        ":ui": json.dumps(user_identity, sort_keys=True),
        ":exp": now + TTL_SECONDS,
        ":eids": {detail.get("eventID") or f"unknown-{now}"},
    }
    adds = ["#eids :eids"]
    if resources:
        # 문자열 집합(SS)이라 같은 리소스가 여러 번 와도 한 번만 남는다.
        names["#res"] = "resources"
        values[":res"] = {json.dumps(r.to_dict(), sort_keys=True) for r in resources}
        adds.append("#res :res")
    if event_entry:
        names["#ev"] = "events"
        values[":ev"] = {json.dumps(event_entry, sort_keys=True, ensure_ascii=False)}
        adds.append("#ev :ev")
    key = {"group_key": group_key(account, scope, user_identity)}
    expression = ("SET #ls = :now, #fs = if_not_exists(#fs, :now), #acct = :acct, #scope = :scope, "
                  "#ui = if_not_exists(#ui, :ui), #exp = :exp ADD " + ", ".join(adds))
    table = _get_table()
    if not event_entry:
        table.update_item(Key=key, UpdateExpression=expression, ExpressionAttributeNames=names,
                          ExpressionAttributeValues=values)
        return
    try:
        table.update_item(Key=key, UpdateExpression=expression, ExpressionAttributeNames=names,
                          ExpressionAttributeValues={**values, ":max": MAX_EVENTS_PER_GROUP},
                          ConditionExpression="attribute_not_exists(#ev) OR size(#ev) < :max")
    except Exception as e:
        if not _is_condition_failure(e) or not stub_entry:
            raise
        # 묶음에 이벤트가 너무 많다. 이 이벤트는 ID만 남기고 B가 Event history에서 찾는다.
        values[":ev"] = {json.dumps(stub_entry, sort_keys=True, ensure_ascii=False)}
        table.update_item(Key=key, UpdateExpression=expression, ExpressionAttributeNames=names,
                          ExpressionAttributeValues=values)
