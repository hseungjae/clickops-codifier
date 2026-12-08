"""1분마다 실행. 1분 동안 새 이벤트가 없는 묶음을 변경 이벤트로 만들어 GitHub에 보낸다.

GitHub의 repository_dispatch를 받으면 B(코드 생성 워크플로)가 돈다.

자기 이름이 없는 이벤트(pending)는 여기서 남길지 정한다. 같은 묶음에서 남은 이벤트가 만든 것이나,
tfstate에서 이름이 prefix로 시작하는 리소스를 가리키면 남기고, 아니면 버린다.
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
from mapping import produced, refs, stub_event

log = logging.getLogger()
log.setLevel(logging.INFO)

SCHEMA_VERSION = 2
EVENT_TYPE = "console-change"
MAX_EVENTS = 20                # 원본을 싣는 이벤트 수. 넘는 것은 eventID만 보낸다
MAX_EVENTS_BYTES = 32 * 1024   # 원본을 싣는 이벤트의 JSON 크기 합
MAX_PAYLOAD_BYTES = 60 * 1024  # repository_dispatch 페이로드는 64KB 미만이어야 한다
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


def _csv_env(name: str) -> list:
    return [x.strip() for x in os.environ.get(name, "").split(",") if x.strip()]


def select_events(item: dict, prefixes: list, state_refs: set) -> tuple:
    """묶음의 이벤트 중 보낼 것을 고른다. (남김, 버림)

    pending 이벤트는 이렇게 이어지면 남긴다 (남은 이벤트가 늘면 다시 본다).
    - 이 이벤트가 가리키는 값이 남은 이벤트·리소스가 만든 값이거나 prefix 이름의 tfstate 리소스다.
      예: 같은 묶음의 CreateRouteTable 다음에 온 CreateRoute, 코드에 있는 라우팅 테이블에 경로 추가
    - 이 이벤트가 만든 값을 남은 이벤트가 가리킨다. 예: 이름 없는 KMS 키에 붙인 'alias/clickops-key'
    """
    entries = [json.loads(e) for e in item.get("events") or []]
    kept = [e for e in entries if not e.get("pending") or not prefixes]
    waiting = [e for e in entries if e.get("pending") and prefixes]
    made: set = set()
    for r in (json.loads(x) for x in item.get("resources") or []):
        made |= {v for v in (r.get("import_id"), r.get("arn"), r.get("name_hint")) if v}
    pointed: set = set()
    for e in kept:
        made |= produced(e["event"])
        pointed |= refs(e["event"])
    changed = True
    while changed and waiting:
        changed = False
        for e in list(waiting):
            ev = e["event"]
            if refs(ev) & (made | state_refs) or produced(ev) & pointed:
                kept.append(e)
                waiting.remove(e)
                made |= produced(ev)
                pointed |= refs(ev)
                changed = True
    order = lambda e: (e["event"].get("eventTime", ""), e["event"].get("eventID", ""))  # noqa: E731
    return [e["event"] for e in sorted(kept, key=order)], [e["event"] for e in sorted(waiting, key=order)]


def _size(value) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode())


def fit_events(events: list) -> list:
    """앞에서부터 MAX_EVENTS개, MAX_EVENTS_BYTES까지만 원본을 싣고 나머지는 eventID만 남긴다."""
    out, total = [], 0
    for ev in events:
        size = _size(ev)
        if ev.get("truncated") or len(out) >= MAX_EVENTS or total + size > MAX_EVENTS_BYTES:
            out.append(ev if ev.get("truncated") else stub_event(ev))
        else:
            out.append(ev)
            total += size
    return out


def shrink_payload(change: dict) -> None:
    """페이로드가 한도를 넘으면 큰 이벤트부터 eventID만 남긴다."""
    while _size({"event_type": EVENT_TYPE, "client_payload": {"change": change}}) > MAX_PAYLOAD_BYTES:
        full = [i for i, ev in enumerate(change["events"]) if not ev.get("truncated")]
        if not full:
            return
        largest = max(full, key=lambda i: _size(change["events"][i]))
        change["events"][largest] = stub_event(change["events"][largest])


def build_change(item: dict, mapping: dict | None = None, events: list | None = None) -> dict:
    """DynamoDB 묶음 → 계약(contract/change-event.schema.json) 형식."""
    first_seen = int(item["first_seen"])
    digest = hashlib.sha256(f"{item['group_key']}#{first_seen}".encode()).hexdigest()[:6]
    stamp = datetime.fromtimestamp(first_seen, tz=timezone.utc)
    user_identity = json.loads(item["user_identity"])
    resources = sorted((json.loads(r) for r in item.get("resources") or []),
                       key=lambda r: (r["tf_type"], r["import_id"]))
    return {
        "schema_version": SCHEMA_VERSION,
        "change_id": f"chg-{stamp:%Y%m%d-%H%M%S}-{digest}",
        "detected_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "account": item["account_id"],
        "region": item["scope_name"],
        "actor": resolve(user_identity, mapping),
        "resources": [dict(r, managed=False) for r in resources],
        "events": list(events or []),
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
    names = {
        "#fs": "first_seen", "#acct": "account_id", "#scope": "scope_name", "#ui": "user_identity",
        "#ls": "last_seen", "#exp": "expires_at", "#eids": "event_ids",
    }
    values = {
        ":fs": claimed["first_seen"], ":acct": claimed["account_id"], ":scope": claimed["scope_name"],
        ":ui": claimed["user_identity"], ":ls": claimed["last_seen"], ":exp": claimed["expires_at"],
        ":eids": claimed["event_ids"],
    }
    adds = ["#eids :eids"]
    for attr, alias in (("resources", "res"), ("events", "ev")):
        if claimed.get(attr):
            names[f"#{alias}"] = attr
            values[f":{alias}"] = claimed[attr]
            adds.append(f"#{alias} :{alias}")
    _get_table().update_item(
        Key={"group_key": claimed["group_key"]},
        UpdateExpression=(
            "SET #fs = :fs, #acct = :acct, #scope = :scope, #ui = if_not_exists(#ui, :ui), "
            "#ls = if_not_exists(#ls, :ls), #exp = :exp ADD " + ", ".join(adds)
        ),
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )


def handler(event, context):
    quiet = int(os.environ.get("QUIET_SECONDS", "60"))
    prefixes = _csv_env("WATCH_NAME_PREFIXES")
    sent = 0
    for item in _due_items(quiet):
        claimed = _claim(item)
        if not claimed:
            continue
        has_pending = any(json.loads(e).get("pending") for e in claimed.get("events") or [])
        state_refs = state_index.prefixed_refs(prefixes) if prefixes and has_pending else set()
        events, dropped = select_events(claimed, prefixes, state_refs)
        if dropped:
            # 이름이 없고 prefix 리소스와도 이어지지 않는 이벤트. 무엇을 버렸는지 남긴다.
            log.info(json.dumps({"filtered": True, "group_key": claimed["group_key"],
                                 "events": [{k: ev.get(k) for k in ("eventID", "eventName")} for ev in dropped]}))
        change = build_change(claimed, events=fit_events(events))
        change["resources"] = state_index.mark_managed(change["resources"], state_index.managed_keys())
        if all(r["managed"] for r in change["resources"]) and not change["events"]:
            # 보낼 것이 없음: 이미 코드로 관리 중인 리소스뿐(드리프트, 2단계에서 처리)이거나 전부 버려짐.
            log.info(json.dumps({"skipped": change}))
            continue
        shrink_payload(change)
        try:
            dispatch(change)
        except Exception:
            # 보내지 못했으면 묶음을 되돌려 놓고 다음 주기에 다시 시도한다.
            _restore(claimed)
            log.exception("dispatch 실패, 묶음 복구: %s", change["change_id"])
            continue
        sent += 1
        log.info(json.dumps({"dispatched": {**change, "events": [
            {k: ev.get(k) for k in ("eventID", "eventName", "truncated") if k in ev} for ev in change["events"]]}}))
    return {"dispatched": sent}
