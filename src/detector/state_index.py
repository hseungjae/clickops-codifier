"""S3에 있는 모든 tfstate를 읽어 '이미 Terraform이 관리 중인 리소스' 목록을 만든다."""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Iterable, Set, Tuple

log = logging.getLogger(__name__)

Key = Tuple[str, str]  # (tf_type, import_id)

CACHE_SECONDS = 60  # flusher 주기(1분)에 맞춤
_cache_at: float = 0.0
_cache_keys: Set[Key] = set()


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


def _load_all(bucket: str) -> Set[Key]:
    import boto3  # type: ignore  # Lambda 런타임에 기본 포함

    s3 = boto3.client("s3")
    keys: Set[Key] = set()
    count = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        for obj in page.get("Contents", []):
            if not obj["Key"].endswith(".tfstate"):
                continue
            body = s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read()
            try:
                keys |= index_state(json.loads(body))
                count += 1
            except ValueError:
                log.warning("tfstate 파싱 실패: %s", obj["Key"])
    log.info("tfstate %d개에서 리소스 %d개를 읽음", count, len(keys))
    return keys


def managed_keys() -> Set[Key]:
    global _cache_at, _cache_keys
    bucket = os.environ.get("STATE_BUCKET")
    if not bucket:
        return set()
    if time.time() - _cache_at > CACHE_SECONDS:
        _cache_keys = _load_all(bucket)
        _cache_at = time.time()
    return _cache_keys


def mark_managed(resources: Iterable[dict], keys: Set[Key]) -> list:
    return [dict(r, managed=(r["tf_type"], r["import_id"]) in keys) for r in resources]
