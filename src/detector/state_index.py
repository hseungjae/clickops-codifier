"""S3에 있는 모든 tfstate를 읽어 '이미 Terraform이 관리 중인 리소스' 목록을 만든다.

두 가지를 만든다.
- (리소스 타입, import ID) 집합: HANDLERS가 만든 리소스가 이미 관리 중인지 본다.
- 이름 붙은 리소스 목록: 자기 이름이 없는 이벤트(CreateRoute 등)가 prefix 리소스를 가리키는지 본다.

읽을 때마다 버킷 목록은 새로 받지만, 지난번과 ETag·수정 시각·크기가 같은 파일은 다시 받지 않고
컨테이너에 남아 있는 색인을 쓴다. 그래서 웜 컨테이너에서는 바뀐 tfstate만 내려받는다.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from mapping import matches_prefix

log = logging.getLogger(__name__)

Key = Tuple[str, str]  # (tf_type, import_id)
Named = Tuple[Tuple[str, ...], frozenset]  # (이름들, 그 리소스를 가리키는 값: id·arn·이름)
Index = Tuple[Set[Key], List[Named]]

CACHE_SECONDS = 60  # flusher 주기(1분)에 맞춤
_cache_at: float = 0.0
_cache: Index = (set(), [])
_s3 = None
# 파일별 색인. S3 키 → (서명, 색인). 서명이 그대로면 다시 받지 않는다. 파싱에 실패한 파일은 색인이 None.
_files: Dict[str, Tuple[tuple, Optional[Index]]] = {}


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


def _client():
    global _s3
    if _s3 is None:
        import boto3  # type: ignore  # Lambda 런타임에 기본 포함
        _s3 = boto3.client("s3")
    return _s3


def _index_object(s3, bucket: str, key: str) -> Tuple[Optional[str], Optional[Index]]:
    """tfstate 하나를 받아 (받은 파일의 ETag, 색인)을 돌려준다.

    원본과 파싱 결과는 여기서 버려져 다음 파일을 받기 전에 풀린다.
    """
    resp = s3.get_object(Bucket=bucket, Key=key)
    body = resp["Body"].read()
    try:
        state = json.loads(body)
    except ValueError:
        return resp.get("ETag"), None
    return resp.get("ETag"), (index_state(state), index_names(state))


def _load_all(bucket: str) -> Index:
    global _files
    s3 = _client()
    files: Dict[str, Tuple[tuple, Optional[Index]]] = {}
    fetched = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if not key.endswith(".tfstate"):
                continue
            # 덮어쓰면 ETag와 수정 시각이 바뀐다 (KMS 암호화·멀티파트라 ETag가 MD5가 아니어도).
            signature = (bucket, obj.get("ETag"), obj.get("LastModified"), obj.get("Size"))
            cached = _files.get(key)
            if cached is None or cached[0] != signature:
                etag, index = _index_object(s3, bucket, key)
                # 목록을 받은 뒤 GET 전에 파일이 바뀌었으면 받은 것은 목록과 다른 버전이다. 이번에는 받은 것을 쓰되,
                # 서명을 비워 다음에 다시 받게 한다. (그대로 두면 버전을 되돌렸을 때 목록 서명이 다시 맞아 틀린 색인이 남는다)
                cached = (signature if etag == obj.get("ETag") else (), index)
                fetched += 1
            files[key] = cached
            if cached[1] is None:
                log.warning("tfstate 파싱 실패: %s", key)
    _files = files  # 목록에서 사라진 파일은 여기서 빠진다

    keys: Set[Key] = set()
    named: List[Named] = []
    count = 0
    for _, index in files.values():
        if index is None:
            continue
        keys |= index[0]
        named += index[1]
        count += 1
    log.info("tfstate %d개에서 리소스 %d개를 읽음 (새로 받은 파일 %d개)", count, len(keys), fetched)
    return keys, named


def _snapshot() -> Index:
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
