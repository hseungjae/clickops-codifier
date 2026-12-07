# 1일차: 무엇을 지원할지 데이터로 정하기

## 지난 90일 콘솔 변경 집계

Athena로 집계한다 (CloudTrail 테이블 구성에 따라 컬럼명 조정).

```sql
SELECT eventsource, eventname, count(*) AS cnt
FROM cloudtrail_logs
WHERE sessioncredentialfromconsole = 'true'
  AND readonly = 'false'
  AND eventtime > to_iso8601(current_timestamp - interval '90' day)
GROUP BY 1, 2 ORDER BY cnt DESC LIMIT 30;
```

결과를 보고 `src/detector/mapping.py`의 `HANDLERS`에 넣을 이벤트를 정한다.

## 실제 CloudTrail 레코드 확인

같은 날 샌드박스에서 보안 그룹을 하나 만들어 보고 실제 CloudTrail 레코드를 확인하세요.
특히 `sessionCredentialFromConsole` 값이 `"true"` 문자열로 오는지 봐야 EventBridge 규칙이 맞습니다.
