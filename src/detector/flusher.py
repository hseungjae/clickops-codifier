"""1분마다 실행. 1분 동안 새 이벤트가 없는 묶음을 변경 이벤트로 만들어 GitHub에 보낸다.

GitHub의 repository_dispatch를 받으면 B(코드 생성 워크플로)가 돈다.

자기 이름이 없는 이벤트(pending)는 여기서 남길지 정한다. 같은 묶음에서 남은 이벤트가 만든 것이나,
tfstate에서 이름이 prefix로 시작하는 리소스를 가리키면 남기고, 아니면 버린다.

꺼낸 묶음은 보내기 전에 어디서 실패하든 되돌려 놓고, 실패할수록 늦게 다시 꺼낸다(retry_at).
MAX_ATTEMPTS번 실패하거나 다시 보내도 소용없는 실패면 포기하고, 변경 JSON을 `flush_failed` ERROR 로그로 남긴다.
그 JSON을 인프라 레포 워크플로의 change_json 입력으로 넣으면 손으로 다시 돌릴 수 있다.
(크기 때문에 포기한 변경은 입력 한도 65,535자를 넘으므로 resources·events·cloudtrail_event_ids를 나눠 넣는다)
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Optional

import state_index
from identity import resolve
from mapping import produced, refs, stub_event

log = logging.getLogger()
log.setLevel(logging.INFO)

SCHEMA_VERSION = 2
EVENT_TYPE = "console-change"
MAX_EVENTS = 20                # 원본을 싣는 이벤트 수. 넘는 것은 eventID만 보낸다
MAX_EVENTS_BYTES = 32 * 1024   # 원본을 싣는 이벤트의 JSON 크기 합
MAX_PAYLOAD_BYTES = 60 * 1024  # repository_dispatch 페이로드는 65,535자 이하여야 한다. 보내는 UTF-8 바이트로 잰다
MAX_ATTEMPTS = 10              # 1·2·4·…분, 최대 1시간 간격으로 다시 보내다 이만큼 실패하면 포기한다 (약 4시간)
MAX_BACKOFF_SECONDS = 3600
MIN_REMAINING_MS = 40_000      # 남은 실행 시간이 이보다 적으면 새 묶음을 꺼내지 않는다 (꺼낸 뒤 시간 초과로 잃지 않게)
PERMANENT_HTTP = {400, 413, 422}  # 같은 페이로드로 다시 보내도 같은 결과인 응답
_table = None
_github_token = None


class PayloadTooLarge(Exception):
    """이벤트를 모두 ID만 남겨도 페이로드 한도를 넘는다. 다시 보내도 소용없다."""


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
    # 가리키는 값·만든 값은 이벤트마다 한 번만 구한다 (아래 반복에서 여러 번 본다).
    waiting = [(e, refs(e["event"]), produced(e["event"])) for e in entries if e.get("pending") and prefixes]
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
        rest = []
        for e, pointing, making in waiting:
            if not pointing.isdisjoint(made) or not pointing.isdisjoint(state_refs) or not making.isdisjoint(pointed):
                kept.append(e)
                made |= making
                pointed |= pointing
                changed = True
            else:
                rest.append((e, pointing, making))
        waiting = rest
    order = lambda e: (e["event"].get("eventTime", ""), e["event"].get("eventID", ""))  # noqa: E731
    return ([e["event"] for e in sorted(kept, key=order)],
            [e["event"] for e in sorted((w[0] for w in waiting), key=order)])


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


def encode(change: dict) -> bytes:
    """repository_dispatch 본문. 크기 검사와 전송에 같은 바이트를 쓴다 (한글을 \\uXXXX로 늘리지 않는다)."""
    return json.dumps({"event_type": EVENT_TYPE, "client_payload": {"change": change}}, ensure_ascii=False).encode()


def shrink_payload(change: dict) -> None:
    """페이로드가 한도를 넘으면 큰 이벤트부터 eventID만 남긴다."""
    while len(encode(change)) > MAX_PAYLOAD_BYTES:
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
    global _github_token
    body = encode(change)
    if len(body) > MAX_PAYLOAD_BYTES:
        raise PayloadTooLarge(f"페이로드 {len(body)}B > {MAX_PAYLOAD_BYTES}B (이벤트를 모두 ID만 남긴 뒤)")
    req = urllib.request.Request(
        f"https://api.github.com/repos/{os.environ['GITHUB_REPO']}/dispatches",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {_token()}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json; charset=utf-8",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "console-to-code",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status != 204:
                raise RuntimeError(f"repository_dispatch 실패: HTTP {resp.status}")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            _github_token = None  # 토큰을 바꿨을 수 있다. 다음 시도에서 시크릿을 다시 읽는다
        raise


def _due_items(quiet_seconds: int) -> list:
    """조용해진 지 quiet_seconds가 지났고, 다시 시도할 때가 된(retry_at) 묶음."""
    now = int(time.time())
    table = _get_table()
    kwargs = {
        "FilterExpression": "#ls <= :cutoff AND (attribute_not_exists(#ra) OR #ra <= :now)",
        "ExpressionAttributeNames": {"#ls": "last_seen", "#ra": "retry_at"},
        "ExpressionAttributeValues": {":cutoff": now - quiet_seconds, ":now": now},
    }
    items = []
    while True:
        page = table.scan(**kwargs)
        items.extend(page.get("Items", []))
        if "LastEvaluatedKey" not in page:
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _claim(item: dict):
    """조건부 삭제로 묶음을 가져온다. 그사이 새 이벤트가 들어왔으면 None (다음 주기에 처리).

    retry_at도 다시 본다. 실행이 겹치면 다른 실행이 Scan 뒤에 실패해 되돌려 놓은 묶음을 바로 다시 꺼낼 수 있다.
    """
    table = _get_table()
    try:
        resp = table.delete_item(
            Key={"group_key": item["group_key"]},
            ConditionExpression="last_seen = :seen AND (attribute_not_exists(retry_at) OR retry_at <= :now)",
            ExpressionAttributeValues={":seen": item["last_seen"], ":now": int(time.time())},
            ReturnValues="ALL_OLD",
        )
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        return None
    return resp.get("Attributes")


def _attempts(claimed: dict) -> int:
    """이번 실패까지 센 실패 횟수."""
    return int(claimed.get("attempts") or 0) + 1


def _backoff(attempts: int) -> int:
    return min(60 * 2 ** (attempts - 1), MAX_BACKOFF_SECONDS)


def _restore(claimed: dict, attempts: Optional[int] = None) -> int:
    """보내기 실패 시 묶음을 되돌린다. 그사이 같은 키로 새 묶음이 생겼어도 합쳐지게 ADD를 쓴다.

    실패 횟수를 기록하고 그만큼 늦게 다시 꺼내게 retry_at을 둔다. retry_at을 돌려준다.
    """
    attempts = _attempts(claimed) if attempts is None else attempts
    retry_at = int(time.time()) + _backoff(attempts)
    names = {
        "#fs": "first_seen", "#acct": "account_id", "#scope": "scope_name", "#ui": "user_identity",
        "#ls": "last_seen", "#exp": "expires_at", "#eids": "event_ids", "#at": "attempts", "#ra": "retry_at",
    }
    values = {
        ":fs": claimed["first_seen"], ":acct": claimed["account_id"], ":scope": claimed["scope_name"],
        ":ui": claimed["user_identity"], ":ls": claimed["last_seen"], ":exp": claimed["expires_at"],
        ":eids": claimed["event_ids"], ":at": attempts, ":ra": retry_at,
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
            "#ls = if_not_exists(#ls, :ls), #exp = :exp, #at = :at, #ra = :ra ADD " + ", ".join(adds)
        ),
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )
    return retry_at


def _is_permanent(error: Exception) -> bool:
    if isinstance(error, PayloadTooLarge):
        return True
    return isinstance(error, urllib.error.HTTPError) and error.code in PERMANENT_HTTP


def _summary(claimed: dict) -> dict:
    """변경 JSON을 만들기 전에 실패했을 때 로그에 남길 묶음 요약 (CloudTrail 이벤트 ID로 다시 찾을 수 있다)."""
    return {
        "group_key": claimed.get("group_key"),
        "account": claimed.get("account_id"),
        "region": claimed.get("scope_name"),
        "resources": sorted(claimed.get("resources") or []),
        "cloudtrail_event_ids": sorted(claimed.get("event_ids") or []),
    }


def _fail(claimed: dict, change: Optional[dict], error: Exception) -> None:
    """꺼낸 묶음을 보내지 못했다. 되돌려 놓고 나중에 다시 보내거나, 포기하고 변경 JSON을 ERROR 로그로 남긴다."""
    attempts = _attempts(claimed)
    record = {"group_key": claimed["group_key"], "attempts": attempts, "error": f"{type(error).__name__}: {error}"}
    if change:
        record["change_id"] = change["change_id"]
    if _is_permanent(error) or attempts >= MAX_ATTEMPTS:
        # `flush_failed`에 알람이 걸려 있다. change를 워크플로의 change_json으로 넣으면 다시 돌릴 수 있다
        # (PayloadTooLarge면 너무 커서 나눠 넣어야 한다).
        log.error(json.dumps({"flush_failed": {**record, "gave_up": True, "change": change or _summary(claimed)}},
                             ensure_ascii=False), exc_info=error)
        return
    try:
        retry_at = _restore(claimed, attempts)
    except Exception:
        # 되돌리지도 못했다. 묶음은 이 로그에만 남는다.
        log.error(json.dumps({"flush_failed": {**record, "lost": True, "change": change or _summary(claimed)}},
                             ensure_ascii=False), exc_info=error)
        raise
    log.warning(json.dumps({"flush_failed": {**record, "retry_at": retry_at}}, ensure_ascii=False), exc_info=error)


def _prepare(claimed: dict, prefixes: list) -> Optional[dict]:
    """꺼낸 묶음 → 보낼 변경 이벤트. 보낼 것이 없으면 None."""
    # tfstate는 필요할 때만 읽는다. 묶음 안에서 부모를 찾지 못한 pending 이벤트가 남을 때만 이름 색인을 본다.
    # 남기는 규칙은 단조라서 (부모가 늘면 남는 것도 늘기만 한다) 처음부터 이름 색인을 넣은 것과 결과가 같다.
    events, dropped = select_events(claimed, prefixes, set())
    if dropped:
        events, dropped = select_events(claimed, prefixes, state_index.prefixed_refs(prefixes))
    if dropped:
        # 이름이 없고 prefix 리소스와도 이어지지 않는 이벤트. 무엇을 버렸는지 남긴다.
        log.info(json.dumps({"filtered": True, "group_key": claimed["group_key"],
                             "events": [{k: ev.get(k) for k in ("eventID", "eventName")} for ev in dropped]}))
    change = build_change(claimed, events=fit_events(events))
    if change["resources"]:  # 이벤트만 있는 묶음은 관리 중인지 볼 리소스가 없다
        change["resources"] = state_index.mark_managed(change["resources"], state_index.managed_keys())
    if all(r["managed"] for r in change["resources"]) and not change["events"]:
        # 보낼 것이 없음: 이미 코드로 관리 중인 리소스뿐(드리프트, 2단계에서 처리)이거나 전부 버려짐.
        log.info(json.dumps({"skipped": change}))
        return None
    shrink_payload(change)
    return change


def handler(event, context):
    quiet = int(os.environ.get("QUIET_SECONDS", "60"))
    prefixes = _csv_env("WATCH_NAME_PREFIXES")
    sent = 0
    due = _due_items(quiet)
    for i, item in enumerate(due):
        if context is not None and context.get_remaining_time_in_millis() < MIN_REMAINING_MS:
            # 꺼낸 뒤 시간 초과로 죽으면 묶음을 잃는다. 남은 묶음은 다음 주기에 꺼낸다.
            log.info(json.dumps({"deferred": len(due) - i}))
            break
        claimed = _claim(item)
        if not claimed:
            continue
        change = None
        try:
            change = _prepare(claimed, prefixes)
            if change is None:
                continue
            dispatch(change)
        except Exception as e:
            # 꺼낸 뒤 어디서 실패하든 (tfstate 읽기, 변환, 보내기) 묶음을 잃지 않는다.
            _fail(claimed, change, e)
            continue
        sent += 1
        log.info(json.dumps({"dispatched": {**change, "events": [
            {k: ev.get(k) for k in ("eventID", "eventName", "truncated") if k in ev} for ev in change["events"]]}}))
    return {"dispatched": sent}
