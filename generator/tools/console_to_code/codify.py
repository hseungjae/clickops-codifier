#!/usr/bin/env python3
"""콘솔 변경 이벤트 하나를 Terraform 코드로 바꾸고 plan으로 검증한다.

    python tools/console_to_code/codify.py --change change.json --out result.json

result.json의 status:
  ok           plan이 '전부 import, 변경 없음'이고 lint도 통과 → 일반 PR
  needs_human  자동으로 끝내지 못함 → draft PR로 사람에게 넘김
  skipped      처리할 리소스가 없음 (이미 코드로 관리 중)
  failed       코드를 만들지 못함 → PR 없이 Slack으로만 알림

이 스크립트는 plan까지만 돌린다. apply는 머지 후 기존 파이프라인이 한다.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cleanup as llm  # noqa: E402
import hclutil  # noqa: E402
import verify  # noqa: E402

MAX_ATTEMPTS = int(os.environ.get("CONSOLE_TO_CODE_MAX_ATTEMPTS", "3"))
ROOT_PREFIX = os.environ.get("CONSOLE_TO_CODE_ROOT", "imported")
PLAN_ARGS = ["plan", "-input=false", "-lock=false", "-no-color", "-out=tfplan"]
EXCERPT_CHARS = 6000
SAMPLE_CHARS = 4000

BACKEND_TEMPLATE = """\
# console-to-code가 만든 루트 모듈. 콘솔에서 만든 리소스를 가져와 두는 곳입니다.
terraform {{
  required_version = ">= 1.5"

  backend "s3" {{
    bucket = {bucket}
    key    = {key}
    region = {state_region}
    {lock}
  }}

  required_providers {{
    aws = {{
      source  = "hashicorp/aws"
      version = ">= 5.0"
    }}
  }}
}}

