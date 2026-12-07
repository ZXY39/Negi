"""节点回投会话的车道：来源标记、白名单、`session:` 前缀与落箱落点。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from g3ku.runtime import web_ceo_sessions as wcs
from g3ku.runtime.external_sessions import reset_external_session_registry
from g3ku.session.manager import SessionManager
from main.models import NodeRecord, TaskRecord, TaskNodeNotification
from main.service.runtime_service import MainRuntimeService

TASK = 'task:session-reply'
ROOT = 'node:root'
CHILD = 'node:child'
VERIFIER = 'node:verifier'
OWNER = 'web:ceo-aaaa1111bbbb'
ASKER = 'web:ceo-bbbb2222cccc'
STRANGER = 'web:ceo-cccc3333dddd'
STAMP = '2026-12-07T00:00:00+08:00'


@pytest.fixture()
def service(tmp_path, monkeypatch):
    monkeypatch.setattr(wcs, 'workspace_path', lambda: tmp_path)
    reset_external_session_registry()
    manager = SessionManager(tmp_path)
    for key in (OWNER, ASKER, STRANGER):
        session = manager.get_or_create(key)
        session.messages.append({'role': 'user', 'content': '一句', 'timestamp': STAMP})
        manager.save(session)
    instance = MainRuntimeService(
        chat_backend=SimpleNamespace(),
        workspace_root=tmp_path,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
        execution_mode='worker',
    )
    instance.store.upsert_task(
        TaskRecord(
            task_id=TASK,
            session_id=OWNER,
            title='t',
            user_request='u',
            root_node_id=ROOT,
            created_at=STAMP,
            updated_at=STAMP,
        )
    )
    instance.store.upsert_node(_node(ROOT))
    instance.store.upsert_node(_node(CHILD, parent=ROOT, depth=1))
    instance.store.upsert_node(
        _node(VERIFIER, parent=ROOT, depth=1, node_kind='acceptance')
    )
    yield instance
    instance.store.close()
    reset_external_session_registry()


def _node(node_id: str, *, parent: str | None = None, depth: int = 0, node_kind: str = 'execution') -> NodeRecord:
    return NodeRecord(
        node_id=node_id,
        task_id=TASK,
        parent_node_id=parent,
        root_node_id=ROOT,
        depth=depth,
        node_kind=node_kind,
        goal=node_id,
        prompt='p',
        created_at=STAMP,
        updated_at=STAMP,
    )


def _ask_from_session(service: MainRuntimeService, session_key: str, node_id: str = ROOT) -> None:
    """伪造一条已落箱的前门来信（盖上发信会话），让该会话进入白名单。"""
    service.store.upsert_task_node_notification(
        TaskNodeNotification(
            notification_id=f'notif:{session_key}',
            task_id=TASK,
            node_id=node_id,
            epoch_id='epoch:1',
            message='进度如何',
            status='delivered',
            created_at=STAMP,
            delivered_at=STAMP,
            kind='frontdoor_notice',
            priority='high',
            payload={'source_session_key': session_key},
        )
    )


def _send(service: MainRuntimeService, sender: str, to: str, content: str = '答'):
    return asyncio.run(
        service._deliver_node_message_from_node(
            task_id=TASK,
            sender_node_id=sender,
            to=to,
            content=content,
        )
    )


class TestSourceSessionStamping:
    def test_worker_field_whitelist_carries_the_source_session(self):
        from main.service.runtime_service import _WORKER_NODE_MESSAGE_FIELDS

        # web 角色经 worker 投递时按这张表裁字段：漏了这一项来源会被静默丢掉。
        assert 'source_session_key' in _WORKER_NODE_MESSAGE_FIELDS

    @pytest.mark.asyncio
    async def test_cross_session_notice_asks_for_the_session_id(self, service, monkeypatch):
        monkeypatch.setattr(service, 'wake_node_on_message', _no_wake)
        await service.deliver_node_message(
            task_id=TASK,
            target_node_id=ROOT,
            message='进度如何',
            origin='frontdoor',
            expects_reply=True,
            source_session_key=ASKER,
        )
        stored = list(service.store.list_task_node_notifications(TASK, ROOT) or [])[-1]
        assert stored.payload['source_session_key'] == ASKER
        assert stored.payload['source_session_short_id'] == service.session_short_id(ASKER)
        assert stored.payload['reply_session_short_id'] == service.session_short_id(ASKER)

    @pytest.mark.asyncio
    async def test_owner_session_notice_keeps_frontdoor_reply(self, service, monkeypatch):
        monkeypatch.setattr(service, 'wake_node_on_message', _no_wake)
        await service.deliver_node_message(
            task_id=TASK,
            target_node_id=ROOT,
            message='进度如何',
            origin='frontdoor',
            expects_reply=True,
            source_session_key=OWNER,
        )
        stored = list(service.store.list_task_node_notifications(TASK, ROOT) or [])[-1]
        assert stored.payload['source_session_key'] == OWNER
        assert 'reply_session_short_id' not in stored.payload

    @pytest.mark.asyncio
    async def test_mirrored_row_gets_no_reply_address(self, service, monkeypatch):
        monkeypatch.setattr(service, 'wake_node_on_message', _no_wake)
        await service.deliver_node_message(
            task_id=TASK,
            target_node_id=VERIFIER,
            message='把范围收窄',
            origin='frontdoor',
            source_session_key=ASKER,
            mirror_of='notif:origin',
            wake=False,
        )
        stored = list(service.store.list_task_node_notifications(TASK, VERIFIER) or [])[-1]
        assert stored.payload['mirrored_from'] == 'notif:origin'
        assert 'reply_session_short_id' not in stored.payload

    @pytest.mark.asyncio
    async def test_frontdoor_targets_pass_the_sending_session(self, service, monkeypatch):
        captured: list[dict] = []

        async def capture(**payload):
            captured.append(payload)
            return {'status': 'delivered', 'message_id': 'notif:1'}

        monkeypatch.setattr(service, 'deliver_control_node_message', capture)
        await service._deliver_frontdoor_node_target(
            session_id=OWNER, target=ROOT, node=service.store.get_node(ROOT), content='hi', ref=''
        )
        await service._deliver_frontdoor_task_target(
            session_id=ASKER,
            target=TASK,
            task=service.store.get_task(TASK),
            content='hi',
            ref='',
        )
        assert [item['source_session_key'] for item in captured] == [OWNER, ASKER]

    @pytest.mark.asyncio
    async def test_cross_session_question_renders_the_session_reply_tail(self, service, monkeypatch):
        from main.runtime.node_runner import _notification_rendered_text

        monkeypatch.setattr(service, 'wake_node_on_message', _no_wake)
        await service.deliver_frontdoor_node_message(
            session_id=ASKER, to=TASK, content='进度如何'
        )
        row = list(service.store.list_task_node_notifications(TASK, ROOT) or [])[-1]
        text = _notification_rendered_text(row)
        short = service.session_short_id(ASKER)
        assert text.startswith(f'来自会话，ID是{short}，内容为：')
        assert f'send_message(to="session:{short}", content=...)' in text
        assert 'do not answer with to="frontdoor"' in text
        assert 'send_message(to="frontdoor", content=...)' not in text

    @pytest.mark.asyncio
    async def test_owner_session_question_still_answers_frontdoor(self, service, monkeypatch):
        from main.runtime.node_runner import _notification_rendered_text

        monkeypatch.setattr(service, 'wake_node_on_message', _no_wake)
        await service.deliver_frontdoor_node_message(
            session_id=OWNER, to=ROOT, content='进度如何'
        )
        row = list(service.store.list_task_node_notifications(TASK, ROOT) or [])[-1]
        text = _notification_rendered_text(row)
        assert 'send_message(to="frontdoor", content=...)' in text
        assert 'session:' not in text


class TestNodeToSession:
    def test_owner_session_is_always_reachable(self, service):
        result = _send(service, CHILD, f'session:{service.session_short_id(OWNER)}')
        assert result['ok'] is True, result
        item = result['results'][0]
        assert item['status'] == 'delivered'
        assert item['wake'] == 'session_inbox'
        rows = list(service.store.list_frontdoor_node_messages(OWNER) or [])
        assert [row.source_node_id for row in rows] == [CHILD]
        assert rows[0].task_id == TASK

    def test_session_that_asked_is_reachable(self, service):
        _ask_from_session(service, ASKER)
        result = _send(service, CHILD, f'session:{service.session_short_id(ASKER)}')
        assert result['ok'] is True, result
        assert len(service.store.list_frontdoor_node_messages(ASKER) or []) == 1

    def test_session_that_never_asked_is_refused(self, service):
        result = _send(service, CHILD, f'session:{service.session_short_id(STRANGER)}')
        assert result['ok'] is False
        assert result['results'][0]['reason'] == 'session_not_reachable'
        assert list(service.store.list_frontdoor_node_messages(STRANGER) or []) == []

    def test_unknown_session_id_is_missing(self, service):
        result = _send(service, CHILD, 'session:deadbeef')
        assert result['results'][0]['reason'] == 'session_missing'

    def test_internal_session_is_not_linkable(self, service):
        result = _send(service, CHILD, 'session:internal:persona_photo')
        assert result['results'][0]['reason'] == 'session_not_linkable'

    def test_bare_id_is_still_a_node(self, service):
        result = _send(service, ROOT, service.session_short_id(OWNER), content='裸 id')
        assert result['ok'] is False
        assert result['results'][0]['reason'] == 'target_not_in_task'
        assert list(service.store.list_frontdoor_node_messages(OWNER) or []) == []

    def test_acceptance_node_cannot_message_a_session(self, service):
        result = _send(service, VERIFIER, f'session:{service.session_short_id(OWNER)}')
        assert result['ok'] is False
        assert result['results'][0]['reason'] == 'acceptance_node_not_messageable'

    def test_legal_targets_list_reachable_sessions(self, service):
        _ask_from_session(service, ASKER)
        result = _send(service, CHILD, f'session:{service.session_short_id(STRANGER)}')
        targets = result['legal_targets']
        assert f'session:{service.session_short_id(OWNER)}' in targets
        assert f'session:{service.session_short_id(ASKER)}' in targets

    def test_replyable_keys_fail_closed_to_the_owner(self, service, monkeypatch):
        monkeypatch.setattr(
            service.store,
            'list_task_source_session_keys',
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError('boom')),
        )
        assert service._node_replyable_session_keys(TASK) == [OWNER]


class TestReceivingSession:
    def test_scanner_marks_a_foreign_task_for_the_recipient(self, service):
        from g3ku.heartbeat.frontdoor_message_scanner import FrontdoorMessageScanner

        _ask_from_session(service, ASKER)
        _send(service, CHILD, f'session:{service.session_short_id(ASKER)}')
        _send(service, CHILD, f'session:{service.session_short_id(OWNER)}', content='给归属会话')
        enqueued: list[tuple[str, dict]] = []
        scanner = FrontdoorMessageScanner(
            main_task_service=service,
            heartbeat=SimpleNamespace(
                enqueue_frontdoor_node_message_payload=lambda session_id, payload: enqueued.append(
                    (session_id, payload)
                )
                or True
            ),
        )
        assert asyncio.run(scanner.scan_once()) == 2
        by_session = {session_id: payload for session_id, payload in enqueued}
        assert by_session[ASKER]['owner_short_id'] == service.session_short_id(OWNER)
        assert by_session[OWNER]['owner_short_id'] == ''

    def test_foreign_task_line_replaces_the_reply_hint(self):
        from g3ku.heartbeat.prompt_lane import _frontdoor_node_message_lines

        lines = _frontdoor_node_message_lines(
            {
                'task_id': TASK,
                'task_title': 't',
                'source_node_id': CHILD,
                'source_goal': 'child',
                'content': '做完了',
                'ref': '',
                'owner_short_id': 'aaaa1111',
            },
            [],
            output_inline_limit=4000,
            externalizer=None,
        )
        text = '\n'.join(lines)
        assert 'belongs to another session (aaaa1111)' in text
        assert f'send_message(to="{CHILD}"' not in text


async def _no_wake(*, task_id: str, node_id: str, allow_pause_clear: bool = False) -> str:
    return 'resumed'
