"""CloudTrail userIdentity → 사람 (GitHub, Slack) 매핑."""
from __future__ import annotations

import json
import os
from functools import lru_cache


def principal_name(user_identity: dict) -> str:
    """사람을 구분하는 이름. SSO(Identity Center)면 세션 이름이 보통 이메일이다."""
    kind = user_identity.get("type")
    arn = user_identity.get("arn", "")
    if kind == "IAMUser":
        return user_identity.get("userName") or arn.rsplit("/", 1)[-1]
    if kind == "Root":
        return "root"
    # AssumedRole: arn:aws:sts::<acct>:assumed-role/<role>/<session-name>
    return arn.rsplit("/", 1)[-1] or "unknown"


@lru_cache(maxsize=1)
def _identity_map() -> dict:
    # Terraform이 var.identity_map을 JSON으로 넣어 준다.
    # 형식: {"dev1@example.com": {"github": "dev1", "slack": "U01EXAMPLE"}}
    raw = json.loads(os.environ.get("IDENTITY_MAP", "{}"))
    return {k.lower(): v for k, v in raw.items()}


def resolve(user_identity: dict, mapping: dict | None = None) -> dict:
    mapping = _identity_map() if mapping is None else {k.lower(): v for k, v in mapping.items()}
    name = principal_name(user_identity)
    entry = mapping.get(name.lower()) or {}
    return {
        "arn": user_identity.get("arn", ""),
        "name": name,
        "github": entry.get("github"),
        "slack": entry.get("slack"),
    }
