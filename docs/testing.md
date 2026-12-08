# 테스트

## 로컬 (AWS·Terraform·API 없이)

```bash
python3 -m unittest discover -s tests
```

`tests/test_detector.py`는 감지기, `tests/test_generator.py`는 코드 생성기(`imported/` 모드),
`tests/test_module_mode.py`는 모듈 모드를 봅니다.
코드 생성기 테스트는 terraform을 가짜로 바꿔 끼워서 생성 → 정리 → 검증 → 재시도 → 합치기 흐름만 확인합니다.
설정 파일(TOML)을 읽는 테스트 하나는 Python 3.11 이상에서만 돌고, 그 아래에서는 건너뜁니다.

## 워크플로만 따로 (A 없이)

인프라 레포의 Actions에서 `console-to-code`를 수동 실행하고,
[`contract/example-change.json`](../contract/example-change.json)의 ID를 샌드박스에 실제로 있는 리소스로 바꿔 넣으세요.

## 전체 연결

샌드박스 콘솔에서 보안 그룹을 만들고 인바운드 규칙을 추가한 뒤 5분 안에 PR과 DM이 오는지 확인합니다.

지원하지 않는 콘솔 변경은 collector 로그에 `"unsupported": true`로 남으니 Logs Insights로 모아 보세요.
