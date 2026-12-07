"""EventBridge가 넘겨 준 CloudTrail 이벤트를 받아 DynamoDB의 '묶음'에 쌓는다.

묶음 키 = 계정#범위(리전 또는 global)#사람. 같은 사람이 10분 동안 조용해지면
flusher가 묶음 하나를 변경 이벤트 하나로 만들어 B에 보낸다.
"""
from __future__ import annotations

import fnmatch
import json
import logging
import os
import time

from identity import principal_name
from mapping import extract, scope_of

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
