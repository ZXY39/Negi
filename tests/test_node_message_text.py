"""Message prefix rendering and the notice-tail dedupe interaction."""

from __future__ import annotations

from main.runtime.append_notice_context import build_append_notice_tail_messages
from main.runtime.node_message_text import (
    notification_reply_id,
    render_node_message_text,
    strip_node_message_prefix,
)


class TestReplyId:
    def test_chatbox_wins_over_other_markers(self):
        row = {
            'source_node_id': 'node:p',
            'kind': 'chatbox_direct',
            'payload': {
                'reply_via': 'chatbox',
                'reply_session_short_id': 'abcd1234',
                'expects_reply': True,
            },
        }
        assert notification_reply_id(row) == 'chatbox'

    def test_cross_session_beats_node_and_frontdoor(self):
        row = {
            'source_node_id': 'node:p',
            'kind': 'frontdoor_notice',
            'payload': {'reply_session_short_id': 'a1b2c3d4', 'expects_reply': True},
        }
        assert notification_reply_id(row) == 'session:a1b2c3d4'

    def test_node_source_and_frontdoor_fallback(self):
        assert notification_reply_id(
            {'source_node_id': 'node:c', 'kind': 'child_final', 'payload': {}}
        ) == 'node:c'
        assert notification_reply_id(
            {'source_node_id': '', 'kind': 'frontdoor_notice', 'payload': {'expects_reply': True}}
        ) == 'frontdoor'

    def test_acceptance_verdict_and_legacy_rows_have_no_lane(self):
        assert notification_reply_id(
            {'source_node_id': 'node:v', 'kind': 'acceptance_verdict', 'payload': {}}
        ) == ''
        assert notification_reply_id({'source_node_id': '', 'kind': 'user_direct'}) == ''

    def test_ledger_dict_without_payload_uses_source_node(self):
        assert notification_reply_id(
            {'source_node_id': 'node:c', 'kind': 'child_final'}
        ) == 'node:c'


class TestPrefix:
    def test_parent_and_child_labels(self):
        parent = render_node_message_text(
            kind='parent_notice', source_node_id='node:p', message='do it'
        )
        child = render_node_message_text(
            kind='child_final', source_node_id='node:c', message='done'
        )
        assert parent == '来自父节点，ID是node:p，内容为：\ndo it'
        assert child == '来自子节点，ID是node:c，内容为：\ndone'

    def test_sibling_verifier_and_frontdoor_labels(self):
        assert render_node_message_text(
            kind='peer_notice', source_node_id='node:s', message='hi'
        ).startswith('来自同级节点')
        assert render_node_message_text(
            kind='acceptance_verdict', source_node_id='node:v', message='reject'
        ).startswith('来自验收节点')
        assert render_node_message_text(
            kind='frontdoor_notice', message='session'
        ) == '来自会话，内容为：\nsession'
        assert render_node_message_text(kind='user_direct', message='user') == (
            '来自用户，内容为：\nuser'
        )

    def test_system_relay_label_wins(self):
        assert render_node_message_text(
            kind='child_final', source_node_id='node:c', message='x', system_relay=True
        ).startswith('来自系统')

    def test_strip_round_trip(self):
        rendered = render_node_message_text(
            kind='child_progress', source_node_id='node:c', message='line1\nline2'
        )
        assert strip_node_message_prefix(rendered) == 'line1\nline2'

    def test_strip_does_not_eat_plain_text(self):
        assert strip_node_message_prefix('一行普通消息') == '一行普通消息'
        assert strip_node_message_prefix('来自父节点，但没有正文头') == '来自父节点，但没有正文头'


class TestSourceSession:
    def test_header_carries_the_sending_session_id(self):
        rendered = render_node_message_text(
            kind='frontdoor_notice',
            message='进度如何',
            source_session_short_id='3f9a1b2c',
        )
        assert rendered.startswith('来自会话，ID是3f9a1b2c，内容为：')
        # 形状不变：尾块去重与剥前缀仍认得这一行。
        assert strip_node_message_prefix(rendered) == '进度如何'

    def test_cross_session_tail_replaces_the_frontdoor_tail(self):
        rendered = render_node_message_text(
            kind='frontdoor_notice',
            message='进度如何',
            expects_reply=True,
            source_session_short_id='3f9a1b2c',
            reply_session_short_id='3f9a1b2c',
        )
        assert 'send_message(to="session:3f9a1b2c", content=...)' in rendered
        assert 'do not answer with to="frontdoor"' in rendered
        assert 'This message came from the front door' not in rendered

    def test_same_session_notice_keeps_the_frontdoor_tail(self):
        rendered = render_node_message_text(
            kind='frontdoor_notice',
            message='进度如何',
            expects_reply=True,
            source_session_short_id='3f9a1b2c',
        )
        assert 'This message came from the front door' in rendered
        assert 'session:3f9a1b2c' not in rendered

    def test_chatbox_lane_still_wins(self):
        rendered = render_node_message_text(
            kind='chatbox_direct',
            message='停一下',
            reply_via='chatbox',
            source_session_short_id='3f9a1b2c',
            reply_session_short_id='3f9a1b2c',
        )
        assert "Master's chat box" in rendered
        assert 'session:3f9a1b2c' not in rendered

    def test_mirrored_row_keeps_the_mirror_tail_only(self):
        rendered = render_node_message_text(
            kind='frontdoor_notice',
            message='把范围收窄',
            mirrored_from='notif:1',
        )
        assert 'runtime mirrored it into your mailbox' in rendered
        assert 'session:' not in rendered


def test_tail_window_does_not_duplicate_a_prefixed_visible_message():
    context = {
        'notice_records': [
            {
                'notification_id': 'notif:1',
                'source_node_id': 'node:c',
                'message': 'done',
                'received_at': '2026-10-25T00:00:00+00:00',
                'consumed_at': '2026-10-25T00:00:01+00:00',
                'merged_at': '2026-10-25T00:00:01+00:00',
            }
        ],
        'compression_segments': [],
    }
    visible = [
        render_node_message_text(kind='child_final', source_node_id='node:c', message='done')
    ]
    assert build_append_notice_tail_messages(context, visible_user_messages=visible) == []
