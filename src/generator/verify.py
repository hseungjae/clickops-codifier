"""생성된 코드가 PR로 올릴 만한지 판정한다. LLM이 무엇을 쓰든 최종 판정은 여기서 한다."""
from __future__ import annotations

from typing import Dict, List, Set

from hclutil import top_level_arguments

# 별도 리소스와 함께 쓰면 같은 대상을 두 곳에서 관리하게 되는 인라인 인자들.
# plan은 지금 당장 '변경 없음'이어도 나중에 서로 덮어쓰는 문제가 생긴다.
FORBIDDEN_ARGUMENTS: Dict[str, Set[str]] = {
    "aws_security_group": {"ingress", "egress"},
    "aws_iam_role": {"managed_policy_arns", "inline_policy"},
    "aws_s3_bucket": {
        "acl", "grant", "policy", "versioning", "server_side_encryption_configuration",
        "lifecycle_rule", "logging", "website", "cors_rule", "replication_configuration",
        "object_lock_configuration", "acceleration_status", "request_payer",
    },
}

ALLOWED_ACTIONS = (["no-op"], ["read"])


def lint(hcl: str, expected_addresses: Set[str]) -> List[str]:
    problems: List[str] = []
    arguments = top_level_arguments(hcl)
    found = set(arguments)
    for address in sorted(expected_addresses - found):
        problems.append(f"{address}: resource 블록이 없음 (주소를 바꾸거나 지우면 안 됨)")
    for address in sorted(found - expected_addresses):
        problems.append(f"{address}: 가져오기 대상이 아닌 resource 블록이 추가됨")
    for address, keys in sorted(arguments.items()):
        tf_type = address.split(".", 1)[0]
        bad = keys & FORBIDDEN_ARGUMENTS.get(tf_type, set())
        if bad:
            problems.append(
                f"{address}: {', '.join(sorted(bad))} 인자는 별도 리소스와 중복 관리되므로 지워야 함")
    return problems


def check_plan(plan: dict, expected_addresses: Set[str]) -> List[str]:
    """terraform show -json 결과가 '전부 import, 나머지 변경 없음'인지 확인한다."""
    problems: List[str] = []
    importing: Set[str] = set()
    for rc in plan.get("resource_changes", []):
        change = rc.get("change") or {}
        address = rc.get("address", "?")
        if change.get("importing") is not None:
            importing.add(address)
        actions = change.get("actions") or []
        if actions not in ALLOWED_ACTIONS:
            problems.append(f"{address}: plan에 {'/'.join(actions)} 동작이 있음 (변경 없음이어야 함)")
    for address in sorted(expected_addresses - importing):
        problems.append(f"{address}: plan에 import가 없음")
    return problems


def summarize(plan: dict) -> Dict[str, int]:
    counts = {"import": 0, "add": 0, "change": 0, "destroy": 0}
    for rc in plan.get("resource_changes", []):
        change = rc.get("change") or {}
        actions = change.get("actions") or []
        if change.get("importing") is not None:
            counts["import"] += 1
        if "create" in actions:
            counts["add"] += 1
        if "update" in actions:
            counts["change"] += 1
        if "delete" in actions:
            counts["destroy"] += 1
    return counts
