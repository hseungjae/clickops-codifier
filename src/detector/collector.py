"""EventBridge가 넘겨 준 CloudTrail 이벤트를 받아 DynamoDB의 '묶음'에 쌓는다.

묶음 키 = 계정#범위(리전 또는 global)#사람. 같은 사람이 1분 동안 조용해지면
flusher가 묶음 하나를 변경 이벤트 하나로 만들어 B에 보낸다.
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
from mapping import Resource, extract, scope_of

log = logging.getLogger()
log.setLevel(logging.INFO)

TTL_SECONDS = 7 * 24 * 3600
_table = None


def _get_table():
    global _table
    if _table is None:
        import boto3  # type: ignore  # Lambda 런타임에 기본 포함
        _table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return _table


def _csv_env(name: str) -> list:
    return [x.strip() for x in os.environ.get(name, "").split(",") if x.strip()]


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


def _security_group_name(group_id: str) -> Optional[str]:
    """규칙은 이름이 없어서 대상 보안 그룹 이름을 EC2에서 찾는다. 못 찾으면 None."""
    if group_id not in _sg_names:
        try:
            import boto3  # type: ignore
            groups = boto3.client("ec2").describe_security_groups(GroupIds=[group_id])["SecurityGroups"]
            _sg_names[group_id] = groups[0].get("GroupName") if groups else None
        except Exception:
            log.warning("보안 그룹 이름 조회 실패: %s", group_id, exc_info=True)
            return None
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

    resources = extract(detail)
    if not resources:
        # 지원하지 않는 콘솔 변경. Logs Insights로 모아 보면 다음에 지원할 타입이 보인다.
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

    user_identity = detail.get("userIdentity") or {}
    account = detail.get("recipientAccountId") or user_identity.get("accountId") or event.get("account", "")
    now = int(time.time())

    _get_table().update_item(
        Key={"group_key": group_key(account, scope, user_identity)},
        UpdateExpression=(
            "SET #ls = :now, #fs = if_not_exists(#fs, :now), #acct = :acct, #scope = :scope, "
            "#ui = if_not_exists(#ui, :ui), #exp = :exp ADD #res :res, #eids :eids"
        ),
        ExpressionAttributeNames={
            "#ls": "last_seen", "#fs": "first_seen", "#acct": "account_id", "#scope": "scope_name",
            "#ui": "user_identity", "#exp": "expires_at", "#res": "resources", "#eids": "event_ids",
        },
        ExpressionAttributeValues={
            ":now": now,
            ":acct": account,
            ":scope": scope,
            ":ui": json.dumps(user_identity, sort_keys=True),
            ":exp": now + TTL_SECONDS,
            # 문자열 집합(SS)이라 같은 리소스가 여러 번 와도 한 번만 남는다.
            ":res": {json.dumps(r.to_dict(), sort_keys=True) for r in resources},
            ":eids": {detail.get("eventID") or f"unknown-{now}"},
        },
    )
    log.info(json.dumps({"queued": [r.to_dict() for r in resources], "scope": scope}))
    return {"queued": len(resources)}
