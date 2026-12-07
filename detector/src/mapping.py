"""CloudTrail 이벤트 → Terraform 리소스 매핑.

1단계는 '콘솔에서 새로 만든 리소스'만 다룬다. 지원 타입은 1일차 Athena 집계에서
많이 나온 이벤트부터 HANDLERS에 한 줄씩 추가하면 된다.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Callable, Dict, List, Tuple

# 이벤트가 us-east-1 EventBridge로만 들어오는 글로벌 서비스
GLOBAL_SERVICES = {"iam.amazonaws.com"}


@dataclass(frozen=True)
class Resource:
    tf_type: str
    import_id: str
    arn: str = ""
    name_hint: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


Handler = Callable[[dict], List[Resource]]


def _req(detail: dict) -> dict:
    return detail.get("requestParameters") or {}


def _resp(detail: dict) -> dict:
    return detail.get("responseElements") or {}


# --- EC2: 보안 그룹 ---------------------------------------------------------

def _security_group(detail: dict) -> List[Resource]:
    group_id = _resp(detail).get("groupId")
    if not group_id:
        return []
    return [Resource("aws_security_group", group_id,
                     name_hint=_req(detail).get("groupName") or group_id)]


def _security_group_rules(tf_type: str) -> Handler:
    # 규칙 하나하나가 sgr-... ID를 가진 별도 리소스가 된다.
    def handler(detail: dict) -> List[Resource]:
        items = ((_resp(detail).get("securityGroupRuleSet") or {}).get("items")) or []
        out = []
        for item in items:
            rule_id = item.get("securityGroupRuleId")
            if not rule_id:
                continue
            hint = "_".join(str(x) for x in (
                item.get("groupId", ""), item.get("ipProtocol", ""), item.get("fromPort", "")) if x != "")
            out.append(Resource(tf_type, rule_id, name_hint=hint or rule_id))
        return out
    return handler


# --- S3 ----------------------------------------------------------------------

def _s3_bucket(detail: dict) -> List[Resource]:
    name = _req(detail).get("bucketName")
    if not name:
        return []
    return [Resource("aws_s3_bucket", name, arn=f"arn:aws:s3:::{name}", name_hint=name)]


def _s3_bucket_setting(tf_type: str, suffix: str) -> Handler:
    # 콘솔에서 버킷을 만들면 버전 관리·퍼블릭 차단 같은 설정 호출이 함께 나간다.
    # AWS provider v4+에서는 각각이 버킷 이름을 import ID로 쓰는 별도 리소스다.
    def handler(detail: dict) -> List[Resource]:
        name = _req(detail).get("bucketName")
        if not name:
            return []
        return [Resource(tf_type, name, name_hint=f"{name}_{suffix}")]
    return handler


# --- IAM (글로벌) -------------------------------------------------------------

def _iam_role(detail: dict) -> List[Resource]:
    role = _resp(detail).get("role") or {}
    name = role.get("roleName") or _req(detail).get("roleName")
    if not name:
        return []
    return [Resource("aws_iam_role", name, arn=role.get("arn", ""), name_hint=name)]


def _iam_policy(detail: dict) -> List[Resource]:
    policy = _resp(detail).get("policy") or {}
    arn = policy.get("arn")
    if not arn:
        return []
    return [Resource("aws_iam_policy", arn, arn=arn, name_hint=policy.get("policyName") or arn)]


def _iam_role_policy_attachment(detail: dict) -> List[Resource]:
    req = _req(detail)
    role, policy_arn = req.get("roleName"), req.get("policyArn")
    if not role or not policy_arn:
        return []
    policy_name = policy_arn.rsplit("/", 1)[-1]
    return [Resource("aws_iam_role_policy_attachment", f"{role}/{policy_arn}",
                     name_hint=f"{role}_{policy_name}")]


def _iam_role_policy(detail: dict) -> List[Resource]:
    req = _req(detail)
    role, policy_name = req.get("roleName"), req.get("policyName")
    if not role or not policy_name:
        return []
    return [Resource("aws_iam_role_policy", f"{role}:{policy_name}",
                     name_hint=f"{role}_{policy_name}")]


HANDLERS: Dict[Tuple[str, str], Handler] = {
    ("ec2.amazonaws.com", "CreateSecurityGroup"): _security_group,
    ("ec2.amazonaws.com", "AuthorizeSecurityGroupIngress"):
        _security_group_rules("aws_vpc_security_group_ingress_rule"),
    ("ec2.amazonaws.com", "AuthorizeSecurityGroupEgress"):
        _security_group_rules("aws_vpc_security_group_egress_rule"),
    ("s3.amazonaws.com", "CreateBucket"): _s3_bucket,
    ("s3.amazonaws.com", "PutBucketVersioning"):
        _s3_bucket_setting("aws_s3_bucket_versioning", "versioning"),
    ("s3.amazonaws.com", "PutBucketPublicAccessBlock"):
        _s3_bucket_setting("aws_s3_bucket_public_access_block", "public_access_block"),
    ("s3.amazonaws.com", "PutBucketEncryption"):
        _s3_bucket_setting("aws_s3_bucket_server_side_encryption_configuration", "encryption"),
    ("s3.amazonaws.com", "PutBucketOwnershipControls"):
        _s3_bucket_setting("aws_s3_bucket_ownership_controls", "ownership"),
    ("iam.amazonaws.com", "CreateRole"): _iam_role,
    ("iam.amazonaws.com", "CreatePolicy"): _iam_policy,
    ("iam.amazonaws.com", "AttachRolePolicy"): _iam_role_policy_attachment,
    ("iam.amazonaws.com", "PutRolePolicy"): _iam_role_policy,
}


def scope_of(detail: dict) -> str:
    """Terraform 루트를 나누는 단위. 글로벌 서비스는 'global', 나머지는 리전 이름."""
    if detail.get("eventSource") in GLOBAL_SERVICES:
        return "global"
    return detail.get("awsRegion", "")


def extract(detail: dict) -> List[Resource]:
    """CloudTrail 레코드 하나에서 새로 생긴 리소스를 뽑는다. 지원하지 않으면 빈 목록."""
    if detail.get("errorCode"):
        return []
    handler = HANDLERS.get((detail.get("eventSource", ""), detail.get("eventName", "")))
    return handler(detail) if handler else []
