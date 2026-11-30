"""user 줄의 message.content 가 블록 목록일 때도 사람 입력을 살리는지 검증한다.

Orca / Claude 데스크톱 앱(promptSource "sdk")은 입력을 문자열이 아니라
[{"type": "text", "text": ...}] 목록으로 기록한다. 예전 파서는 문자열만 인정해서
그 세션의 user 턴이 전부 버려졌고, 자동 체크포인트가 영구히 후보에서 빠졌다.
"""

import json

from core.memory.transcript_capture import (
    _is_human_prompt,
    _user_text,
    extract_turn,
    extract_turn_records,
    extract_turns,
)


def _user(content, **extra):
    obj = {"type": "user", "uuid": "u-1", "sessionId": "s-1", "timestamp": "2026-11-20T01:02:03.000Z",
           "cwd": "C:/work", "message": {"role": "user", "content": content}}
    obj.update(extra)
    return json.dumps(obj, ensure_ascii=False)


def test_sdk_list_text_is_kept():
    line = _user([{"type": "text", "text": "안녕, 오늘 작업 이어서 하자"}], promptSource="sdk")
    assert extract_turn(line) == ("user", "안녕, 오늘 작업 이어서 하자")


def test_list_with_image_keeps_only_text_blocks():
    line = _user([
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}},
        {"type": "text", "text": "이 화면 봐줘"},
        {"type": "document", "source": {"type": "base64", "data": "BBBB"}},
    ], promptSource="sdk")
    assert extract_turn(line) == ("user", "이 화면 봐줘")


def test_multiple_text_blocks_are_joined_with_newline():
    line = _user([{"type": "text", "text": "첫 줄"}, {"type": "text", "text": "둘째 줄"}], promptSource="sdk")
    assert extract_turn(line) == ("user", "첫 줄\n둘째 줄")


def test_list_with_tool_result_is_dropped():
    line = _user([
        {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
        {"type": "text", "text": "툴 응답 옆에 붙은 텍스트"},
    ], promptSource="sdk")
    assert extract_turn(line) is None


def test_image_only_list_has_no_text_and_is_dropped():
    line = _user([{"type": "image", "source": {"type": "base64", "data": "AAAA"}}], promptSource="sdk")
    assert extract_turn(line) is None


def test_is_meta_list_is_dropped():
    line = _user([{"type": "text", "text": "<system-reminder>x</system-reminder>"}],
                 isMeta=True, promptSource="sdk")
    assert extract_turn(line) is None


def test_system_injected_block_is_excluded_but_human_block_stays():
    line = _user([
        {"type": "text", "text": "[Request interrupted by user]"},
        {"type": "text", "text": "계속 진행해"},
    ], promptSource="sdk")
    assert extract_turn(line) == ("user", "계속 진행해")
    only_injected = _user([{"type": "text", "text": "[Request interrupted by user]"}], promptSource="sdk")
    assert extract_turn(only_injected) is None


def test_task_notification_string_is_dropped():
    line = _user("<task-notification>done</task-notification>",
                 origin={"kind": "task-notification"})
    assert extract_turn(line) is None


def test_typed_string_still_works():
    line = _user("그냥 친 글자", promptSource="typed", origin={"kind": "human"})
    assert extract_turn(line) == ("user", "그냥 친 글자")


def test_sdk_string_without_origin_still_works():
    assert extract_turn(_user("말풍선 입력", promptSource="sdk")) == ("user", "말풍선 입력")


def test_sidechain_list_is_dropped():
    line = _user([{"type": "text", "text": "서브에이전트"}], promptSource="sdk", isSidechain=True)
    assert extract_turn(line) is None


def test_no_prompt_source_and_no_origin_is_dropped():
    assert extract_turn(_user([{"type": "text", "text": "hook 주입"}])) is None


def test_is_human_prompt_accepts_normalized_text_and_survives_lists():
    # 예전에는 목록 content 에 .lstrip() 을 걸다 AttributeError 로 터졌다.
    obj = {"promptSource": "sdk", "message": {"content": [{"type": "text", "text": "hi"}]}}
    assert _is_human_prompt(obj) is True
    assert _is_human_prompt(obj, "hi") is True
    assert _is_human_prompt(obj, "[Request interrupted by user]") is False


def test_user_text_normalizer():
    assert _user_text("  abc  ") == "abc"
    assert _user_text("   ") is None
    assert _user_text(None) is None
    assert _user_text([]) is None
    assert _user_text([{"type": "text", "text": " a "}, {"type": "tool_use", "id": "x"}]) == "a"


def test_records_carry_uuid_ts_cwd_for_list_content():
    lines = [
        _user([{"type": "text", "text": "목록 입력"}], promptSource="sdk"),
        json.dumps({"type": "assistant", "uuid": "a-1", "sessionId": "s-1",
                    "timestamp": "2026-11-20T01:02:04.000Z", "cwd": "C:/work",
                    "message": {"content": [{"type": "text", "text": "응답"}]}}),
    ]
    records = extract_turn_records(lines)
    assert [(r["role"], r["text"], r["uuid"]) for r in records] == [
        ("user", "목록 입력", "u-1"), ("assistant", "응답", "a-1")]
    assert records[0]["cwd"] == "C:/work" and records[0]["session_uuid"] == "s-1"
    assert extract_turns(lines) == [("user", "목록 입력"), ("assistant", "응답")]
