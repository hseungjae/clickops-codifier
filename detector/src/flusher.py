"""2분마다 실행. 10분 동안 새 이벤트가 없는 묶음을 변경 이벤트로 만들어 GitHub에 보낸다.

GitHub의 repository_dispatch를 받으면 B(코드 생성 워크플로)가 돈다.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import urllib.request
from datetime import datetime, timezone

import state_index
from identity import resolve

log = logging.getLogger()
log.setLevel(logging.INFO)

SCHEMA_VERSION = 1
EVENT_TYPE = "console-change"
_table = None
_github_token = None


def _get_table():
    global _table
    if _table is None:
        import boto3  # type: ignore  # Lambda 런타임에 기본 포함
        _table = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return _table


def _token() -> str:
    global _github_token
    if _github_token is None:
        import boto3  # type: ignore
        secret = boto3.client("secretsmanager").get_secret_value(
            SecretId=os.environ["GITHUB_TOKEN_SECRET_ARN"])
        _github_token = secret["SecretString"].strip()
    return _github_token


def build_change(item: dict, mapping: dict | None = None) -> dict:
    """DynamoDB 묶음 → 계약(contract/change-event.schema.json) 형식."""
    first_seen = int(item["first_seen"])
    digest = hashlib.sha256(f"{item['group_key']}#{first_seen}".encode()).hexdigest()[:6]
    stamp = datetime.fromtimestamp(first_seen, tz=timezone.utc)
    user_identity = json.loads(item["user_identity"])
    resources = sorted((json.loads(r) for r in item["resources"]),
                       key=lambda r: (r["tf_type"], r["import_id"]))
    return {
        "schema_version": SCHEMA_VERSION,
        "change_id": f"chg-{stamp:%Y%m%d-%H%M%S}-{digest}",
        "detected_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "account": item["account_id"],
        "region": item["scope_name"],
        "actor": resolve(user_identity, mapping),
        "resources": [dict(r, managed=False) for r in resources],
        "cloudtrail_event_ids": sorted(item.get("event_ids", [])),
    }


def dispatch(change: dict) -> None:
    body = json.dumps({"event_type": EVENT_TYPE, "client_payload": {"change": change}}).encode()
    req = urllib.request.Request(
        f"https://api.github.com/repos/{os.environ['GITHUB_REPO']}/dispatches",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {_token()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "console-to-code",
        },
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        if resp.status != 204:
            raise RuntimeError(f"repository_dispatch 실패: HTTP {resp.status}")


def _due_items(quiet_seconds: int) -> list:
    from boto3.dynamodb.conditions import Attr  # type: ignore

    cutoff = int(time.time()) - quiet_seconds
    table = _get_table()
    kwargs = {"FilterExpression": Attr("last_seen").lte(cutoff)}
    items = []
    while True:
        page = table.scan(**kwargs)
        items.extend(page.get("Items", []))
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _claim(item: dict):
    """조건부 삭제로 묶음을 가져온다. 그사이 새 이벤트가 들어왔으면 None (다음 주기에 처리)."""
    table = _get_table()
    try:
        resp = table.delete_item(
            Key={"group_key": item["group_key"]},
            ConditionExpression="last_seen = :seen",
            ExpressionAttributeValues={":seen": item["last_seen"]},
            ReturnValues="ALL_OLD",
        )
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        return None
    return resp.get("Attributes")


def _restore(claimed: dict) -> None:
    """보내기 실패 시 묶음을 되돌린다. 그사이 같은 키로 새 묶음이 생겼어도 합쳐지게 ADD를 쓴다."""
    _get_table().update_item(
        Key={"group_key": claimed["group_key"]},
        UpdateExpression=(
            "SET #fs = :fs, #acct = :acct, #scope = :scope, #ui = if_not_exists(#ui, :ui), "
            "#ls = if_not_exists(#ls, :ls), #exp = :exp ADD #res :res, #eids :eids"
        ),
        ExpressionAttributeNames={
            "#fs": "first_seen", "#acct": "account_id", "#scope": "scope_name", "#ui": "user_identity",
            "#ls": "last_seen", "#exp": "expires_at", "#res": "resources", "#eids": "event_ids",
        },
        ExpressionAttributeValues={
            ":fs": claimed["first_seen"], ":acct": claimed["account_id"], ":scope": claimed["scope_name"],
            ":ui": claimed["user_identity"], ":ls": claimed["last_seen"], ":exp": claimed["expires_at"],
            ":res": claimed["resources"], ":eids": claimed["event_ids"],
        },
    )


def handler(event, context):
    quiet = int(os.environ.get("QUIET_SECONDS", "600"))
    sent = 0
    for item in _due_items(quiet):
        claimed = _claim(item)
        if not claimed:
            continue
        change = build_change(claimed)
        change["resources"] = state_index.mark_managed(change["resources"], state_index.managed_keys())
        if all(r["managed"] for r in change["resources"]):
            # 이미 코드로 관리 중인 리소스만 있음 = 드리프트. 2단계에서 처리한다.
            log.info(json.dumps({"skipped_managed": change}))
            continue
        try:
            dispatch(change)
        except Exception:
            # 보내지 못했으면 묶음을 되돌려 놓고 다음 주기에 다시 시도한다.
            _restore(claimed)
            log.exception("dispatch 실패, 묶음 복구: %s", change["change_id"])
            continue
        sent += 1
        log.info(json.dumps({"dispatched": change}))
    return {"dispatched": sent}
