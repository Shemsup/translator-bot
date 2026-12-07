import base64
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import translator_bot as bot
from ops.activity_monitor import ActivityState, WINDOW_SECONDS, observe_window


class InlineThread:
    def __init__(self, target, args):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


class ActivityMonitorTest(unittest.TestCase):
    def test_coalesces_reopens_and_preserves_unacknowledged_notification(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'activity.sqlite'
            clock = [1000]
            state = ActivityState(path, lambda: clock[0])
            self.assertIsNone(state.snapshot())
            self.assertFalse(path.exists())
            first = state.begin()
            self.assertEqual(first,state.begin())
            state.finish(first,failed=True)
            restart = ActivityState(path,lambda:clock[0])
            self.assertEqual(restart.snapshot()['processing'],1)
            self.assertEqual(restart.snapshot()['failures'],1)
            self.assertEqual(restart.pending_event(),{"type":"translator.activity.opened","data":{"window":first}})
            self.assertTrue(restart.acknowledge(first))
            self.assertFalse(restart.acknowledge(first))
            self.assertIsNone(restart.pending_event())
            clock[0]+=WINDOW_SECONDS
            self.assertIsNone(restart.snapshot())
            second=restart.begin()
            self.assertNotEqual(first,second)
            restart.finish(first,failed=True)
            self.assertEqual(restart.snapshot()['processing'],1)
            self.assertEqual(restart.snapshot()['failures'],0)

    def test_one_window_observer_exits_without_idle_wait_or_network(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'activity.sqlite'
            wall=[1000]
            elapsed=[0]
            state=ActivityState(path,lambda:wall[0])
            def sleep(seconds):
                elapsed[0]+=seconds
                wall[0]+=seconds
            self.assertEqual(observe_window(state,'0'*32,clock=lambda:elapsed[0],sleep=sleep),{'status':'inactive'})
            self.assertEqual(elapsed[0],0)
            window=state.begin()
            self.assertEqual(observe_window(state,window,clock=lambda:elapsed[0],sleep=sleep,budget=6),
                {'status':'processing','count':1})
            self.assertEqual(elapsed[0],6)
            state.finish(window)
            self.assertEqual(observe_window(state,window,clock=lambda:elapsed[0],sleep=sleep),{'status':'drained'})
            self.assertEqual(state.begin(),window)
            state.finish(window,failed=True)
            self.assertEqual(observe_window(state,window,clock=lambda:elapsed[0],sleep=sleep),{'status':'failure','count':1})
            self.assertEqual(elapsed[0],6)

    def test_only_verified_fresh_allowed_group_work_updates_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'activity.sqlite'
            group='C'+'1'*32
            user='U'+'2'*32
            private='synthetic-private-placeholder'
            def event(**changes):
                return dict(type='message',mode='active',timestamp=int(time.time()*1000),
                    source=dict(type='group',groupId=group,userId=user),replyToken='fixture',
                    webhookEventId=uuid4().hex,deliveryContext=dict(isRedelivery=False),
                    message=dict(type='text',id='fixture-message',text=private)) | changes
            def send(events, valid=True):
                raw=json.dumps({'events':events}).encode()
                signature=base64.b64encode(hmac.new((bot.CHANNEL_SECRET or 'dummy_channel_secret').encode(),
                    raw,hashlib.sha256).digest()).decode()
                return bot.app.test_client().post('/callback',data=raw,
                    headers={'X-Line-Signature':signature if valid else 'wrong'}).status_code
            with patch.dict(os.environ,{'LINE_ACTIVITY_STATE':str(path)}), \
                 patch.object(bot,'ALLOWED_USER_ID',group), \
                 patch.object(bot,'HY_MT3_DELAYED_REPLY',False), \
                 patch.object(bot.threading,'Thread',InlineThread), \
                 patch.object(bot,'process_text_message',side_effect=lambda *_:bot.activity_error.set(True)), \
                 patch.object(bot,'call_gemini_generate',side_effect=AssertionError('Network disabled')):
                self.assertEqual(bot.app.test_client().get('/health').status_code,200)
                self.assertEqual(send([]),200)
                self.assertEqual(send([event()],False),400)
                self.assertEqual(send([event(deliveryContext={'isRedelivery':True}),
                                       event(mode='standby'),event(timestamp=0),event(message={'type':'text','id':'empty','text':' '}),
                                       event(source={'type':'group','groupId':'C'+'3'*32,'userId':user})]),200)
                self.assertFalse(path.exists())
                actual=event()
                self.assertEqual(send([actual,actual]),200)
                state=ActivityState(path)
                self.assertEqual(state.snapshot()['failures'],1)
                self.assertEqual(state.snapshot()['processing'],0)
                raw=path.read_bytes()
                for value in (group,user,private,actual['webhookEventId']):
                    self.assertNotIn(value.encode(),raw)
