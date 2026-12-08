"""CloudTrail 이벤트 → Terraform 리소스 매핑.

'콘솔에서 새로 만든 리소스'만 다룬다. 두 갈래가 있다.
- HANDLERS에 있는 이벤트: 여기서 바로 (Terraform 타입, import ID)로 바꾼다. 빠르고 정확하다.
- 나머지 생성 이벤트: 다듬은 원본 이벤트를 B로 보내고, B에서 Claude가 타입과 import ID를 추론한다.
  여기서는 그 이벤트가 생성 이벤트인지, 이름 후보와 참조 값이 무엇인지만 뽑는다.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from typing import Callable, Dict, Iterator, List, Sequence, Set, Tuple

# 이벤트가 us-east-1 EventBridge로만 들어오는 글로벌 서비스. Terraform에서는 us-east-1 provider로 다룬다.
GLOBAL_SERVICES = {
    "iam.amazonaws.com",
    "route53.amazonaws.com",
    "cloudfront.amazonaws.com",
}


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


def handled(detail: dict) -> bool:
    """HANDLERS가 맡는 이벤트인지. 맡는 이벤트는 리소스를 못 뽑아도 추론 쪽으로 넘기지 않는다."""
    return (detail.get("eventSource", ""), detail.get("eventName", "")) in HANDLERS


# --- HANDLERS 밖의 이벤트 ------------------------------------------------------------

# 새 리소스를 만들 수 있는 동사. Put·Attach처럼 기존 리소스를 고치는 것일 수도 있는 이벤트는
# B에서 걸러진다 (이미 관리 중이면 빠지고, Claude가 '새 리소스 아님'으로 답하면 건너뛴다).
CREATE_VERBS = ("Create", "Run", "Put", "Allocate", "Authorize", "Attach", "Associate", "Add",
                "Register", "Request", "Import", "Copy")
_CREATE_EVENT = re.compile(rf"^(?:{'|'.join(CREATE_VERBS)})(?:[A-Z0-9]|$)")

# 콘솔이 로그인·세션 유지로 부르는 쓰기 호출. 리소스가 아니다.
IGNORED_SERVICES = {"signin.amazonaws.com", "sts.amazonaws.com"}

TRIM_KEYS = ("eventID", "eventTime", "eventSource", "eventName", "awsRegion",
             "requestParameters", "responseElements")
DROP_KEYS = {"requestid", "clienttoken", "clientrequesttoken"}
MAX_STRING = 512
MAX_LIST = 50
MAX_STORED_EVENT_BYTES = 16 * 1024  # DynamoDB 항목 하나는 400KB까지라 큰 이벤트는 ID만 남긴다

_ARN = re.compile(r"^arn:aws[a-z-]*:")
_AWS_ID = re.compile(r"^[a-z][a-z0-9]{0,15}(?:-[a-z0-9]{1,15})?-[0-9a-f]{8,17}$")


def _short_source(detail: dict) -> str:
    return str(detail.get("eventSource", "")).split(".", 1)[0]


def is_create_event(detail: dict, ignored: Sequence[str] = ()) -> bool:
    """새 리소스를 만들 수 있는 이벤트인지. ignored: 'EventName' 또는 'ec2:EventName' 형식 (와일드카드 가능)."""
    import fnmatch

    name = str(detail.get("eventName", ""))
    if detail.get("errorCode") or detail.get("eventSource") in IGNORED_SERVICES:
        return False
    if not _CREATE_EVENT.match(name):
        return False
    keys = (name, f"{_short_source(detail)}:{name}")
    return not any(fnmatch.fnmatchcase(k, p) for k in keys for p in ignored)


def _own_name_key(key: str, event_name: str) -> bool:
    """이 이벤트가 만드는 리소스 자신의 이름일 법한 키인지.

    'name' 그대로이거나, '<리소스>Name'·'<리소스>Identifier'에서 <리소스>가 이벤트 이름에 들어 있을 때만 본다.
    예: CreateLogGroup의 logGroupName은 자기 이름, CreateTrail의 s3BucketName은 다른 리소스 이름(참조).
    """
    if key.lower() == "name":
        return True
    for suffix in ("Name", "Identifier"):
        if key.endswith(suffix) and len(key) > len(suffix):
            return key[: -len(suffix)].lower() in event_name.lower()
    return False


def _tag_names(obj, depth: int = 0) -> Iterator[str]:
    """태그 모음 안의 Name 태그 값. {"key": "Name", "value": ...}, {"Key": ...}, {"tagKey": ...}, {"Name": ...} 형식."""
    if depth > 5:
        return
    if isinstance(obj, list):
        for item in obj[:MAX_LIST]:
            yield from _tag_names(item, depth + 1)
    elif isinstance(obj, dict):
        lower = {str(k).lower(): v for k, v in obj.items()}
        key = lower.get("key", lower.get("tagkey"))
        value = lower.get("value", lower.get("tagvalue"))
        if isinstance(key, str) and key.lower() == "name" and isinstance(value, str):
            yield value
        if isinstance(lower.get("name"), str) and key is None:
            yield lower["name"]  # {"Name": "web", "Project": "x"} 형식
        for v in obj.values():
            if isinstance(v, (dict, list)):
                yield from _tag_names(v, depth + 1)


def name_candidates(detail: dict) -> List[str]:
    """이 이벤트가 만드는 리소스의 이름 후보. 요청의 자기 이름 키와 Name 태그에서 찾는다."""
    event_name = str(detail.get("eventName", ""))
    found: List[str] = []

    def visit(obj: dict, depth: int) -> None:
        for key, value in obj.items():
            if str(key).lower().startswith("tag"):  # tags, tagsList, tagSpecificationSet, Tags …
                found.extend(_tag_names(value))
            elif isinstance(value, str) and _own_name_key(str(key), event_name):
                found.append(value)
            elif isinstance(value, dict) and depth < 2:
                visit(value, depth + 1)  # EC2의 CreateLaunchTemplateRequest 같은 감싼 요청

    visit(detail.get("requestParameters") or {}, 0)
    return list(dict.fromkeys(v for v in found if v))


def matches_prefix(names: List[str], prefixes: List[str]) -> bool:
    """이름이나 그 마지막 '/' 조각이 prefix로 시작하는지. 'alias/clickops-key' 같은 이름도 잡는다."""
    return any(n.startswith(p) or n.rsplit("/", 1)[-1].startswith(p) for n in names for p in prefixes)


def _strings(obj, key: str = "", depth: int = 0) -> Iterator[Tuple[str, str]]:
    """(키, 문자열 값). 리스트 안의 값은 리스트를 담은 키로 돌려준다."""
    if depth > 8:
        return
    if isinstance(obj, str):
        yield key, obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _strings(v, str(k), depth + 1)
    elif isinstance(obj, list):
        for v in obj[:MAX_LIST]:
            yield from _strings(v, key, depth + 1)


def refs(detail: dict) -> Set[str]:
    """요청이 가리키는 값 (ID, ARN, 이름). 이름 없는 이벤트를 부모와 이어 줄 때 쓴다."""
    return {v for _, v in _strings(detail.get("requestParameters") or {})
            if 3 <= len(v) <= MAX_STRING and not v.replace(".", "").isdigit()}


def produced(detail: dict) -> Set[str]:
    """이 이벤트가 만든 리소스를 가리키는 값: 자기 이름 후보와 응답의 ID·ARN.

    응답에는 부모 ID(vpcId 등)도 다시 나오므로 요청에 있던 값은 뺀다.
    """
    values = set(name_candidates(detail))
    inputs = {v for _, v in _strings(detail.get("requestParameters") or {})}
    for key, v in _strings(detail.get("responseElements") or {}):
        # 계정 ID(ownerId 등)나 부모 ID로 엉뚱한 이벤트가 이어지지 않게 한다.
        if key.lower() == "requestid" or v.isdigit() or v in inputs:
            continue
        if _ARN.match(v) or _AWS_ID.match(v) or (key.endswith(("Id", "Arn", "ARN")) and any(c.isdigit() for c in v)):
            values.add(v)
    return values


def _trim(obj, depth: int = 0):
    if depth > 12:
        return "…"
    if isinstance(obj, dict):
        return {k: _trim(v, depth + 1) for k, v in obj.items() if str(k).lower() not in DROP_KEYS}
    if isinstance(obj, list):
        items = [_trim(v, depth + 1) for v in obj[:MAX_LIST]]
        return items + ([f"…({len(obj) - MAX_LIST}개 생략)"] if len(obj) > MAX_LIST else [])
    if isinstance(obj, str) and len(obj) > MAX_STRING:
        return obj[:MAX_STRING] + "…(잘림)"
    return obj


def trim_event(detail: dict) -> dict:
    """B로 보낼 만큼만 남긴 이벤트. 요청 ID·클라이언트 토큰은 빼고 긴 문자열은 자른다."""
    return {k: _trim(detail.get(k)) for k in TRIM_KEYS if k in detail}


def stub_event(detail: dict) -> dict:
    """크기 때문에 원본을 싣지 못한 이벤트. B가 Event history에서 eventID로 다시 찾는다."""
    out = {k: detail[k] for k in ("eventID", "eventTime", "eventSource", "eventName", "awsRegion") if k in detail}
    out["truncated"] = True
    return out


def stored_event(detail: dict) -> dict:
    trimmed = trim_event(detail)
    if len(json.dumps(trimmed, ensure_ascii=False).encode()) > MAX_STORED_EVENT_BYTES:
        return stub_event(detail)
    return trimmed