provider "aws" {{
  region              = {provider_region}
  allowed_account_ids = [{account}]
}}
"""


class Failed(Exception):
    """코드를 만들지 못한 경우. PR 없이 Slack으로만 알린다."""


@dataclass
class Candidate:
    hcl: str
    problems: List[str]
    source: str  # raw | llm
    notes: List[str] = field(default_factory=list)


def terraform(args: List[str], cwd: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "TF_IN_AUTOMATION": "1", "TF_INPUT": "0"}
    return subprocess.run(["terraform", *args], cwd=cwd, env=env, capture_output=True, text=True)


def tail(text: str, limit: int = EXCERPT_CHARS) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else "…" + text[-limit:]


def state_key(account: str, scope: str) -> str:
    return f"{ROOT_PREFIX}/{account}/{scope}/terraform.tfstate"


def ensure_root(root: Path, account: str, scope: str) -> None:
    """계정·범위마다 루트 모듈 하나. 처음이면 backend와 provider를 만든다."""
    if (root / "backend.tf").exists():
        return
    root.mkdir(parents=True, exist_ok=True)
    lock_table = os.environ.get("STATE_LOCK_TABLE")
    lock = f"dynamodb_table = {hclutil.hcl_string(lock_table)}" if lock_table else "use_lockfile = true"
    (root / "backend.tf").write_text(BACKEND_TEMPLATE.format(
        bucket=hclutil.hcl_string(os.environ["STATE_BUCKET"]),
        key=hclutil.hcl_string(state_key(account, scope)),
        state_region=hclutil.hcl_string(os.environ.get("STATE_BUCKET_REGION", "ap-northeast-2")),
        lock=lock,
        provider_region=hclutil.hcl_string("us-east-1" if scope == "global" else scope),
        account=hclutil.hcl_string(account),
    ))


def plan_problems(root: Path, expected: Set[str],
                  proc: subprocess.CompletedProcess) -> Tuple[List[str], Optional[dict]]:
    if proc.returncode != 0:
        return [f"terraform plan 실패:\n{tail(proc.stderr or proc.stdout)}"], None
    shown = terraform(["show", "-json", "tfplan"], root)
    if shown.returncode != 0:
        return [f"terraform show 실패:\n{tail(shown.stderr)}"], None
    plan = json.loads(shown.stdout)
    problems = verify.check_plan(plan, expected)
    if problems:
        human = terraform(["show", "-no-color", "tfplan"], root).stdout
        problems.append(f"plan 출력:\n{tail(human)}")
    return problems, plan


def evaluate(root: Path, gen_file: Path, expected: Set[str], hcl: str) -> Tuple[List[str], str]:
    gen_file.write_text(hcl.rstrip() + "\n")
    terraform(["fmt", gen_file.name], root)
    formatted = gen_file.read_text()
    problems = verify.lint(formatted, expected)
    problems += plan_problems(root, expected, terraform(PLAN_ARGS, root))[0]
    return problems, formatted


def lookup_references(hcl: str, account: str, scope: str) -> Tuple[Dict[str, str], Dict[str, List[str]]]:
    """생성된 코드의 하드코딩 ID가 어느 state의 어떤 리소스인지 찾는다. 못 읽으면 빈 값."""
    wanted = hclutil.literal_ids(hcl)
    bucket = os.environ.get("STATE_BUCKET")
    if not wanted or not bucket:
        return {}, {}
    same_root: Dict[str, str] = {}
    other_roots: Dict[str, List[str]] = {}
    own_key = state_key(account, scope)
    try:
        import boto3  # type: ignore

        s3 = boto3.client("s3", region_name=os.environ.get("STATE_BUCKET_REGION", "ap-northeast-2"))
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                if not key.endswith(".tfstate"):
                    continue
                state = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
                for rid, addresses in hclutil.address_index(state, wanted).items():
                    if key == own_key:
                        same_root.update({address: rid for address in addresses})
                    else:
                        other_roots.setdefault(rid, []).extend(f"{key}: {a}" for a in addresses)
    except Exception as e:  # 참조 정보는 있으면 좋은 것. 없어도 진행한다.
        print(f"::warning::state 버킷을 읽지 못해 참조 정보 없이 진행합니다: {e}")
        return {}, {}
    return same_root, other_roots


def style_sample(repo_root: Path, root: Path, own_files: Set[str]) -> Optional[str]:
    configured = os.environ.get("CONSOLE_TO_CODE_STYLE_SAMPLE")
    candidates = [repo_root / configured] if configured else []
    candidates += [p for p in sorted(root.glob("*.tf")) if p.name not in own_files | {"backend.tf"}]
    for path in candidates:
        if path.is_file():
            return path.read_text()[:SAMPLE_CHARS]
    return None


def codify(change: dict, repo_root: Path, result: dict) -> None:
    todo = [r for r in change["resources"] if not r.get("managed")]
    if not todo:
        result["status"] = "skipped"
        return

    account, scope, stem = change["account"], change["region"], change["change_id"]
    if not re.fullmatch(r"\d{12}", account) or not re.fullmatch(r"[a-z0-9-]+", scope):
        raise Failed(f"계정 또는 범위 값이 올바르지 않음: {account} / {scope}")
    if not re.fullmatch(r"chg-\d{8}-\d{6}-[0-9a-f]{6}", stem):
        raise Failed(f"change_id 형식이 올바르지 않음: {stem}")

    root = repo_root / ROOT_PREFIX / account / scope
    ensure_root(root, account, scope)
    result["root"] = str(root.relative_to(repo_root))

    # 주소 정하기: name_hint로 이름을 짓고, 루트에 이미 있는 이름과 겹치지 않게 한다.
    taken = hclutil.existing_addresses(root)
    imports: Dict[str, str] = {}
    for r in todo:
        name = hclutil.tf_name(r.get("name_hint") or r["import_id"], r["tf_type"], taken)
        imports[f"{r['tf_type']}.{name}"] = r["import_id"]
    expected = set(imports)
    result["resources"] = [{"address": a, "import_id": i} for a, i in imports.items()]

    import_file = root / f"{stem}_imports.tf"
    gen_file = root / f"{stem}.tf"
    result["file"] = str(gen_file.relative_to(repo_root))
    import_file.write_text(hclutil.import_blocks(imports.items()))

    init = terraform(["init", "-input=false", "-no-color"], root)
    if init.returncode != 0:
        import_file.unlink()
        raise Failed(f"terraform init 실패:\n{tail(init.stderr)}")

    # 1) Terraform이 만든 원본 코드. 설정이 틀려도 파일은 써 준다.
    gen = terraform([*PLAN_ARGS, f"-generate-config-out={gen_file.name}"], root)
    if not gen_file.exists():
        import_file.unlink()
        raise Failed(f"generate-config-out이 코드를 만들지 못함:\n{tail(gen.stderr or gen.stdout)}")
    raw_hcl = gen_file.read_text()
    best = Candidate(raw_hcl, verify.lint(raw_hcl, expected) + plan_problems(root, expected, gen)[0], "raw")

    # 2) LLM 정리 → plan·lint 검증 → 문제를 돌려주며 재시도
    if llm.enabled():
        same_root, other_roots = lookup_references(raw_hcl, account, scope)
        context = llm.build_context(raw_hcl, imports, same_root, other_roots,
                                    style_sample(repo_root, root, {gen_file.name, import_file.name}))
        previous: Optional[str] = None
        problems = best.problems
        for attempt in range(1, MAX_ATTEMPTS + 1):
            result["attempts"] = attempt
            try:
                out = llm.cleanup(context, previous, problems)
            except llm.CleanupError as e:
                result["warnings"].append(f"자동 정리 {attempt}회차 실패: {e}")
                break
            problems, hcl = evaluate(root, gen_file, expected, out["hcl"])
            candidate = Candidate(hcl, problems, "llm", out["notes"])
            if len(candidate.problems) <= len(best.problems):
                best = candidate
            if not problems:
                break
            previous = hcl
    else:
        result["warnings"].append("LLM 정리를 건너뜀 (API 키 없음 또는 CONSOLE_TO_CODE_LLM=off)")

    # 3) import 블록과 리소스를 한 파일로 합치고 최종 검증한다.
    import_file.unlink()
    gen_file.write_text(
        f"# console-to-code {stem} ({change['detected_at']})\n"
        "# 콘솔에서 만든 리소스를 가져옵니다. apply 후 import 블록은 지워도 되고 기록으로 둬도 됩니다.\n\n"
        + hclutil.import_blocks(imports.items()) + "\n" + best.hcl.strip() + "\n")
    terraform(["fmt", gen_file.name], root)
    problems = verify.lint(gen_file.read_text(), expected)
    plan_issues, plan = plan_problems(root, expected, terraform(PLAN_ARGS, root))
    problems += plan_issues
    (root / "tfplan").unlink(missing_ok=True)

    result.update(
        status="ok" if not problems else "needs_human",
        source=best.source,
        notes=best.notes,
        problems=problems,
        plan_summary=verify.summarize(plan) if plan else None,
    )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--change", required=True, help="계약 형식의 변경 이벤트 JSON 파일")
    parser.add_argument("--out", required=True, help="결과를 쓸 JSON 파일")
    parser.add_argument("--repo-root", default=".", help="인프라 레포 루트")
    args = parser.parse_args(argv)

    change = json.loads(Path(args.change).read_text())
    result: dict = {"change_id": change.get("change_id"), "status": "failed", "resources": [],
                    "notes": [], "problems": [], "warnings": [], "attempts": 0}
    try:
        codify(change, Path(args.repo_root).resolve(), result)
    except Failed as e:
        result["status"] = "failed"
        result["problems"].append(str(e))
    except Exception as e:
        result["status"] = "failed"
        result["problems"].append(f"예상하지 못한 오류: {e!r}")
        raise
    finally:
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2))
        print(json.dumps({k: result.get(k) for k in ("change_id", "status", "attempts")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
