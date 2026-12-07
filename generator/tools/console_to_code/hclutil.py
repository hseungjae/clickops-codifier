"""HCL을 다루는 작은 도구들. 완전한 파서가 아니라 생성된 코드를 점검할 정도만 한다."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

RESOURCE_HEADER = re.compile(r'^\s*resource\s+"([^"]+)"\s+"([^"]+)"\s*\{')
TOP_LEVEL_KEY = re.compile(r'^\s*([A-Za-z_][A-Za-z0-9_-]*)\s*(=|\{)')
HEREDOC_START = re.compile(r'<<-?\s*([A-Za-z_][A-Za-z0-9_]*)\s*$')

# 생성된 코드에 하드코딩된 AWS ID와 ARN을 찾는다 (다른 리소스 참조로 바꿀 후보).
AWS_ID = re.compile(
    r'"((?:vpc|subnet|sg|igw|nat|rtb|eni|vpce|pl|i|ami|vol|snap|eipalloc|tgw-attach|tgw|acl|lt)'
    r'-[0-9a-f]{8,17})"')
ARN = re.compile(r'"(arn:aws[a-z-]*:[^"\s]+)"')


def hcl_string(value: str) -> str:
    """파이썬 문자열 → HCL 문자열 리터럴 (보간 문법은 이스케이프)."""
    return json.dumps(value).replace("${", "$${").replace("%{", "%%{")


def tf_name(hint: str, tf_type: str, taken: Set[str]) -> str:
    """name_hint로 Terraform 리소스 이름을 짓는다. taken에 주소를 추가하고 이름을 돌려준다."""
    base = re.sub(r"[^a-z0-9]+", "_", hint.lower()).strip("_")
    if not base:
        base = tf_type.split("_", 1)[-1]
    if base[0].isdigit():
        base = f"r_{base}"
    base = base[:60].rstrip("_")
    name, i = base, 2
    while f"{tf_type}.{name}" in taken:
        name = f"{base}_{i}"
        i += 1
    taken.add(f"{tf_type}.{name}")
    return name


def import_blocks(pairs: Iterable[Tuple[str, str]]) -> str:
    """(주소, import ID) 목록 → import 블록들."""
    return "\n".join(
        f"import {{\n  to = {address}\n  id = {hcl_string(import_id)}\n}}\n"
        for address, import_id in pairs)


def _scan_line(line: str, depth: int) -> Tuple[int, Optional[str]]:
    """한 줄을 읽고 괄호 깊이와 (시작됐다면) heredoc 종료 표시를 돌려준다."""
    in_string = False
    i = 0
    while i < len(line):
        c = line[i]
        if in_string:
            if c == "\\":
                i += 2
                continue
            if c == '"':
                in_string = False
        elif c == '"':
            in_string = True
        elif c == "#" or line.startswith("//", i):
            break
        elif line.startswith("<<", i):
            m = HEREDOC_START.match(line[i:])
            if m:
                return depth, m.group(1)
        elif c in "{[(":
            depth += 1
        elif c in "}])":
            depth = max(0, depth - 1)
        i += 1
    return depth, None


def top_level_arguments(hcl: str) -> Dict[str, Set[str]]:
    """resource 블록마다 바로 아래 단계의 인자·블록 이름을 모은다. {"aws_x.name": {...}}"""
    result: Dict[str, Set[str]] = {}
    current: Optional[str] = None
    depth = 0
    heredoc: Optional[str] = None
    for line in hcl.splitlines():
        if heredoc:
            if line.strip() == heredoc:
                heredoc = None
            continue
        if depth == 0:
            m = RESOURCE_HEADER.match(line)
            current = f"{m.group(1)}.{m.group(2)}" if m else None
            if current:
                result.setdefault(current, set())
        elif depth == 1 and current:
            m = TOP_LEVEL_KEY.match(line)
            if m:
                result[current].add(m.group(1))
        depth, heredoc = _scan_line(line, depth)
    return result


def resource_addresses(hcl: str) -> List[str]:
    return list(top_level_arguments(hcl))


def existing_addresses(root: Path) -> Set[str]:
    taken: Set[str] = set()
    for path in sorted(root.glob("*.tf")):
        taken.update(resource_addresses(path.read_text()))
    return taken


def literal_ids(hcl: str) -> Set[str]:
    return set(AWS_ID.findall(hcl)) | set(ARN.findall(hcl))


def _instance_address(res: dict, inst: dict) -> str:
    address = f"{res['type']}.{res['name']}"
    if res.get("module"):
        address = f"{res['module']}.{address}"
    if "index_key" in inst:
        address += f"[{json.dumps(inst['index_key'])}]"
    return address


def address_index(state: dict, wanted: Set[str]) -> Dict[str, List[str]]:
    """tfstate 하나에서 wanted에 있는 ID·ARN을 가진 리소스 주소를 찾는다. {id: [주소]}"""
    found: Dict[str, List[str]] = {}
    for res in state.get("resources", []):
        if res.get("mode") != "managed":
            continue
        for inst in res.get("instances", []):
            attrs = inst.get("attributes") or {}
            for field in ("id", "arn"):
                value = attrs.get(field)
                if isinstance(value, str) and value in wanted:
                    found.setdefault(value, []).append(_instance_address(res, inst))
    return found
