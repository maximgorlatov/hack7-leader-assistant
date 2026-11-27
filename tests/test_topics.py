import asyncio
import json
from types import SimpleNamespace

import pytest

from assistant.topics import EVENT_TOPICS, TOPIC_NAMES, Destination, Event, Topic, Workspace
from test_integrations import run_async


class Bot:
    def __init__(self):
        self.calls = []
        self.fail_creation = True
        self.fail_pin = True

    async def create_forum_topic(self, **kwargs):
        self.calls.append(('createForumTopic', kwargs))
        if kwargs['name'] == TOPIC_NAMES[Topic.DAY_PLAN] and self.fail_creation:
            raise OSError('network')
        await asyncio.sleep(0)
        return SimpleNamespace(message_thread_id=len(self.calls))

    async def send_message(self, **kwargs):
        self.calls.append(('sendMessage', kwargs))
        return SimpleNamespace(message_id=200)

    async def pin_chat_message(self, **kwargs):
        self.calls.append(('pinChatMessage', kwargs))
        return not self.fail_pin

    async def edit_message_text(self, **kwargs):
        self.calls.append(('editMessageText', kwargs))


def test_team_topic_is_created_once_across_bot_restarts(tmp_path):
    path = tmp_path / 'topics.json'
    topics = {name: i for i, (topic, name) in enumerate(TOPIC_NAMES.items(), 10) if topic != Topic.TEAM}
    path.write_text(json.dumps({'chat_id': -100123, 'topics': topics}))

    async def scenario():
        bot = Bot()
        workspace = Workspace.load(path)
        assert workspace.team is None
        concurrent = Workspace.load(path)
        await asyncio.gather(workspace.ensure_team(bot), concurrent.ensure_team(bot))
        restarted = Workspace.load(path)
        await restarted.ensure_team(bot)
        assert restarted.team == workspace.team == concurrent.team == Destination(-100123, 1)
        assert bot.calls == [('createForumTopic', {'chat_id': -100123, 'name': '👥 Команда'})]

        topics['👥 Команда'] = 123
        path.write_text(json.dumps({'chat_id': -100123, 'topics': topics}))
        existing = Workspace.load(path)
        await existing.ensure_team(bot)
        assert existing.team.thread_id == 123
        assert len(bot.calls) == 1

    run_async(scenario())


def test_topics_and_pinned_plan_resume_without_duplicates():
    events = []

    async def scenario():
        bot = Bot()
        workspace = Workspace(-100123)
        with pytest.raises(OSError, match='network'):
            await workspace.ensure_topics(bot, save=events.append)
        assert set(events[-1]['threads']) == {'mail', 'meetings'}

        bot.fail_creation = False
        workspace = Workspace(**events[-1])
        await workspace.ensure_topics(bot, save=events.append)
        assert set(EVENT_TOPICS) == set(Event)
        assert workspace.thread_id(Event.AUTONOMY_REPORT) == workspace.thread_id(Event.MAIL_APPROVAL) == 1
        assert workspace.thread_id(Event.ESCALATION) == workspace.thread_id(Event.ASSIGNEE_REPLY)
        assert set(workspace.threads) == {topic.value for topic in TOPIC_NAMES}

        with pytest.raises(RuntimeError, match='закрепление'):
            await workspace.upsert_plan(bot, 'План на сегодня', save=events.append)
        workspace = Workspace(**events[-1])
        bot.fail_pin = False
        assert await workspace.upsert_plan(bot, 'План на сегодня', save=events.append) == 200
        await workspace.upsert_plan(bot, 'Изменённый план', save=events.append)
        await workspace.upsert_plan(bot, 'Изменённый план', save=events.append)
        with pytest.raises(ValueError, match='одно сообщение'):
            await workspace.upsert_plan(bot, 'x' * 4097, save=events.append)
        assert bot.calls[7:] == [
            ('sendMessage', dict(chat_id=-100123, message_thread_id=4, text='План на сегодня', parse_mode=None)),
            ('pinChatMessage', dict(chat_id=-100123, message_id=200, disable_notification=True)),
            ('pinChatMessage', dict(chat_id=-100123, message_id=200, disable_notification=True)),
            ('editMessageText', dict(chat_id=-100123, message_id=200, text='Изменённый план', parse_mode=None)),
        ]

    # Wake the runner periodically on test sandboxes without a writable self-pipe.
    with asyncio.Runner() as runner:
        loop = runner.get_loop()

        def wake():
            loop.call_later(0.01, wake)

        wake()
        runner.run(scenario())
