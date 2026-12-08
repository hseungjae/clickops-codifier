"""S3에 있는 모든 tfstate를 읽어 '이미 Terraform이 관리 중인 리소스' 목록을 만든다.

두 가지를 만든다.
- (리소스 타입, import ID) 집합: HANDLERS가 만든 리소스가 이미 관리 중인지 본다.
- 이름 붙은 리소스 목록: 자기 이름이 없는 이벤트(CreateRoute 등)가 prefix 리소스를 가리키는지 본다.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Iterable, List, Sequence, Set, Tuple

from mapping import matches_prefix

log = logging.getLogger(__name__)

Key = Tuple[str, str]  # (tf_type, import_id)
Named = Tuple[Tuple[str, ...], frozenset]  # (이름들, 그 리소스를 가리키는 값: id·arn·이름)

CACHE_SECONDS = 60  # flusher 주기(1분)에 맞춤
_cache_at: float = 0.0
_cache: Tuple[Set[Key], List[Named]] = (set(), [])


def index_state(state: dict) -> Set[Key]:
    """tfstate(JSON v4) 하나에서 (리소스 타입, import ID) 집합을 만든다."""
    keys: Set[Key] = set()
    for res in state.get("resources", []):
        if res.get("mode") != "managed":
            continue
        tf_type = res.get("type", "")
        for inst in res.get("instances", []):
            attrs = inst.get("attributes") or {}
            if tf_type == "aws_iam_role_policy_attachment":
                # 이 리소스의 state ID는 임의 문자열이라 import ID(역할/정책ARN)로 다시 만든다.
                if attrs.get("role") and attrs.get("policy_arn"):
                    keys.add((tf_type, f"{attrs['role']}/{attrs['policy_arn']}"))
                continue
            for field in ("id", "arn"):
                if attrs.get(field):
                    keys.add((tf_type, str(attrs[field])))
    return keys


def _names(attrs: dict) -> List[str]:
    """리소스 이름: name, bucket, *_name 속성과 Name 태그."""
    found = [v for k, v in attrs.items()
             if isinstance(v, str) and v and (k in ("name", "bucket") or k.endswith("_name"))]
    for field in ("tags", "tags_all"):
        tag = (attrs.get(field) or {}).get("Name") if isinstance(attrs.get(field), dict) else None
        if isinstance(tag, str) and tag:
            found.append(tag)
    return list(dict.fromkeys(found))


def index_names(state: dict) -> List[Named]:
    """tfstate 하나에서 이름 있는 리소스와, 그 리소스를 가리키는 값(id, arn, 이름)을 뽑는다."""
    out: List[Named] = []
    for res in state.get("resources", []):
        if res.get("mode") != "managed":
            continue
        for inst in res.get("instances", []):
            attrs = inst.get("attributes") or {}
            names = _names(attrs)
            if not names:
                continue
            values = {str(attrs[f]) for f in ("id", "arn") if attrs.get(f)} | set(names)
            out.append((tuple(names), frozenset(values)))
    return out


def _load_all(bucket: str) -> Tuple[Set[Key], List[Named]]:
    import boto3  # type: ignore  # Lambda 런타임에 기본 포함

    s3 = boto3.client("s3")
    keys: Set[Key] = set()
    named: List[Named] = []
    count = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        for obj in page.get("Contents", []):
            if not obj["Key"].endswith(".tfstate"):
                continue
            body = s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read()
            try:
                state = json.loads(body)
            except ValueError:
                log.warning("tfstate 파싱 실패: %s", obj["Key"])
                continue
            keys |= index_state(state)
            named += index_names(state)
            count += 1
    log.info("tfstate %d개에서 리소스 %d개를 읽음", count, len(keys))
    return keys, named


def _snapshot() -> Tuple[Set[Key], List[Named]]:
    global _cache_at, _cache
    bucket = os.environ.get("STATE_BUCKET")
    if not bucket:
        return set(), []
    if time.time() - _cache_at > CACHE_SECONDS:
        _cache = _load_all(bucket)
        _cache_at = time.time()
    return _cache


def managed_keys() -> Set[Key]:
    return _snapshot()[0]


def prefixed_refs(prefixes: Sequence[str], named: Iterable[Named] | None = None) -> Set[str]:
    """이름이나 Name 태그가 prefix로 시작하는 리소스를 가리키는 값 (id, arn, 이름)."""
    out: Set[str] = set()
    for names, values in (_snapshot()[1] if named is None else named):
        if matches_prefix(list(names), list(prefixes)):
            out |= values
    return out


def mark_managed(resources: Iterable[dict], keys: Set[Key]) -> list:
    return [dict(r, managed=(r["tf_type"], r["import_id"]) in keys) for r in resources]
